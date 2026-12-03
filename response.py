import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from dotenv import load_dotenv
import openai
from openai.types.chat import ChatCompletionMessageParam

load_dotenv()
gemini_api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
gemini_base_url = os.getenv(
    "GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta"
).rstrip("/")
worker_gateway_mode = bool(os.getenv("WORKER_RUN_ID"))
client = None if gemini_api_key or worker_gateway_mode else openai.OpenAI(
    api_key=os.getenv("API_KEY"), base_url=os.getenv("BASE_URL")
)
model = os.getenv("MODEL") or ("gemini-flash-lite-latest" if gemini_api_key else None)

GEMINI_MIN_REQUEST_INTERVAL_SECONDS = 4.0
GEMINI_MAX_429_RETRIES = 1
GEMINI_MAX_RETRY_WAIT_SECONDS = 120.0
DEFAULT_MODEL_REQUEST_TIMEOUT_SECONDS = 120
_gemini_request_lock = threading.Lock()
_gemini_last_request_at = None
_gemini_retry_not_before = 0.0


def _parse_retry_delay(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0.0, float(value))
    if not isinstance(value, str):
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    duration = re.fullmatch(
        r"(\d+(?:\.\d+)?)\s*(ms|milliseconds?|s|secs?|seconds?|m|mins?|minutes?)",
        value,
        re.IGNORECASE,
    )
    if duration:
        amount = float(duration.group(1))
        unit = duration.group(2).lower()
        if unit in {"ms", "millisecond", "milliseconds"}:
            return amount / 1000
        if unit in {"m", "min", "mins", "minute", "minutes"}:
            return amount * 60
        return amount
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


def _gemini_error_detail(body, error):
    try:
        payload = json.loads(body.decode("utf-8"))
        error_payload = payload.get("error", {}) if isinstance(payload, dict) else {}
        detail = error_payload.get("message", "") if isinstance(error_payload, dict) else ""
    except (UnicodeDecodeError, json.JSONDecodeError):
        detail = ""
    if gemini_api_key:
        detail = str(detail).replace(gemini_api_key, "[REDACTED]")
    return detail or str(error.reason)


def _gemini_retry_delay(body, error, attempt):
    headers = error.headers or {}
    delay = _parse_retry_delay(headers.get("Retry-After"))
    if delay is not None:
        return delay
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = None

    def find_retry_delay(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key.lower().replace("_", "") in {"retrydelay", "retryafter"}:
                    parsed = _parse_retry_delay(item)
                    if parsed is not None:
                        return parsed
                parsed = find_retry_delay(item)
                if parsed is not None:
                    return parsed
        elif isinstance(value, list):
            for item in value:
                parsed = find_retry_delay(item)
                if parsed is not None:
                    return parsed
        return None

    delay = find_retry_delay(payload)
    if delay is not None:
        return delay
    detail = _gemini_error_detail(body, error)
    match = re.search(
        r"(?:retry|try again)\s+(?:in|after)\s+(\d+(?:\.\d+)?)\s*(ms|milliseconds?|s|secs?|seconds?|m|mins?|minutes?)\b",
        detail,
        re.IGNORECASE,
    )
    if match:
        return _parse_retry_delay("".join(match.groups()))
    return GEMINI_MIN_REQUEST_INTERVAL_SECONDS * (2 ** attempt)


def _wait_for_gemini_slot():
    global _gemini_last_request_at
    while True:
        now = time.monotonic()
        next_request_at = _gemini_retry_not_before
        if _gemini_last_request_at is not None:
            next_request_at = max(
                next_request_at,
                _gemini_last_request_at + GEMINI_MIN_REQUEST_INTERVAL_SECONDS,
            )
        if next_request_at <= now:
            _gemini_last_request_at = now
            return
        time.sleep(next_request_at - now)


def _request_gemini_json(request, timeout):
    global _gemini_retry_not_before
    for attempt in range(GEMINI_MAX_429_RETRIES + 1):
        with _gemini_request_lock:
            _wait_for_gemini_slot()
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as error:
                body = error.read(64 * 1024)
                detail = _gemini_error_detail(body, error)
                if error.code != 429 or attempt >= GEMINI_MAX_429_RETRIES:
                    raise RuntimeError(
                        f"Gemini API returned HTTP {error.code}: {detail}"
                    ) from error
                delay = _gemini_retry_delay(body, error, attempt)
                if delay > GEMINI_MAX_RETRY_WAIT_SECONDS:
                    raise RuntimeError(
                        "Gemini API returned HTTP 429 and requested a retry after "
                        f"{delay:g}s, beyond the {GEMINI_MAX_RETRY_WAIT_SECONDS:g}s "
                        f"automatic-wait limit: {detail}"
                    ) from error
                _gemini_retry_not_before = max(
                    _gemini_retry_not_before,
                    time.monotonic() + delay,
                )
        print(
            f"Gemini rate limit reached; retrying once in {delay:g} seconds.",
            flush=True,
        )
    raise RuntimeError("Gemini API request failed after retry")


def _ask_gemini(
    messages: list[ChatCompletionMessageParam],
    system: str,
    generation_config: dict[str, object] | None = None,
    timeout: float = 120,
) -> str:
    turns = []
    for message in messages:
        role = message.get("role", "user")
        if role == "system":
            continue
        content = message.get("content", "")
        if isinstance(content, list):
            content = "".join(
                part["text"]
                for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            )
        elif content is None:
            content = ""
        elif not isinstance(content, str):
            content = str(content)
        if not content.strip():
            continue
        turns.append(
            {
                "type": "model_output" if role == "assistant" else "user_input",
                "content": [{"type": "text", "text": content}],
            }
        )

    if not turns:
        raise ValueError("Gemini Interactions requires at least one non-empty message.")

    model_name = (model or "gemini-flash-lite-latest").removeprefix("models/")
    payload = {"model": model_name, "input": turns, "store": False}
    if system:
        payload["system_instruction"] = system
    if generation_config:
        payload["generation_config"] = generation_config
    request = urllib.request.Request(
        f"{gemini_base_url}/interactions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": gemini_api_key or "",
        },
        method="POST",
    )
    data = _request_gemini_json(request, timeout)
    output_text = data.get("output_text")
    if isinstance(output_text, str):
        return output_text
    for step in reversed(data.get("steps", [])):
        if step.get("type") != "model_output":
            continue
        content = step.get("content", [])
        if isinstance(content, str):
            return content
        return "".join(
            item.get("text", "")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        )
    return "".join(
        item.get("text", "")
        for item in data.get("outputs", [])
        if isinstance(item, dict) and item.get("type") == "text"
    )


def _ask_worker_gateway(
    messages: list[ChatCompletionMessageParam],
    system: str,
    generation_config: dict[str, object] | None,
    timeout: float,
) -> str:
    run_id = os.getenv("WORKER_RUN_ID", "")
    run_token = os.getenv("WORKER_RUN_TOKEN", "")
    gateway_url = os.getenv("WORKER_GATEWAY_URL", "").rstrip("/")
    try:
        parsed = urlsplit(gateway_url)
        valid_url = (
            parsed.scheme == "http"
            and parsed.hostname == "worker-gateway"
            and parsed.port == 8765
            and parsed.path in ("", "/")
            and not parsed.query
            and not parsed.fragment
            and parsed.username is None
            and parsed.password is None
        )
    except ValueError:
        valid_url = False
    if not valid_url or not run_id or not run_token:
        raise RuntimeError("Worker model gateway configuration is invalid")

    payload = {
        "run_id": run_id,
        "messages": messages,
        "system": system,
    }
    if generation_config is not None:
        payload["generation_config"] = generation_config
    request = urllib.request.Request(
        f"{gateway_url}/v1/model",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {run_token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(132 * 1024 + 1)
        if len(raw) > 132 * 1024:
            raise RuntimeError("Worker model gateway response is too large")
        data = json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as error:
        try:
            detail = json.loads(error.read(4096).decode("utf-8")).get("detail", "")
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            detail = ""
        if run_token:
            detail = str(detail).replace(run_token, "[REDACTED]")
        raise RuntimeError(
            f"Worker model gateway returned HTTP {error.code}: {detail or 'request failed'}"
        ) from error
    except (OSError, urllib.error.URLError) as error:
        raise RuntimeError("Worker model gateway is unavailable") from error
    if not isinstance(data, dict) or data.get("ok") is not True or not isinstance(data.get("text"), str):
        raise RuntimeError("Worker model gateway returned an invalid response")
    return data["text"]


def ask(
    messages: list[ChatCompletionMessageParam],
    system: str = "You are a helpful assistant.",
    generation_config: dict[str, object] | None = None,
    timeout: float | None = None,
) -> str:
    """Send the conversation to the model, return its reply as plain text."""
    global model
    request_timeout = (
        DEFAULT_MODEL_REQUEST_TIMEOUT_SECONDS if timeout is None else timeout
    )
    if (
        isinstance(request_timeout, bool)
        or not isinstance(request_timeout, (int, float))
        or not math.isfinite(request_timeout)
        or request_timeout <= 0
    ):
        raise ValueError("Model request timeout must be a positive number")
    if worker_gateway_mode or os.getenv("WORKER_RUN_ID"):
        return _ask_worker_gateway(
            messages, system, generation_config, timeout=request_timeout
        )
    if gemini_api_key:
        return _ask_gemini(
            messages, system, generation_config, timeout=request_timeout
        )
    if client is None:
        raise RuntimeError("Model client is unavailable")
    if model is None:
        model = client.models.list(timeout=request_timeout).data[0].id
    full: list[ChatCompletionMessageParam] = [
        {"role": "system", "content": system},
        *messages,
    ]
    response = client.chat.completions.create(
        model=model, messages=full, timeout=request_timeout
    )
    return response.choices[0].message.content or ""
    


if __name__ == "__main__":
    history: list[ChatCompletionMessageParam] = []
    while True:
        history.append({"role": "user", "content": input("you> ")})
        reply = ask(history)
        history.append({"role": "assistant", "content": reply})
        print("ai>", reply)