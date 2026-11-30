"""Tests for the private worker relay and host-side model broker."""

import json
import pathlib
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request

import pytest

import sandbox
import worker_gateway


RUN_ID = "gatewaytest"
RUN_TOKEN = "t" * 48


def _request(url, payload=None, token=RUN_TOKEN, method="POST", raw=None):
    data = raw if raw is not None else json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read().decode("utf-8"))


@pytest.fixture
def relay_stack(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    broker = worker_gateway.HostBroker(
        run_dir,
        RUN_ID,
        model_ask=lambda messages, system, config: f"reply:{messages[-1]['content']}",
    )
    broker.start()
    server = worker_gateway.create_relay_server(
        broker.exchange_dir, RUN_ID, RUN_TOKEN, host="127.0.0.1", port=0
    )
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield run_dir, broker, base_url
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=3)
        broker.stop()
        broker.cleanup_exchange()


def test_authenticated_model_request_is_brokered_and_transcript_is_transient(relay_stack):
    run_dir, broker, base_url = relay_stack
    status, data = _request(
        f"{base_url}/v1/model",
        {
            "run_id": RUN_ID,
            "messages": [{"role": "user", "content": "do not persist this prompt"}],
            "system": "worker system",
            "generation_config": {"temperature": 0},
        },
    )

    assert status == 200
    assert data == {"ok": True, "text": "reply:do not persist this prompt"}
    assert list(broker.requests_dir.iterdir()) == []
    assert list(broker.responses_dir.iterdir()) == []
    assert not (run_dir / "events.jsonl").exists()


def test_gateway_rejects_bad_tokens_wrong_runs_and_forbidden_routes(relay_stack):
    _, _, base_url = relay_stack
    model_payload = {
        "run_id": RUN_ID,
        "messages": [{"role": "user", "content": "task"}],
        "system": "system",
    }
    assert _request(f"{base_url}/v1/model", model_payload, token="wrong")[0] == 401
    mismatch = dict(model_payload, run_id="another-run")
    assert _request(f"{base_url}/v1/model", mismatch)[0] == 403
    assert _request(f"{base_url}/v1/admin", {}, method="POST")[0] == 404
    bad_event = {
        "run_id": RUN_ID,
        "type": "progress",
        "summary": "hidden reasoning",
        "reasoning": "must not be accepted",
    }
    assert _request(f"{base_url}/v1/events", bad_event)[0] == 400


def test_event_payload_limits_and_rate_limit(relay_stack, monkeypatch):
    _, _, base_url = relay_stack
    too_large = json.dumps({
        "run_id": RUN_ID,
        "type": "progress",
        "summary": "x" * (worker_gateway.MAX_EVENT_REQUEST_BYTES + 100),
    }).encode("utf-8")
    assert _request(f"{base_url}/v1/events", raw=too_large)[0] == 413

    monkeypatch.setattr(worker_gateway, "MAX_REQUESTS_PER_MINUTE", 2)
    valid = {"run_id": RUN_ID, "type": "progress", "summary": "one"}
    assert _request(f"{base_url}/v1/events", valid)[0] == 202
    assert _request(f"{base_url}/v1/events", valid)[0] == 429


def test_event_ordering_redaction_and_control_character_sanitization(relay_stack, monkeypatch):
    run_dir, _, base_url = relay_stack
    monkeypatch.setenv("GEMINI_API_KEY", "test-secret-value-123")
    first = {
        "run_id": RUN_ID,
        "type": "progress",
        "summary": "Reading file; GEMINI_API_KEY=test-secret-value-123\x1b[31m",
    }
    second = {
        "run_id": RUN_ID,
        "type": "tool_finished",
        "summary": "CSV parse complete",
        "tool": "run_code",
        "status": "success",
    }
    assert _request(f"{base_url}/v1/events", first)[0] == 202
    assert _request(f"{base_url}/v1/events", second)[0] == 202

    events_path = run_dir / "events.jsonl"
    deadline = time.monotonic() + 3
    events = []
    while time.monotonic() < deadline:
        if events_path.is_file():
            events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
            if len(events) == 2:
                break
        time.sleep(0.02)

    assert [event["sequence"] for event in events] == [1, 2]
    assert [event["type"] for event in events] == ["progress", "tool_finished"]
    stored = events_path.read_text(encoding="utf-8")
    assert "test-secret-value-123" not in stored
    assert "\u001b" not in stored
    assert events[1]["tool"] == "run_code"
    assert list((run_dir / "exchange" / "events").iterdir()) == []


def test_response_client_uses_only_private_gateway(monkeypatch):
    import response

    captured = {}

    class FakeResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

        def read(self, size=-1):
            return b'{"ok": true, "text": "mock response"}'

    def fake_urlopen(request, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr(response, "worker_gateway_mode", True)
    monkeypatch.setattr(response, "client", None)
    monkeypatch.setenv("WORKER_RUN_ID", RUN_ID)
    monkeypatch.setenv("WORKER_RUN_TOKEN", RUN_TOKEN)
    monkeypatch.setenv("WORKER_GATEWAY_URL", "http://worker-gateway:8765")
    monkeypatch.setattr(response.urllib.request, "urlopen", fake_urlopen)

    reply = response.ask([{"role": "user", "content": "task"}], system="system")
    request = captured["request"]
    assert reply == "mock response"
    assert request.full_url == "http://worker-gateway:8765/v1/model"
    assert request.get_header("Authorization") == f"Bearer {RUN_TOKEN}"
    assert json.loads(request.data)["run_id"] == RUN_ID
    assert captured["timeout"] == 380


def test_response_client_fails_closed_when_gateway_is_missing(monkeypatch):
    import response

    monkeypatch.setattr(response, "worker_gateway_mode", True)
    monkeypatch.setenv("WORKER_RUN_ID", RUN_ID)
    monkeypatch.setenv("WORKER_RUN_TOKEN", RUN_TOKEN)
    monkeypatch.setenv("WORKER_GATEWAY_URL", "https://example.invalid")
    monkeypatch.setattr(
        response.urllib.request,
        "urlopen",
        lambda *args, **kwargs: pytest.fail("must not request an arbitrary host"),
    )

    with pytest.raises(RuntimeError, match="configuration is invalid"):
        response.ask([{"role": "user", "content": "task"}])


def test_mocked_model_round_trip_through_real_docker_relay(tmp_path):
    docker_bin = shutil.which("docker")
    if not docker_bin or not sandbox.is_docker_available():
        pytest.skip("Docker daemon is not reachable")
    for image_name in (sandbox.WORKER_IMAGE, sandbox.GATEWAY_IMAGE):
        inspected = subprocess.run(
            [docker_bin, "image", "inspect", image_name],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if inspected.returncode != 0:
            pytest.skip(f"Required image is not built: {image_name}")

    run_id = secrets.token_hex(8)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    work = tmp_path / "worker"
    work.mkdir()
    project_root = pathlib.Path(sandbox.__file__).resolve().parent
    shutil.copyfile(project_root / "response.py", work / "response.py")
    shutil.copyfile(project_root / "worker_gateway.py", work / "worker_gateway.py")
    (work / "main.py").write_text(
        "import json, os\n"
        "from response import ask\n"
        "from worker_gateway import emit_worker_event\n"
        "reply = ask([{'role': 'user', 'content': 'mocked request'}], system='safe')\n"
        "emit_worker_event('progress', 'Mocked model request completed.')\n"
        "print(json.dumps({'reply': reply, 'has_provider_key': bool(os.environ.get('GEMINI_API_KEY') or os.environ.get('API_KEY'))}))\n",
        encoding="utf-8",
    )
    broker = worker_gateway.HostBroker(
        run_dir,
        run_id,
        model_ask=lambda messages, system, config: "mocked host reply",
    )
    token = secrets.token_urlsafe(32)
    network_name = f"agent-worker-{run_id}"
    network = sandbox.create_worker_network(run_id)
    assert network["ok"] is True, network
    relay = None
    broker.start()
    try:
        relay = sandbox.start_worker_gateway(
            run_id, network_name, str(broker.exchange_dir), token
        )
        assert relay["ok"] is True, relay
        result = sandbox.run_worker_container(
            str(work),
            "mock task",
            run_id,
            f"http://worker-gateway:{worker_gateway.RELAY_PORT}",
            token,
            timeout=45,
            network_name=network_name,
        )
    finally:
        if relay and relay.get("ok"):
            sandbox.stop_worker_gateway(run_id)
        broker.stop()
        broker.cleanup_exchange()
        sandbox.remove_worker_network(run_id)

    assert result["ok"] is True, result
    output = json.loads(result["stdout"].strip())
    assert output == {"reply": "mocked host reply", "has_provider_key": False}
    events = [
        json.loads(line)
        for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(events) == 1
    assert events[0]["summary"] == "Mocked model request completed."
    assert list((broker.requests_dir).iterdir()) == []
    assert list((broker.responses_dir).iterdir()) == []