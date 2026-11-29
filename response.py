import json
import os
import urllib.error
import urllib.request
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
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        try:
            detail = json.loads(error.read().decode("utf-8")).get("error", {}).get("message", "")
        except (UnicodeDecodeError, json.JSONDecodeError):
            detail = ""
        if gemini_api_key:
            detail = detail.replace(gemini_api_key, "[REDACTED]")
        raise RuntimeError(
            f"Gemini API returned HTTP {error.code}: {detail or error.reason}"
        ) from error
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
        with urllib.request.urlopen(request, timeout=140) as response:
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
    if worker_gateway_mode or os.getenv("WORKER_RUN_ID"):
        return _ask_worker_gateway(messages, system, generation_config)
    if gemini_api_key:
        return _ask_gemini(messages, system, generation_config, timeout=timeout or 120)
    if model is None:
        model = client.models.list(timeout=timeout).data[0].id if timeout else client.models.list().data[0].id
    full: list[ChatCompletionMessageParam] = [
        {"role": "system", "content": system},
        *messages,
    ]
    response = client.chat.completions.create(model=model, messages=full, timeout=timeout)
    return response.choices[0].message.content or ""
    


if __name__ == "__main__":
    history: list[ChatCompletionMessageParam] = []
    while True:
        history.append({"role": "user", "content": input("you> ")})
        reply = ask(history)
        history.append({"role": "assistant", "content": reply})
        print("ai>", reply)