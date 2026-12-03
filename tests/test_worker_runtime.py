"""Tests for the standalone minimal worker harness."""

import ast
import io
import json
import pathlib
import sys

import pytest

from isolated_worker import runtime as worker_runtime


def _plan_reply(test_paths=None):
    return json.dumps({
        "plan": {
            "goal": "Complete the requested task safely.",
            "steps": [{"id": "inspect", "description": "Inspect the requested inputs."}],
            "acceptance_checks": [{
                "id": "result",
                "description": "Confirm the requested result.",
                "input": {},
                "expected": True,
                "test_paths": test_paths or [],
            }],
        }
    })


def test_minimal_runtime_uses_only_basic_tools_and_no_master_modules():
    tree = ast.parse(pathlib.Path(worker_runtime.__file__).read_text(encoding="utf-8"))
    imported = {
        alias.name.split(".", 1)[0]
        for node in ast.walk(tree)
        for alias in (
            node.names if isinstance(node, (ast.Import, ast.ImportFrom)) else []
        )
        if alias.name
    }

    assert {"harness", "agent_loop", "protocol", "response", "sandbox"}.isdisjoint(imported)
    assert {tool["name"] for tool in worker_runtime.TOOLS} == {
        "worker_list_files", "worker_read_file", "worker_write_file", "worker_run_tests"
    }
    assert "capability registry" in " ".join(worker_runtime._SYSTEM_PROMPT.split())


def test_worker_runtime_and_image_build_inputs_share_dedicated_package():
    package_dir = pathlib.Path(worker_runtime.__file__).parent
    dockerfile = (package_dir / "Dockerfile").read_text(encoding="utf-8")
    requirements = (package_dir / "requirements.txt").read_text(encoding="utf-8")

    assert package_dir.name == "isolated_worker"
    assert "COPY isolated_worker/runtime.py /opt/isolated_worker/runtime.py" in dockerfile
    assert "COPY isolated_worker/requirements.txt" in dockerfile
    assert "pytest==" in requirements


def test_file_tools_read_write_list_and_create_parent_paths(monkeypatch, tmp_path):
    monkeypatch.setattr(worker_runtime, "PROJECT_DIR", tmp_path)
    assert worker_runtime.write_file("src/new.py", "print('ok')\n") == {
        "ok": True, "path": "src/new.py", "bytes": 12
    }
    assert worker_runtime.read_file("src/new.py") == {
        "path": "src/new.py", "content": "print('ok')\n"
    }
    listing = worker_runtime.list_files(".")
    assert {item["path"] for item in listing["files"]} == {"src", "src/new.py"}


@pytest.mark.parametrize("path", ["../outside.py", "a/../../outside.py", "C:\\outside.py", "/outside.py"])
def test_file_tools_reject_absolute_and_traversal_paths(monkeypatch, tmp_path, path):
    monkeypatch.setattr(worker_runtime, "PROJECT_DIR", tmp_path)
    assert worker_runtime.read_file(path)["error"] == "path_escape"
    assert worker_runtime.write_file(path, "no")["error"] == "path_escape"


def test_file_tools_reject_symlinks(monkeypatch, tmp_path):
    monkeypatch.setattr(worker_runtime, "PROJECT_DIR", tmp_path)
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("safe", encoding="utf-8")
    try:
        (tmp_path / "link.txt").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable")

    assert worker_runtime.read_file("link.txt")["error"] == "path_escape"
    assert worker_runtime.write_file("link.txt", "changed")["error"] == "path_escape"
    assert outside.read_text(encoding="utf-8") == "safe"


def test_file_tools_reject_binary_and_oversized_content(monkeypatch, tmp_path):
    monkeypatch.setattr(worker_runtime, "PROJECT_DIR", tmp_path)
    (tmp_path / "binary.bin").write_bytes(b"\xff\x00")
    assert worker_runtime.read_file("binary.bin")["error"] == "not_utf8_text"
    assert worker_runtime.write_file("large.txt", "x" * (worker_runtime.MAX_FILE_BYTES + 1))["error"] == "file_too_large"


def test_test_runner_is_bounded_and_strips_gateway_secrets(monkeypatch, tmp_path):
    monkeypatch.setattr(worker_runtime, "PROJECT_DIR", tmp_path)
    monkeypatch.setenv("WORKER_RUN_TOKEN", "private-token")
    monkeypatch.setenv("WORKER_GATEWAY_URL", "http://worker-gateway:8765")
    (tmp_path / "test_example.py").write_text("def test_ok(): pass\n", encoding="utf-8")
    captured = {}

    class FakeProcess:
        stdout = io.BytesIO(b"1 passed")

        def wait(self, timeout):
            captured["wait_timeout"] = timeout
            return 0

        def kill(self):
            captured["killed"] = True

    def fake_popen(command, **kwargs):
        captured.update(command=command, **kwargs)
        return FakeProcess()

    monkeypatch.setattr(worker_runtime.subprocess, "Popen", fake_popen)
    result = worker_runtime.run_tests(["test_example.py"], timeout=9)
    assert result == {"ok": True, "exit_code": 0, "output": "1 passed"}
    assert captured["command"] == [
        sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--",
        "test_example.py",
    ]
    assert captured["cwd"] == tmp_path
    assert captured["wait_timeout"] == 9
    assert "WORKER_RUN_TOKEN" not in captured["env"]
    assert "WORKER_GATEWAY_URL" not in captured["env"]
    assert captured["env"]["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1"


def test_test_runner_kills_process_when_output_limit_is_exceeded(monkeypatch, tmp_path):
    monkeypatch.setattr(worker_runtime, "PROJECT_DIR", tmp_path)
    (tmp_path / "test_example.py").write_text("def test_ok(): pass\n", encoding="utf-8")

    class FakeProcess:
        stdout = io.BytesIO(b"x" * (worker_runtime.MAX_TOOL_OUTPUT_BYTES + 100))

        def wait(self, timeout):
            return -9

        def kill(self):
            self.killed = True

    monkeypatch.setattr(worker_runtime.subprocess, "Popen", lambda *_args, **_kwargs: FakeProcess())
    result = worker_runtime.run_tests(["test_example.py"])

    assert result["error"] == "test_output_limit"
    assert result["output_truncated"] is True
    assert len(result["output"].encode("utf-8")) <= worker_runtime.MAX_TOOL_OUTPUT_BYTES


def test_test_runner_rejects_escape_and_invalid_timeout(monkeypatch, tmp_path):
    monkeypatch.setattr(worker_runtime, "PROJECT_DIR", tmp_path)
    assert worker_runtime.run_tests(["../outside"])["error"] == "path_escape"
    assert worker_runtime.run_tests(["."], timeout=worker_runtime.MAX_TEST_TIMEOUT + 1)["error"] == "invalid_test_request"


def test_gateway_model_request_is_run_scoped_and_uses_only_relay(monkeypatch):
    monkeypatch.setenv("WORKER_RUN_ID", "runtime_test")
    monkeypatch.setenv("WORKER_RUN_TOKEN", "t" * 48)
    monkeypatch.setenv("WORKER_GATEWAY_URL", "http://worker-gateway:8765")
    captured = {}

    class FakeResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, _limit):
            return b'{"ok":true,"text":"hello"}'

    def fake_urlopen(request, timeout):
        captured.update(request=request, timeout=timeout)
        return FakeResponse()

    monkeypatch.setattr(worker_runtime.urllib.request, "urlopen", fake_urlopen)
    assert worker_runtime.ask_model([{"role": "user", "content": "hi"}], "system") == "hello"
    assert captured["request"].full_url == "http://worker-gateway:8765/v1/model"
    assert captured["request"].get_header("Authorization") == f"Bearer {'t' * 48}"
    assert json.loads(captured["request"].data)["run_id"] == "runtime_test"
    assert captured["timeout"] == worker_runtime.MODEL_REQUEST_TIMEOUT_SECONDS


def test_gateway_rejects_host_or_url_overrides(monkeypatch):
    monkeypatch.setenv("WORKER_RUN_ID", "runtime_test")
    monkeypatch.setenv("WORKER_RUN_TOKEN", "t" * 48)
    monkeypatch.setenv("WORKER_GATEWAY_URL", "http://example.com:8765")
    with pytest.raises(worker_runtime.WorkerRuntimeError, match="configuration"):
        worker_runtime.ask_model([{"role": "user", "content": "hi"}], "system")


def test_agent_emits_events_and_completes_a_basic_tool_task(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(worker_runtime, "PROJECT_DIR", tmp_path)
    replies = iter([
        _plan_reply(),
        json.dumps({
            "tool": "worker_write_file",
            "args": {"path": "result.txt", "content": "done"},
            "progress": "Writing the requested result.",
        }),
        json.dumps({"final": "Saved result.txt."}),
    ])
    monkeypatch.setattr(worker_runtime, "ask_model", lambda *_args: next(replies))
    events = []
    monkeypatch.setattr(worker_runtime, "emit_event", lambda *args, **kwargs: events.append((args, kwargs)))

    result = worker_runtime.run_agent("Create a small result file.")

    assert result == "Saved result.txt."
    assert (tmp_path / "result.txt").read_text(encoding="utf-8") == "done"
    event_types = [event[0][0] for event in events]
    assert event_types == [
        "run_started", "task_plan", "progress", "tool_started",
        "tool_finished", "task_finished",
    ]
    assert "Progress: Writing the requested result." in capsys.readouterr().out


def test_worker_model_failures_are_reported_and_raise(monkeypatch):
    events = []
    monkeypatch.setattr(
        worker_runtime,
        "ask_model",
        lambda *_args: (_ for _ in ()).throw(TimeoutError("provider timed out")),
    )
    monkeypatch.setattr(
        worker_runtime,
        "emit_event",
        lambda *args, **kwargs: events.append((args, kwargs)),
    )

    with pytest.raises(worker_runtime.WorkerRuntimeError, match="Model request failed"):
        worker_runtime.run_agent("Complete the task.")

    assert events[-1][0][0] == "error"
    assert events[-1][1]["status"] == "failure"


def test_worker_agent_stops_at_model_step_limit(monkeypatch):
    calls = []
    tool_calls = []
    monkeypatch.setattr(
        worker_runtime,
        "ask_model",
        lambda *_args: calls.append(True)
        or (_plan_reply() if len(calls) == 1 else json.dumps({
            "tool": "worker_list_files", "args": {"path": "."}
        })),
    )
    monkeypatch.setattr(
        worker_runtime,
        "execute_tool",
        lambda *_args: tool_calls.append(True) or {"files": []},
    )
    monkeypatch.setattr(worker_runtime, "emit_event", lambda *_args, **_kwargs: None)

    with pytest.raises(worker_runtime.WorkerRuntimeError, match="step limit"):
        worker_runtime.run_agent("Keep going indefinitely.")

    assert len(calls) == worker_runtime.MAX_MODEL_STEPS
    assert len(tool_calls) == worker_runtime.MAX_MODEL_STEPS - 2


def test_plan_parser_rejects_unsafe_or_excessive_test_paths():
    with pytest.raises(ValueError, match="under tests"):
        worker_runtime.parse_plan_reply(_plan_reply(["../outside.py"]))
    plan = json.loads(_plan_reply())
    plan["plan"]["acceptance_checks"] = [
        {
            "id": f"check-{index}",
            "description": "Run a focused test.",
            "input": {},
            "expected": True,
            "test_paths": [f"tests/test_{index}_{path}.py" for path in range(5)],
        }
        for index in range(2)
    ]
    with pytest.raises(ValueError, match="at most 8"):
        worker_runtime.parse_plan_reply(json.dumps(plan))


def test_model_reply_parser_rejects_non_object_and_unknown_shapes():
    with pytest.raises(ValueError):
        worker_runtime.parse_reply("[]")
    with pytest.raises(ValueError):
        worker_runtime.parse_reply('{"tool": 123, "args": {}}')
    with pytest.raises(ValueError):
        worker_runtime.parse_reply('{"final":"No", "status":"pending"}')


def test_worker_reported_failure_exits_nonzero_for_master_fallback(monkeypatch, capsys):
    events = []
    replies = iter([
        _plan_reply(),
        json.dumps({
            "final": "The requested operation is unavailable.",
            "status": "failure",
        }),
    ])
    monkeypatch.setattr(
        worker_runtime,
        "ask_model",
        lambda *_args: next(replies),
    )
    monkeypatch.setattr(
        worker_runtime,
        "emit_event",
        lambda *args, **kwargs: events.append((args, kwargs)),
    )

    assert worker_runtime.main(["Complete the task."]) == 1
    assert any(
        event[0][0] == "task_finished" and event[1].get("status") == "failure"
        for event in events
    )
    assert "Worker failed" in capsys.readouterr().err