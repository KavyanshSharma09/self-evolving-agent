import json
import pathlib
import re
import threading
import urllib.error
import urllib.request

import pytest

import supervisor
import worker_runner
import main


def test_app_command_uses_only_declared_writable_mounts(tmp_path):
    environment = {
        "API_KEY": "trusted-model-key",
        "MODEL": "test-model",
        "DOCKER_HOST": "tcp://must-not-be-forwarded",
    }
    command = supervisor.build_app_command(
        project_root=tmp_path,
        token="t" * 48,
        container_name="self-evolving-agent-app-test",
        environment=environment,
    )

    supervisor.verify_app_command(command, project_root=tmp_path)
    targets = []
    for index, value in enumerate(command):
        if value == "--mount":
            targets.append(dict(
                part.split("=", 1)
                for part in command[index + 1].split(",")
            )["target"])
    assert set(targets) == {target for _, target in supervisor.APP_DATA_MOUNTS}
    assert len(targets) == len(set(targets))
    assert "--read-only" in command
    assert "--cap-drop" in command
    assert "--security-opt" in command
    assert any("API_KEY=trusted-model-key" == item for item in command)
    assert not any("DOCKER_HOST" in item for item in command)
    assert not any("docker.sock" in item.casefold() for item in command)


@pytest.mark.parametrize("mutation", [
    lambda command: command.remove("--read-only"),
    lambda command: command.__setitem__(command.index("--user") + 1, "0:0"),
    lambda command: command.__setitem__(command.index("ALL"), "NET_ADMIN"),
])
def test_unsafe_app_launch_configuration_is_rejected(tmp_path, mutation):
    command = supervisor.build_app_command(
        project_root=tmp_path,
        token="t" * 48,
        container_name="self-evolving-agent-app-test",
        environment={},
    )
    mutation(command)
    with pytest.raises(supervisor.SupervisorError):
        supervisor.verify_app_command(command)


def test_main_managed_flag_delegates_to_supervisor(monkeypatch):
    calls = []
    monkeypatch.setattr(
        supervisor,
        "main",
        lambda args: calls.append(args) or 0,
    )

    with pytest.raises(SystemExit) as result:
        main.main(["--managed", "--worker", "Modify isolated worker"])

    assert result.value.code == 0
    assert calls == [["run", "--worker", "Modify isolated worker"]]


def test_app_launch_rejects_writable_mount_outside_allowlist(tmp_path):
    command = supervisor.build_app_command(
        project_root=tmp_path,
        token="t" * 48,
        container_name="self-evolving-agent-app-test",
        environment={},
    )
    mount_index = command.index("--mount") + 1
    command[mount_index] = command[mount_index].replace(
        "target=/app/workspace", "target=/app"
    )
    with pytest.raises(supervisor.SupervisorError, match="allowlist"):
        supervisor.verify_app_command(command)


def test_app_launch_rejects_mounting_untrusted_host_source(tmp_path):
    command = supervisor.build_app_command(
        project_root=tmp_path,
        token="t" * 48,
        container_name="self-evolving-agent-app-test",
        environment={},
    )
    mount_index = command.index("--mount") + 1
    command[mount_index] = command[mount_index].replace(
        str(tmp_path.resolve()), str(tmp_path.parent.resolve())
    )
    with pytest.raises(supervisor.SupervisorError, match="allowlist"):
        supervisor.verify_app_command(command, project_root=tmp_path)


class _FakeWorkerRunner:
    MAX_TASK_CHARACTERS = worker_runner.MAX_TASK_CHARACTERS
    MAX_COPY_FILES = worker_runner.MAX_COPY_FILES
    WorkerRunError = worker_runner.WorkerRunError
    _RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

    def __init__(self):
        self.calls = []

    @staticmethod
    def _validate_source_file(source_root, relative):
        if relative != "main.py":
            raise ValueError("not an approved source file")
        return pathlib.Path(source_root) / relative, relative

    def run_worker_task(self, task, **kwargs):
        self.calls.append((task, kwargs))
        return {
            "ok": True,
            "run_id": "run-123",
            "run_dir": "host-only-path",
            "patch_path": "host-only-patch",
        }


def _start_broker(tmp_path, runner):
    token = "broker-token-" + "x" * 40
    handler = supervisor._worker_handler(token, tmp_path, runner=runner)
    server = supervisor._SupervisorHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return token, server, thread


def _post_worker_request(server, token, body, *, authorization=True):
    url = f"http://127.0.0.1:{server.server_port}/v1/worker"
    headers = {"Content-Type": "application/json"}
    if authorization:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST"
    )
    return urllib.request.urlopen(request, timeout=5)


def test_worker_broker_authenticates_and_returns_container_paths(tmp_path):
    runner = _FakeWorkerRunner()
    token, server, thread = _start_broker(tmp_path, runner)
    try:
        body = {"task": "run a bounded task", "source_paths": ["main.py"], "timeout": 10}
        with pytest.raises(urllib.error.HTTPError) as error:
            _post_worker_request(server, token, body, authorization=False)
        assert error.value.code == 401
        assert runner.calls == []

        with _post_worker_request(server, token, body) as response:
            result = json.loads(response.read())
        assert result["run_dir"] == "/app/.agent_worker_runs/run-123"
        assert result["patch_path"] == "/app/.agent_worker_runs/run-123/changes.patch"
        assert runner.calls[0][0] == body["task"]
        assert runner.calls[0][1]["source_root"] == tmp_path
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_worker_broker_rejects_invalid_paths_before_starting_a_worker(tmp_path):
    runner = _FakeWorkerRunner()
    token, server, thread = _start_broker(tmp_path, runner)
    try:
        body = {"task": "test", "source_paths": ["../main.py"], "timeout": 10}
        with pytest.raises(urllib.error.HTTPError) as error:
            _post_worker_request(server, token, body)
        assert error.value.code == 400
        assert runner.calls == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_supervised_worker_client_refuses_untrusted_supervisor_urls(monkeypatch):
    monkeypatch.setenv("SUPERVISOR_URL", "http://127.0.0.1:8767")
    monkeypatch.setenv("SUPERVISOR_TOKEN", "x" * 40)
    with pytest.raises(worker_runner.WorkerRunError):
        worker_runner.run_worker_task("task")