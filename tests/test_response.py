import json
from io import BytesIO
import urllib.error
import urllib.request

import pytest


@pytest.fixture(autouse=True)
def reset_gemini_rate_limiter(monkeypatch):
    import response

    monkeypatch.setattr(response, "GEMINI_MIN_REQUEST_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(response, "_gemini_last_request_at", None)
    monkeypatch.setattr(response, "_gemini_retry_not_before", 0.0)


def test_ask_uses_gemini_native_api(monkeypatch):
    import response

    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

        def read(self):
            return json.dumps(
                {
                    "steps": [
                        {
                            "type": "model_output",
                            "content": [{"type": "text", "text": "Hello from Gemini"}],
                        }
                    ]
                }
            ).encode()

    def fake_urlopen(request, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr(response, "gemini_api_key", "test-key", raising=False)
    monkeypatch.setattr(
        response,
        "gemini_base_url",
        "https://generativelanguage.googleapis.com/v1beta",
        raising=False,
    )
    monkeypatch.setattr(response, "model", "gemini-2.5-flash")
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    reply = response.ask(
        [{"role": "user", "content": "hyy llm"}],
        generation_config={"thinking_level": "low", "max_output_tokens": 24},
    )

    request = captured["request"]
    assert reply == "Hello from Gemini"
    assert captured["timeout"] == response.DEFAULT_MODEL_REQUEST_TIMEOUT_SECONDS
    assert request.full_url.endswith("/interactions")
    assert request.get_header("X-goog-api-key") == "test-key"
    payload = json.loads(request.data)
    assert payload["model"] == "gemini-2.5-flash"
    assert payload["input"] == [
        {
            "type": "user_input",
            "content": [{"type": "text", "text": "hyy llm"}],
        }
    ]
    assert payload["system_instruction"] == "You are a helpful assistant."
    assert payload["generation_config"] == {
        "thinking_level": "low",
        "max_output_tokens": 24,
    }
    assert payload["store"] is False


def test_ask_omits_empty_messages_from_gemini_input(monkeypatch):
    import response

    captured = {}
    monkeypatch.setattr(response, "gemini_api_key", "test-key", raising=False)
    monkeypatch.setattr(response, "gemini_base_url", "https://example.test/v1beta")
    monkeypatch.setattr(response, "model", "gemini-2.5-flash")

    def fake_urlopen(request, timeout):
        captured["payload"] = json.loads(request.data)
        return BytesIO(b'{"output_text":"ok"}')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    reply = response.ask([
        {"role": "user", "content": "do the task"},
        {"role": "assistant", "content": ""},
    ])

    assert reply == "ok"
    assert captured["payload"]["input"] == [
        {
            "type": "user_input",
            "content": [{"type": "text", "text": "do the task"}],
        }
    ]


def test_ask_rejects_all_empty_gemini_messages_without_request(monkeypatch):
    import pytest
    import response

    monkeypatch.setattr(response, "gemini_api_key", "test-key", raising=False)
    monkeypatch.setattr(response, "gemini_base_url", "https://example.test/v1beta")
    monkeypatch.setattr(response, "model", "gemini-2.5-flash")
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda request, timeout: pytest.fail("empty message sent to Gemini"),
    )

    with pytest.raises(ValueError, match="at least one non-empty message"):
        response.ask([{"role": "assistant", "content": ""}])


def test_gemini_errors_report_details_without_leaking_key(monkeypatch):
    import pytest
    import response

    monkeypatch.setattr(response, "gemini_api_key", "test-key", raising=False)
    monkeypatch.setattr(response, "gemini_base_url", "https://example.test/v1beta")
    monkeypatch.setattr(response, "model", "missing-model")

    def fake_urlopen(request, timeout):
        body = json.dumps(
            {"error": {"message": "bad test-key for missing-model"}}
        ).encode()
        raise urllib.error.HTTPError(
            request.full_url, 404, "Not Found", {}, BytesIO(body)
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(RuntimeError) as error:
        response.ask([{"role": "user", "content": "hyy llm"}])

    assert "missing-model" in str(error.value)
    assert "test-key" not in str(error.value)


def test_gemini_requests_are_spaced_by_four_seconds(monkeypatch):
    import response

    clock = [0.0]
    starts = []
    monkeypatch.setattr(response, "GEMINI_MIN_REQUEST_INTERVAL_SECONDS", 4.0)
    monkeypatch.setattr(response.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        response.time,
        "sleep",
        lambda seconds: clock.__setitem__(0, clock[0] + seconds),
    )

    def fake_urlopen(request, timeout):
        starts.append(clock[0])
        return BytesIO(b'{"output_text":"ok"}')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    request = urllib.request.Request("https://example.test/interactions")

    response._request_gemini_json(request, timeout=10)
    response._request_gemini_json(request, timeout=10)

    assert starts == [0.0, 4.0]


def test_gemini_429_retries_after_provider_delay(monkeypatch):
    import response

    clock = [0.0]
    starts = []
    monkeypatch.setattr(response, "GEMINI_MIN_REQUEST_INTERVAL_SECONDS", 4.0)
    monkeypatch.setattr(response.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        response.time,
        "sleep",
        lambda seconds: clock.__setitem__(0, clock[0] + seconds),
    )

    def fake_urlopen(request, timeout):
        starts.append(clock[0])
        if len(starts) == 1:
            body = json.dumps({
                "error": {"message": "Rate limit exceeded. Please retry in 6s."}
            }).encode()
            raise urllib.error.HTTPError(
                request.full_url, 429, "Too Many Requests", {}, BytesIO(body)
            )
        return BytesIO(b'{"output_text":"recovered"}')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    request = urllib.request.Request("https://example.test/interactions")

    assert response._request_gemini_json(request, timeout=10) == {
        "output_text": "recovered"
    }
    assert starts == [0.0, 6.0]


def test_openai_model_discovery_and_completion_use_finite_timeouts(monkeypatch):
    import response

    captured = {"model_timeouts": [], "completion_timeouts": []}

    class FakeModels:
        def list(self, timeout=None):
            captured["model_timeouts"].append(timeout)
            return type("ModelsResult", (), {"data": [type("Model", (), {"id": "test-model"})()]})()

    class FakeCompletions:
        def create(self, **kwargs):
            captured["completion_timeouts"].append(kwargs["timeout"])
            return type(
                "CompletionResult",
                (),
                {
                    "choices": [
                        type(
                            "Choice",
                            (),
                            {"message": type("Message", (), {"content": "ok"})()},
                        )()
                    ]
                },
            )()

    fake_client = type(
        "Client",
        (),
        {
            "models": FakeModels(),
            "chat": type("Chat", (), {"completions": FakeCompletions()})(),
        },
    )()
    monkeypatch.setattr(response, "gemini_api_key", None)
    monkeypatch.setattr(response, "worker_gateway_mode", False)
    monkeypatch.setattr(response, "client", fake_client)
    monkeypatch.setattr(response, "model", None)

    messages = [{"role": "user", "content": "hello"}]
    assert response.ask(messages) == "ok"
    assert response.ask(messages, timeout=7) == "ok"

    assert captured["model_timeouts"] == [
        response.DEFAULT_MODEL_REQUEST_TIMEOUT_SECONDS
    ]
    assert captured["completion_timeouts"] == [
        response.DEFAULT_MODEL_REQUEST_TIMEOUT_SECONDS,
        7,
    ]