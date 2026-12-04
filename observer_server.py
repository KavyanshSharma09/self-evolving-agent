"""Loopback-only, read-only HTTP observer for completed worker runs."""

import difflib
import hashlib
import http.server
import json
import os
import pathlib
import re
import urllib.parse


HOST = os.environ.get("OBSERVER_HOST", "127.0.0.1")
PORT = 8766
MAX_RUN_RECORD_BYTES = 64 * 1024
MAX_FILE_VIEW_BYTES = 2 * 1024 * 1024
MAX_FILE_DIFF_BYTES = 12 * 1024 * 1024
MAX_PATCH_BYTES = 20 * 1024 * 1024
MAX_EVENT_LOG_BYTES = 2 * 1024 * 1024
MAX_EVENT_COUNT = 2000
MAX_TREE_FILES = 10000
MAX_TREE_BYTES = 256 * 1024 * 1024
_RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_RUNTIME_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_EVENT_TYPES = {
    "run_started", "progress", "tool_started", "tool_finished",
    "validation", "task_finished", "task_plan", "error",
}
_EVENT_STATUSES = {
    "running", "success", "failure", "pending_review", "completed",
}
_TOOL_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
_SECRET_PATTERNS = (
    re.compile(r"(?i)AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"(?i)\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*[^\s,;]+"),
)
_ASSET_DIR = pathlib.Path(__file__).resolve().parent / "observer"
_ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
}


class ObserverError(Exception):
    """An expected, safe-to-report observer request error."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _validate_run_id(run_id):
    if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
        raise ObserverError(404, "Run not found")
    return run_id


def _validate_relative_path(raw_path):
    if (
        not isinstance(raw_path, str)
        or not raw_path
        or len(raw_path) > 2048
        or "\0" in raw_path
        or "\\" in raw_path
    ):
        raise ObserverError(400, "Invalid file path")
    path = pathlib.PurePosixPath(raw_path)
    windows_path = pathlib.PureWindowsPath(raw_path)
    parts = raw_path.split("/")
    if (
        path.is_absolute()
        or windows_path.is_absolute()
        or windows_path.drive
        or any(part in ("", ".", "..") or ":" in part for part in parts)
    ):
        raise ObserverError(400, "Invalid file path")
    return path


def _compact_text(value, limit):
    printable = "".join(character if character.isprintable() else " " for character in value)
    return " ".join(printable.split())[:limit]


def _redact_text(value):
    for pattern in _SECRET_PATTERNS:
        value = pattern.sub("[REDACTED]", value)
    return value


def _redact_json_strings(value):
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, list):
        return [_redact_json_strings(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_json_strings(item) for key, item in value.items()}
    return value


def _safe_timestamp(value):
    if not isinstance(value, str) or len(value) > 80:
        return None
    return _compact_text(value, 80) or None


def _safe_worker_runtime(value):
    if not isinstance(value, dict):
        return None
    active_hash = value.get("active_sha256")
    candidate_hash = value.get("candidate_sha256")
    parent_hash = value.get("parent_sha256")
    candidate_status = value.get("candidate_status")
    tests_passed = value.get("tests_passed")
    if active_hash is not None and (
        not isinstance(active_hash, str) or not _RUNTIME_HASH_RE.fullmatch(active_hash)
    ):
        active_hash = None
    if candidate_hash is not None and (
        not isinstance(candidate_hash, str)
        or not _RUNTIME_HASH_RE.fullmatch(candidate_hash)
    ):
        candidate_hash = None
    if parent_hash is not None and (
        not isinstance(parent_hash, str)
        or not _RUNTIME_HASH_RE.fullmatch(parent_hash)
    ):
        parent_hash = None
    if candidate_status not in (
        "unchanged", "pending_review", "not_promotable", "promoted"
    ):
        candidate_status = None
    if not isinstance(tests_passed, bool):
        tests_passed = None
    safe = {
        "active_sha256": active_hash,
        "candidate_sha256": candidate_hash,
        "candidate_status": candidate_status,
        "tests_passed": tests_passed,
    }
    if parent_hash is not None:
        safe["parent_sha256"] = parent_hash
    benchmark = value.get("benchmark")
    if (
        isinstance(benchmark, dict)
        and benchmark.get("profile") == "worker-runtime-contract-v1"
        and benchmark.get("status") in (
            "passed", "improved", "regression", "failed", "unavailable", "invalid",
        )
        and isinstance(benchmark.get("suite_sha256"), str)
        and _RUNTIME_HASH_RE.fullmatch(benchmark["suite_sha256"])
    ):
        safe_benchmark = {
            "profile": "worker-runtime-contract-v1",
            "status": benchmark["status"],
            "suite_sha256": benchmark["suite_sha256"],
        }
        for label in ("baseline", "candidate"):
            result = benchmark.get(label)
            runtime_hash = result.get("runtime_sha256") if isinstance(result, dict) else None
            score = result.get("score") if isinstance(result, dict) else None
            if (
                isinstance(runtime_hash, str)
                and _RUNTIME_HASH_RE.fullmatch(runtime_hash)
            ):
                safe_benchmark[label] = {
                    "runtime_sha256": runtime_hash,
                    "score": score
                    if isinstance(score, (int, float))
                    and not isinstance(score, bool)
                    and 0 <= score <= 1
                    else None,
                }
        delta = benchmark.get("score_delta")
        if (
            isinstance(delta, (int, float))
            and not isinstance(delta, bool)
            and -1 <= delta <= 1
        ):
            safe_benchmark["score_delta"] = delta
        safe["benchmark"] = safe_benchmark
    promoted_at = _safe_timestamp(value.get("promoted_at"))
    if promoted_at:
        safe["promoted_at"] = promoted_at
    reason = value.get("reason")
    if isinstance(reason, str):
        safe["reason"] = _compact_text(_redact_text(reason), 240)
    return safe


def _safe_validation(value):
    if not isinstance(value, dict) or value.get("status") not in (
        "passed", "failed", "unverified", "not_run",
    ):
        return None
    checks = value.get("checks")
    if not isinstance(checks, list) or len(checks) > 12:
        checks = []
    safe_checks = []
    for check in checks:
        if not isinstance(check, dict):
            continue
        identifier = check.get("id")
        status = check.get("status")
        detail = check.get("detail")
        if (
            not isinstance(identifier, str)
            or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", identifier)
            or status not in ("passed", "failed", "unverified", "pending")
        ):
            continue
        safe_checks.append({
            "id": identifier,
            "status": status,
            "detail": _compact_text(_redact_text(detail), 240)
            if isinstance(detail, str) else "",
        })
    tests_passed = value.get("tests_passed")
    if not isinstance(tests_passed, bool):
        tests_passed = None
    return {
        "status": value["status"],
        "checks": safe_checks,
        "tests_passed": tests_passed,
    }


def _safe_retry(value):
    if not isinstance(value, dict) or not isinstance(value.get("attempted"), bool):
        return None
    safe = {"attempted": value["attempted"]}
    for field in ("first_run_id", "fallback_run_id"):
        run_id = value.get(field)
        if isinstance(run_id, str) and _RUN_ID_RE.fullmatch(run_id):
            safe[field] = run_id
    outcome = value.get("outcome")
    if outcome in ("passed", "failed"):
        safe["outcome"] = outcome
    reason = value.get("reason")
    if isinstance(reason, str):
        safe["reason"] = _compact_text(reason, 120)
    return safe


def _safe_workspace_sync(value):
    if not isinstance(value, dict) or value.get("status") not in (
        "applied", "unchanged", "blocked",
    ):
        return None
    raw_paths = value.get("paths")
    if not isinstance(raw_paths, list) or len(raw_paths) > 1000:
        raw_paths = []
    paths = []
    for path in raw_paths:
        if not isinstance(path, str):
            continue
        try:
            relative = _validate_relative_path(path).as_posix()
        except ObserverError:
            continue
        if relative.startswith("workspace/"):
            paths.append(relative)
    return {"status": value["status"], "paths": paths}


class RunStore:
    """Read and validate finished run artifacts without following symlinks."""

    def __init__(self, runs_root):
        original_root = pathlib.Path(runs_root)
        if original_root.is_symlink():
            raise ValueError("Run storage must not be a symbolic link")
        self.root = original_root.resolve()

    def _run_directory(self, run_id):
        run_id = _validate_run_id(run_id)
        candidate = self.root / run_id
        if candidate.is_symlink() or not candidate.is_dir():
            raise ObserverError(404, "Run not found")
        try:
            resolved = candidate.resolve(strict=True)
            resolved.relative_to(self.root)
        except (OSError, ValueError) as exc:
            raise ObserverError(404, "Run not found") from exc
        return resolved

    def _read_record(self, run_dir, expected_id):
        record_path = run_dir / "run.json"
        if record_path.is_symlink() or not record_path.is_file():
            return None
        try:
            with record_path.open("rb") as source:
                raw_record = source.read(MAX_RUN_RECORD_BYTES + 1)
            if len(raw_record) > MAX_RUN_RECORD_BYTES:
                return None
            record = json.loads(raw_record.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if (
            not isinstance(record, dict)
            or record.get("run_id") != expected_id
            or record.get("status") not in ("completed", "failed")
        ):
            return None
        error = record.get("error")
        if not isinstance(error, str) or not re.fullmatch(r"[a-z0-9_]{1,80}", error):
            error = None
        exit_code = record.get("exit_code")
        if not isinstance(exit_code, int) or isinstance(exit_code, bool):
            exit_code = None
        safe_record = {
            "run_id": expected_id,
            "status": record["status"],
            "created_at": _safe_timestamp(record.get("created_at")),
            "started_at": _safe_timestamp(record.get("started_at")),
            "finished_at": _safe_timestamp(record.get("finished_at")),
            "exit_code": exit_code,
            "error": error,
        }
        runtime = _safe_worker_runtime(record.get("worker_runtime"))
        if runtime is not None:
            safe_record["worker_runtime"] = runtime
        validation = _safe_validation(record.get("validation"))
        if validation is not None:
            safe_record["validation"] = validation
        retry = _safe_retry(record.get("retry"))
        if retry is not None:
            safe_record["retry"] = retry
        workspace_sync = _safe_workspace_sync(record.get("workspace_sync"))
        if workspace_sync is not None:
            safe_record["workspace_sync"] = workspace_sync
        return safe_record

    def list_runs(self):
        if not self.root.is_dir() or self.root.is_symlink():
            return []
        runs = []
        try:
            entries = list(self.root.iterdir())
        except OSError:
            return []
        for entry in entries:
            if not _RUN_ID_RE.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir():
                continue
            record = self._read_record(entry, entry.name)
            if record is not None:
                runs.append(record)
        runs.sort(key=lambda item: (item["finished_at"] or "", item["run_id"]), reverse=True)
        return runs

    def get_run(self, run_id):
        run_dir = self._run_directory(run_id)
        record = self._read_record(run_dir, run_id)
        if record is None:
            raise ObserverError(404, "Finished run not found")
        return run_dir, record

    def _read_events(self, run_dir, run_id):
        event_path = run_dir / "events.jsonl"
        if event_path.is_symlink():
            raise ObserverError(400, "Unsafe event log")
        if not event_path.exists():
            return []
        if not event_path.is_file():
            raise ObserverError(400, "Invalid event log")
        try:
            with event_path.open("rb") as source:
                raw_events = source.read(MAX_EVENT_LOG_BYTES + 1)
            if len(raw_events) > MAX_EVENT_LOG_BYTES:
                raise ObserverError(413, "Event log exceeds the size limit")
            lines = raw_events.decode("utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            raise ObserverError(400, "Event log cannot be read") from exc
        if len(lines) > MAX_EVENT_COUNT:
            raise ObserverError(413, "Event log exceeds the event limit")
        events = []
        previous_sequence = 0
        for line in lines:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if (
                not isinstance(event, dict)
                or event.get("run_id") != run_id
                or not isinstance(event.get("sequence"), int)
                or isinstance(event.get("sequence"), bool)
                or event.get("sequence") <= previous_sequence
                or not isinstance(event.get("type"), str)
                or event.get("type") not in _EVENT_TYPES
                or not isinstance(event.get("summary"), str)
            ):
                continue
            safe_event = {
                "run_id": run_id,
                "sequence": event["sequence"],
                "timestamp": _safe_timestamp(event.get("timestamp")),
                "type": event["type"],
                "summary": _compact_text(_redact_text(event["summary"]), 240),
            }
            if event["type"] == "task_plan":
                from isolated_worker.contracts import validate_task_plan

                try:
                    plan = validate_task_plan(event.get("plan"))
                    safe_event["plan"] = validate_task_plan(_redact_json_strings(plan))
                except ValueError:
                    continue
            elif "plan" in event:
                continue
            tool = event.get("tool")
            if isinstance(tool, str) and _TOOL_RE.fullmatch(tool):
                safe_event["tool"] = tool
            status = event.get("status")
            if isinstance(status, str) and status in _EVENT_STATUSES:
                safe_event["status"] = status
            events.append(safe_event)
            previous_sequence = event["sequence"]
        return events

    def get_detail(self, run_id):
        run_dir, record = self.get_run(run_id)
        return {"run": record, "events": self._read_events(run_dir, run_id)}

    @staticmethod
    def _tree_manifest(root):
        if root.is_symlink() or not root.is_dir():
            raise ObserverError(400, "Run source tree is missing or unsafe")
        manifest = {}
        total_bytes = 0
        def walk_error(_error):
            raise ObserverError(400, "Run source tree cannot be read")

        for current, dirnames, filenames in os.walk(
            root, topdown=True, onerror=walk_error, followlinks=False
        ):
            current_path = pathlib.Path(current)
            for dirname in dirnames:
                if (current_path / dirname).is_symlink():
                    raise ObserverError(400, "Run source contains a symbolic link")
            for filename in filenames:
                path = current_path / filename
                if path.is_symlink() or not path.is_file():
                    raise ObserverError(400, "Run source contains an unsafe file")
                relative = path.relative_to(root).as_posix()
                _validate_relative_path(relative)
                try:
                    size = path.stat().st_size
                    digest = hashlib.sha256()
                    with path.open("rb") as source:
                        for chunk in iter(lambda: source.read(64 * 1024), b""):
                            digest.update(chunk)
                except OSError as exc:
                    raise ObserverError(400, "Run source cannot be read") from exc
                manifest[relative] = {"path": path, "size": size, "digest": digest.hexdigest()}
                total_bytes += size
                if len(manifest) > MAX_TREE_FILES or total_bytes > MAX_TREE_BYTES:
                    raise ObserverError(413, "Run source exceeds observer limits")
        return manifest

    def _file_changes(self, run_dir):
        baseline = self._tree_manifest(run_dir / "baseline")
        current = self._tree_manifest(run_dir / "worker")
        changes = []
        for relative in sorted(set(baseline) | set(current)):
            old = baseline.get(relative)
            new = current.get(relative)
            if old and new and old["digest"] == new["digest"]:
                continue
            status = "added" if old is None else "deleted" if new is None else "modified"
            changes.append({
                "path": relative,
                "status": status,
                "baseline_size": old["size"] if old else None,
                "current_size": new["size"] if new else None,
            })
        return changes, baseline, current

    def get_files(self, run_id):
        run_dir, _ = self.get_run(run_id)
        changes, _, _ = self._file_changes(run_dir)
        return {"files": changes}

    @staticmethod
    def _read_view_file(entry):
        if entry is None:
            return None
        if entry["size"] > MAX_FILE_VIEW_BYTES:
            raise ObserverError(413, "File exceeds the full-view size limit")
        path = entry["path"]
        if path.is_symlink():
            raise ObserverError(400, "Run source contains an unsafe file")
        try:
            with path.open("rb") as source:
                data = source.read(MAX_FILE_VIEW_BYTES + 1)
        except OSError as exc:
            raise ObserverError(400, "Run source cannot be read") from exc
        if len(data) > MAX_FILE_VIEW_BYTES:
            raise ObserverError(413, "File exceeds the full-view size limit")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def get_file(self, run_id, raw_path):
        relative = _validate_relative_path(raw_path).as_posix()
        run_dir, _ = self.get_run(run_id)
        changes, baseline, current = self._file_changes(run_dir)
        change = next((item for item in changes if item["path"] == relative), None)
        if change is None:
            raise ObserverError(404, "Changed file not found")
        old_text = self._read_view_file(baseline.get(relative))
        new_text = self._read_view_file(current.get(relative))
        binary = (baseline.get(relative) is not None and old_text is None) or (
            current.get(relative) is not None and new_text is None
        )
        if binary:
            diff = f"Binary files baseline/{relative} and worker/{relative} differ\n"
            old_text = new_text = None
        else:
            diff = "".join(difflib.unified_diff(
                (old_text or "").splitlines(keepends=True),
                (new_text or "").splitlines(keepends=True),
                fromfile=f"baseline/{relative}",
                tofile=f"worker/{relative}",
            ))
            if not diff:
                source_path = f"baseline/{relative}" if baseline.get(relative) else "/dev/null"
                target_path = f"worker/{relative}" if current.get(relative) else "/dev/null"
                diff = f"--- {source_path}\n+++ {target_path}\n"
            if len(diff.encode("utf-8")) > MAX_FILE_DIFF_BYTES:
                raise ObserverError(413, "Full file diff exceeds the observer limit")
        return {
            "path": relative,
            "status": change["status"],
            "baseline": old_text,
            "current": new_text,
            "diff": diff,
            "binary": binary,
        }

    def get_patch(self, run_id):
        run_dir, _ = self.get_run(run_id)
        patch_path = run_dir / "changes.patch"
        if patch_path.is_symlink() or not patch_path.is_file():
            raise ObserverError(404, "Patch not found")
        try:
            with patch_path.open("rb") as source:
                patch = source.read(MAX_PATCH_BYTES + 1)
            if len(patch) > MAX_PATCH_BYTES:
                raise ObserverError(413, "Patch exceeds the download size limit")
        except OSError as exc:
            raise ObserverError(400, "Patch cannot be read") from exc
        if len(patch) > MAX_PATCH_BYTES:
            raise ObserverError(413, "Patch exceeds the download size limit")
        return patch


class _ObserverServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 8
    allow_reuse_address = True


def create_server(runs_root=None, host=HOST, port=0):
    """Create a loopback-only read-only server; the caller owns its lifecycle."""
    if host != HOST:
        raise ValueError("The observer must bind to 127.0.0.1")
    if runs_root is None:
        runs_root = pathlib.Path(__file__).resolve().parent / ".agent_worker_runs"
    store = RunStore(runs_root)

    class ObserverHandler(http.server.BaseHTTPRequestHandler):
        server_version = "WorkerObserver/1"
        sys_version = ""

        def log_message(self, format_string, *args):
            return

        def _allowed_host(self):
            value = self.headers.get("Host", "")
            try:
                parsed = urllib.parse.urlsplit(f"//{value}")
                return (
                    parsed.hostname in ("127.0.0.1", "localhost")
                    and parsed.port == self.server.server_address[1]
                    and parsed.username is None
                    and parsed.password is None
                )
            except ValueError:
                return False

        def _send(self, status, body, content_type, extra_headers=None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "connect-src 'self'; img-src 'self'; object-src 'none'; "
                "base-uri 'none'; frame-ancestors 'none'",
            )
            for name, value in (extra_headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status, value):
            body = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            body = body.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
            encoded = body.encode("utf-8")
            if len(encoded) > MAX_FILE_DIFF_BYTES + 1024 * 1024:
                self._send_json_error(413, "Observer response exceeds the size limit")
                return
            self._send(status, encoded, "application/json; charset=utf-8")

        def _send_json_error(self, status, message):
            self._send_json(status, {"error": message})

        def _send_static(self, asset):
            filename, content_type = _ASSETS[asset]
            path = _ASSET_DIR / filename
            if path.is_symlink() or not path.is_file():
                self._send_json_error(404, "Not found")
                return
            try:
                data = path.read_bytes()
            except OSError:
                self._send_json_error(404, "Not found")
                return
            if len(data) > 1024 * 1024:
                self._send_json_error(413, "Static asset exceeds the size limit")
                return
            self._send(200, data, content_type)

        def _handle_get(self):
            if not self._allowed_host():
                self._send_json_error(403, "Loopback host required")
                return
            request = urllib.parse.urlsplit(self.path)
            if request.fragment:
                self._send_json_error(400, "Invalid request path")
                return
            if request.path in _ASSETS and not request.query:
                self._send_static(request.path)
                return
            if request.path == "/api/runs" and not request.query:
                self._send_json(200, {"runs": store.list_runs()})
                return
            segments = request.path.split("/")
            if len(segments) < 4 or segments[1:3] != ["api", "runs"]:
                self._send_json_error(404, "Not found")
                return
            try:
                run_id = urllib.parse.unquote(segments[3], errors="strict")
                _validate_run_id(run_id)
                if len(segments) == 4 and not request.query:
                    self._send_json(200, store.get_detail(run_id))
                elif len(segments) == 5 and segments[4] == "files" and not request.query:
                    self._send_json(200, store.get_files(run_id))
                elif len(segments) == 5 and segments[4] == "file":
                    query = urllib.parse.parse_qs(
                        request.query, keep_blank_values=True, strict_parsing=True
                    )
                    if set(query) != {"path"} or len(query["path"]) != 1:
                        raise ObserverError(400, "A single file path is required")
                    raw_path = query["path"][0]
                    self._send_json(200, store.get_file(run_id, raw_path))
                elif len(segments) == 5 and segments[4] == "patch" and not request.query:
                    patch = store.get_patch(run_id)
                    self._send(
                        200,
                        patch,
                        "text/x-diff; charset=utf-8",
                        {"Content-Disposition": f'attachment; filename="{run_id}.patch"'},
                    )
                else:
                    self._send_json_error(404, "Not found")
            except ObserverError as exc:
                self._send_json_error(exc.status, str(exc))
            except (UnicodeDecodeError, ValueError):
                self._send_json_error(400, "Invalid request")

        def do_GET(self):
            self._handle_get()

        def do_POST(self):
            self.send_response(405)
            self.send_header("Allow", "GET")
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        do_PUT = do_POST
        do_PATCH = do_POST
        do_DELETE = do_POST

    return _ObserverServer((host, port), ObserverHandler)


def serve(host=HOST, port=PORT):
    server = create_server(host=host, port=port)
    try:
        print(f"Worker run observer: http://{host}:{server.server_address[1]}", flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    serve()