"""Private relay endpoints and host-side brokering for isolated worker runs."""

import collections
import hmac
import http.server
import json
import os
import pathlib
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone


RELAY_PORT = 8765
MAX_MODEL_REQUEST_BYTES = 256 * 1024
MAX_MODEL_RESPONSE_BYTES = 128 * 1024
MAX_EVENT_REQUEST_BYTES = 20 * 1024
MAX_RELAY_EVENTS = 1000
MAX_EVENT_QUEUE_BYTES = 1024 * 1024
MAX_PERSISTED_EVENTS = 2000
MAX_EVENT_LOG_BYTES = 2 * 1024 * 1024
MAX_REQUESTS_PER_MINUTE = 30
MAX_BROKER_WAIT_SECONDS = 390
MODEL_REQUEST_TIMEOUT = 120
_RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_REQUEST_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_EVENT_FILE_RE = re.compile(r"^\d{6}-[0-9a-f]{32}\.json$")
_TOOL_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
_EVENT_TYPES = {
    "run_started", "progress", "tool_started", "tool_finished",
    "validation", "task_finished", "task_plan", "error",
}
_EVENT_STATUSES = {
    "running", "success", "failure", "pending_review", "completed",
}
_SECRET_PATTERNS = (
    re.compile(r"(?i)AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"(?i)\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*[^\s,;]+"),
)


class GatewayError(RuntimeError):
    """Raised when a worker request cannot be safely brokered."""


def worker_mode() -> bool:
    return bool(os.environ.get("WORKER_RUN_ID"))


def _validate_run_id(run_id) -> bool:
    return isinstance(run_id, str) and _RUN_ID_RE.fullmatch(run_id) is not None


def _compact_text(value: str, limit: int) -> str:
    printable = "".join(character if character.isprintable() else " " for character in value)
    return " ".join(printable.split())[:limit]


def _validate_model_payload(payload: dict, run_id: str) -> dict:
    if not isinstance(payload, dict) or set(payload) - {
        "run_id", "messages", "system", "generation_config",
    }:
        raise GatewayError("Invalid model request fields")
    if payload.get("run_id") != run_id:
        raise GatewayError("Run authorization mismatch")
    messages = payload.get("messages")
    system = payload.get("system", "")
    if not isinstance(messages, list) or not 1 <= len(messages) <= 32:
        raise GatewayError("Model requests require 1-32 messages")
    if not isinstance(system, str) or len(system) > 16000:
        raise GatewayError("Invalid system prompt")
    safe_messages = []
    total_characters = len(system)
    for message in messages:
        if not isinstance(message, dict) or set(message) != {"role", "content"}:
            raise GatewayError("Invalid model message")
        role = message.get("role")
        content = message.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str):
            raise GatewayError("Invalid model message content")
        if len(content) > 32768:
            raise GatewayError("Model message is too large")
        total_characters += len(content)
        safe_messages.append({"role": role, "content": content})
    if total_characters > 180000:
        raise GatewayError("Model request is too large")
    config = payload.get("generation_config")
    if config is not None and not isinstance(config, dict):
        raise GatewayError("Invalid generation configuration")
    if config is not None and len(json.dumps(config).encode("utf-8")) > 4096:
        raise GatewayError("Generation configuration is too large")
    result = {"run_id": run_id, "messages": safe_messages, "system": system}
    if config is not None:
        result["generation_config"] = config
    return result


def _validate_event_payload(payload: dict, run_id: str) -> dict:
    if not isinstance(payload, dict) or set(payload) - {
        "run_id", "type", "summary", "tool", "status", "plan",
    }:
        raise GatewayError("Invalid event fields")
    if payload.get("run_id") != run_id:
        raise GatewayError("Run authorization mismatch")
    event_type = payload.get("type")
    summary = payload.get("summary")
    if (
        not isinstance(event_type, str)
        or event_type not in _EVENT_TYPES
        or not isinstance(summary, str)
        or len(summary) > 1000
    ):
        raise GatewayError("Invalid event type or summary")
    event = {
        "run_id": run_id,
        "type": event_type,
        "summary": _compact_text(summary, 240),
    }
    if "tool" in payload:
        tool = payload["tool"]
        if not isinstance(tool, str) or not _TOOL_RE.fullmatch(tool):
            raise GatewayError("Invalid event tool name")
        event["tool"] = tool
    if "status" in payload:
        status = payload["status"]
        if not isinstance(status, str) or status not in _EVENT_STATUSES:
            raise GatewayError("Invalid event status")
        event["status"] = status
    if event_type == "task_plan":
        from isolated_worker.contracts import validate_task_plan

        try:
            event["plan"] = validate_task_plan(payload.get("plan"))
        except ValueError as exc:
            raise GatewayError("Invalid task plan") from exc
    elif "plan" in payload:
        raise GatewayError("Plans are only allowed on task_plan events")
    return event


def _write_json_atomic(path: pathlib.Path, value: dict, max_bytes: int) -> None:
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(data) > max_bytes:
        raise GatewayError("Exchange payload exceeds the size limit")
    temporary = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(data)
            stream.flush()
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _redact_text(text: str) -> str:
    for name in (
        "API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
        "ANTHROPIC_API_KEY",
    ):
        secret = os.environ.get(name)
        if isinstance(secret, str) and len(secret) >= 5:
            text = text.replace(secret, "[REDACTED]")
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text


def _redact_json_strings(value):
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, list):
        return [_redact_json_strings(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_json_strings(item) for key, item in value.items()}
    return value


def emit_worker_event(event_type: str, summary: str, tool: str | None = None, status: str | None = None) -> None:
    """Publish a minimal worker event; fail the run rather than silently losing it."""
    if not worker_mode():
        return
    run_id = os.environ.get("WORKER_RUN_ID", "")
    gateway_url = os.environ.get("WORKER_GATEWAY_URL", "").rstrip("/")
    run_token = os.environ.get("WORKER_RUN_TOKEN", "")
    if not _validate_run_id(run_id) or not run_token or not gateway_url:
        raise GatewayError("Worker gateway configuration is incomplete")
    payload = {"run_id": run_id, "type": event_type, "summary": summary}
    if tool is not None:
        payload["tool"] = tool
    if status is not None:
        payload["status"] = status
    request = urllib.request.Request(
        f"{gateway_url}/v1/events",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {run_token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            if response.status != 202:
                raise GatewayError("Worker gateway rejected an event")
    except (OSError, urllib.error.URLError, urllib.error.HTTPError) as exc:
        raise GatewayError("Worker gateway event delivery failed") from exc


class _BoundedThreadingHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 8

    def __init__(self, address, handler, max_threads=4):
        self._thread_slots = threading.BoundedSemaphore(max_threads)
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        if not self._thread_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._thread_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._thread_slots.release()


def create_relay_server(exchange_dir, run_id: str, run_token: str, host="127.0.0.1", port=0):
    """Create the trusted relay HTTP server; its handlers never call a model provider."""
    if not _validate_run_id(run_id) or not isinstance(run_token, str) or not 32 <= len(run_token) <= 256:
        raise ValueError("Invalid relay run credentials")
    root = pathlib.Path(exchange_dir)
    if root.is_symlink():
        raise ValueError("Unsafe relay exchange directory")
    root.mkdir(parents=True, exist_ok=True)
    if not root.is_dir():
        raise ValueError("Unsafe relay exchange directory")
    requests_dir = root / "requests"
    responses_dir = root / "responses"
    events_dir = root / "events"
    for directory in (requests_dir, responses_dir, events_dir):
        if directory.is_symlink():
            raise ValueError("Unsafe relay exchange path")
        directory.mkdir(exist_ok=True)
        if not directory.is_dir():
            raise ValueError("Unsafe relay exchange path")

    class RelayHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format_string, *args):
            return

        def _send_json(self, status, value):
            data = json.dumps(value, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self):
            value = self.headers.get("Authorization", "")
            expected = f"Bearer {run_token}"
            return hmac.compare_digest(value, expected)

        def _rate_allowed(self):
            now = time.monotonic()
            with self.server._rate_lock:
                while self.server._request_times and now - self.server._request_times[0] > 60:
                    self.server._request_times.popleft()
                if len(self.server._request_times) >= MAX_REQUESTS_PER_MINUTE:
                    return False
                self.server._request_times.append(now)
                return True

        def _read_json(self, limit):
            if self.headers.get("Transfer-Encoding"):
                raise GatewayError("Chunked requests are not supported")
            try:
                size = int(self.headers.get("Content-Length", ""))
            except ValueError as exc:
                raise GatewayError("Invalid content length") from exc
            if size < 1:
                raise GatewayError("Request body is required")
            if size > limit:
                raise OverflowError("Request body exceeds the size limit")
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise GatewayError("Incomplete request body")
            try:
                value = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise GatewayError("Malformed JSON request") from exc
            if not isinstance(value, dict):
                raise GatewayError("Request body must be an object")
            return value

        def _submit_model(self, payload):
            request_id = secrets.token_hex(16)
            request_path = requests_dir / f"{request_id}.json"
            response_path = responses_dir / f"{request_id}.json"
            _write_json_atomic(
                request_path,
                {"run_id": run_id, "kind": "model", "payload": payload},
                MAX_MODEL_REQUEST_BYTES + 1024,
            )
            deadline = time.monotonic() + MAX_BROKER_WAIT_SECONDS
            while time.monotonic() < deadline:
                if response_path.is_symlink():
                    raise GatewayError("Unsafe broker response")
                if response_path.is_file():
                    try:
                        if response_path.stat().st_size > MAX_MODEL_RESPONSE_BYTES + 1024:
                            raise GatewayError("Broker response is too large")
                        response = json.loads(response_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError) as exc:
                        raise GatewayError("Malformed broker response") from exc
                    finally:
                        response_path.unlink(missing_ok=True)
                    if not isinstance(response, dict):
                        raise GatewayError("Malformed broker response")
                    return response
                time.sleep(0.05)
            request_path.unlink(missing_ok=True)
            raise TimeoutError("Host model broker did not respond")

        def _append_event(self, event):
            encoded = json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            with self.server._event_lock:
                event_id = self.server._event_count + 1
                if event_id > MAX_RELAY_EVENTS:
                    raise OverflowError("Run event limit reached")
                filename = f"{event_id:06d}-{secrets.token_hex(16)}.json"
                path = events_dir / filename
                queued_bytes = 0
                for item in events_dir.iterdir():
                    try:
                        if not item.is_file() or item.is_symlink():
                            continue
                        queued_bytes += item.stat().st_size
                    except FileNotFoundError:
                        continue
                if queued_bytes + len(encoded) > MAX_EVENT_QUEUE_BYTES:
                    raise OverflowError("Run event queue limit reached")
                _write_json_atomic(path, event, MAX_EVENT_REQUEST_BYTES)
                self.server._event_count = event_id

        def do_GET(self):
            if self.path == "/health":
                self._send_json(200, {"ok": True})
            else:
                self._send_json(404, {"error": "not_found"})

        def do_POST(self):
            if self.path not in ("/v1/model", "/v1/events"):
                self._send_json(404, {"error": "not_found"})
                return
            if not self._authorized():
                self._send_json(401, {"error": "unauthorized"})
                return
            if not self._rate_allowed():
                self._send_json(429, {"error": "rate_limited"})
                return
            if self.headers.get_content_type() != "application/json":
                self._send_json(415, {"error": "json_required"})
                return
            limit = MAX_MODEL_REQUEST_BYTES if self.path == "/v1/model" else MAX_EVENT_REQUEST_BYTES
            try:
                payload = self._read_json(limit)
                if self.path == "/v1/model":
                    safe_payload = _validate_model_payload(payload, run_id)
                    response = self._submit_model(safe_payload)
                    if response.get("ok") is True and isinstance(response.get("text"), str):
                        text = response["text"]
                        if len(text.encode("utf-8")) > MAX_MODEL_RESPONSE_BYTES:
                            self._send_json(502, {"error": "invalid_model_response"})
                        else:
                            self._send_json(200, {"ok": True, "text": text})
                    else:
                        self._send_json(502, {
                            "error": "model_request_failed",
                            "detail": _compact_text(str(response.get("detail", "Model request failed")), 400),
                        })
                    return
                event = _validate_event_payload(payload, run_id)
                self._append_event(event)
                self._send_json(202, {"ok": True})
            except OverflowError as exc:
                self._send_json(413, {"error": _compact_text(str(exc), 160)})
            except TimeoutError:
                self._send_json(504, {"error": "host_broker_timeout"})
            except GatewayError as exc:
                status = 403 if "authorization mismatch" in str(exc).lower() else 400
                self._send_json(status, {"error": _compact_text(str(exc), 200)})
            except Exception:
                self._send_json(502, {"error": "gateway_failure"})

    server = _BoundedThreadingHTTPServer((host, port), RelayHandler)
    server._exchange_root = root
    server._request_times = collections.deque()
    server._rate_lock = threading.Lock()
    server._event_lock = threading.Lock()
    server._event_count = sum(1 for path in events_dir.glob("*.json") if not path.is_symlink())
    return server


def serve_relay() -> None:
    run_id = os.environ.get("WORKER_RUN_ID", "")
    run_token = os.environ.get("WORKER_RUN_TOKEN", "")
    exchange_dir = os.environ.get("WORKER_EXCHANGE_DIR", "/exchange")
    port = int(os.environ.get("WORKER_GATEWAY_PORT", str(RELAY_PORT)))
    server = create_relay_server(exchange_dir, run_id, run_token, host="0.0.0.0", port=port)
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()


class HostBroker:
    """Process relay requests and persist only redacted, structured events."""

    def __init__(self, run_dir, run_id: str, model_ask=None):
        if not _validate_run_id(run_id):
            raise ValueError("Invalid broker run ID")
        self.run_dir = pathlib.Path(run_dir)
        if self.run_dir.is_symlink() or not self.run_dir.is_dir():
            raise ValueError("Unsafe broker run directory")
        self.run_id = run_id
        self.exchange_dir = self.run_dir / "exchange"
        self.requests_dir = self.exchange_dir / "requests"
        self.responses_dir = self.exchange_dir / "responses"
        self.events_dir = self.exchange_dir / "events"
        for directory in (self.exchange_dir, self.requests_dir, self.responses_dir, self.events_dir):
            directory.mkdir(parents=True, exist_ok=True)
            if directory.is_symlink() or not directory.is_dir():
                raise ValueError("Unsafe broker exchange directory")
        self.events_path = self.run_dir / "events.jsonl"
        if self.events_path.is_symlink():
            raise ValueError("Unsafe event log path")
        self.model_ask = model_ask
        self._stop = threading.Event()
        self._thread = None
        self._event_lock = threading.Lock()
        self._sequence = self._existing_event_count()

    def _existing_event_count(self):
        if not self.events_path.is_file():
            return 0
        if self.events_path.stat().st_size > MAX_EVENT_LOG_BYTES:
            raise ValueError("Event log exceeds the configured size limit")
        with self.events_path.open("rb") as stream:
            return sum(1 for line in stream if line.strip())

    def start(self):
        if self._thread and self._thread.is_alive():
            return self._thread
        self._stop.clear()
        self._thread = threading.Thread(target=self.serve, name=f"worker-broker-{self.run_id}", daemon=True)
        self._thread.start()
        return self._thread

    def stop(self, timeout=MAX_BROKER_WAIT_SECONDS + 5):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)
        if self._thread and self._thread.is_alive():
            return False
        self._process_events()
        return not self._thread or not self._thread.is_alive()

    def serve(self):
        while not self._stop.is_set():
            self._process_events()
            self._process_one_request()
            self._stop.wait(0.05)
        self._process_events()

    def _ask_model(self, payload):
        if self.model_ask:
            return self.model_ask(
                payload["messages"], payload["system"], payload.get("generation_config")
            )
        from response import ask

        return ask(
            payload["messages"],
            system=payload["system"],
            generation_config=payload.get("generation_config"),
            timeout=MODEL_REQUEST_TIMEOUT,
        )

    def _write_response(self, request_id, response):
        if not _REQUEST_ID_RE.fullmatch(request_id):
            return
        path = self.responses_dir / f"{request_id}.json"
        if path.is_symlink():
            return
        try:
            _write_json_atomic(path, response, MAX_MODEL_RESPONSE_BYTES + 1024)
        except (OSError, GatewayError):
            return

    def _process_one_request(self):
        try:
            paths = sorted(self.requests_dir.glob("*.json"))
        except OSError:
            return
        for path in paths[:4]:
            request_id = path.stem
            if not _REQUEST_ID_RE.fullmatch(request_id) or path.is_symlink():
                continue
            try:
                if path.stat().st_size > MAX_MODEL_REQUEST_BYTES + 1024:
                    raise GatewayError("Model request exceeds the size limit")
                request = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, GatewayError):
                path.unlink(missing_ok=True)
                self._write_response(request_id, {"ok": False, "detail": "Invalid broker request"})
                return
            path.unlink(missing_ok=True)
            if (
                not isinstance(request, dict)
                or request.get("run_id") != self.run_id
                or request.get("kind") != "model"
            ):
                self._write_response(request_id, {"ok": False, "detail": "Invalid broker request"})
                return
            try:
                payload = _validate_model_payload(request.get("payload"), self.run_id)
                text = self._ask_model(payload)
                if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_MODEL_RESPONSE_BYTES:
                    raise GatewayError("Model response exceeds the configured size limit")
                self._write_response(request_id, {"ok": True, "text": _redact_text(text)})
            except Exception as exc:
                detail = _redact_text(str(exc))
                self._write_response(
                    request_id,
                    {"ok": False, "detail": _compact_text(detail, 400) or "Model request failed"},
                )
            return

    def _process_events(self):
        try:
            paths = sorted(self.events_dir.glob("*.json"))
        except OSError:
            return
        for path in paths[:64]:
            if not _EVENT_FILE_RE.fullmatch(path.name) or path.is_symlink():
                continue
            try:
                if path.stat().st_size > MAX_EVENT_REQUEST_BYTES:
                    continue
                event = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                path.unlink(missing_ok=True)
                continue
            path.unlink(missing_ok=True)
            try:
                normalized = _validate_event_payload(event, self.run_id)
            except GatewayError:
                continue
            self._persist_event(normalized)

    def _persist_event(self, event):
        with self._event_lock:
            if self._sequence >= MAX_PERSISTED_EVENTS:
                return
            safe_event = {
                "run_id": self.run_id,
                "sequence": self._sequence + 1,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "type": event["type"],
                "summary": _compact_text(_redact_text(event["summary"]), 240),
            }
            if "tool" in event:
                safe_event["tool"] = event["tool"]
            if "status" in event:
                safe_event["status"] = event["status"]
            if "plan" in event:
                safe_event["plan"] = _redact_json_strings(event["plan"])
            encoded = (json.dumps(safe_event, ensure_ascii=False) + "\n").encode("utf-8")
            try:
                if self.events_path.stat().st_size + len(encoded) > MAX_EVENT_LOG_BYTES:
                    return
            except FileNotFoundError:
                pass
            with self.events_path.open("ab") as stream:
                stream.write(encoded)
                stream.flush()
            self._sequence += 1

    def record_event(self, event_type: str, summary: str, tool=None, status=None):
        event = {"run_id": self.run_id, "type": event_type, "summary": summary}
        if tool is not None:
            event["tool"] = tool
        if status is not None:
            event["status"] = status
        normalized = _validate_event_payload(event, self.run_id)
        self._persist_event(normalized)

    def cleanup_exchange(self):
        """Remove transient prompts and responses while retaining sanitized events."""
        for directory in (self.requests_dir, self.responses_dir, self.events_dir):
            if directory.is_symlink() or not directory.is_dir():
                continue
            for path in directory.iterdir():
                if path.is_symlink() or not path.is_file():
                    continue
                path.unlink(missing_ok=True)


if __name__ == "__main__" and "--relay" in os.sys.argv:
    serve_relay()