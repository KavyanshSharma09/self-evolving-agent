"""Tests for the isolated full-agent worker runtime."""

import json
import pathlib
import shutil
import subprocess
import time

import pytest

import sandbox
import worker_runner


def test_run_copy_excludes_secrets_state_and_symlinks_and_tracks_diff(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "harness.py").write_text("before\n", encoding="utf-8")
    (source / ".env").write_text("GEMINI_API_KEY=secret", encoding="utf-8")
    (source / "private.pem").write_text("private", encoding="utf-8")
    (source / "logs").mkdir()
    (source / "logs" / "validation.json").write_text("[]", encoding="utf-8")
    (source / ".git").mkdir()
    (source / ".git" / "config").write_text("remote", encoding="utf-8")
    (source / "workspace").mkdir()
    (source / "workspace" / "keep.txt").write_text("keep", encoding="utf-8")
    (source / "tools").mkdir()
    (source / "tools" / "registry.json").write_text("{}\n", encoding="utf-8")
    (source / "remove.txt").write_text("remove", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    try:
        (source / "escape.txt").symlink_to(outside)
    except (OSError, NotImplementedError):
        pass

    run = worker_runner.create_worker_run(source, tmp_path / "runs", run_id="run_1")
    assert (run["baseline_dir"] / "harness.py").read_text(encoding="utf-8") == "before\n"
    assert not (run["worker_dir"] / ".env").exists()
    assert not (run["worker_dir"] / "private.pem").exists()
    assert not (run["worker_dir"] / "logs").exists()
    assert not (run["worker_dir"] / ".git").exists()
    assert (run["worker_dir"] / "workspace" / "keep.txt").is_file()
    assert not (run["worker_dir"] / "escape.txt").exists()

    (run["worker_dir"] / "harness.py").write_text("after\n", encoding="utf-8")
    (run["worker_dir"] / "remove.txt").unlink()
    (run["worker_dir"] / "added.txt").write_text("new\n", encoding="utf-8")
    changes = worker_runner.compute_file_changes(run["baseline_dir"], run["worker_dir"])
    assert [(item["path"], item["status"]) for item in changes] == [
        ("added.txt", "added"),
        ("harness.py", "modified"),
        ("remove.txt", "deleted"),
    ]
    assert "-before" in changes[1]["diff"] and "+after" in changes[1]["diff"]
    assert (source / "harness.py").read_text(encoding="utf-8") == "before\n"
    assert (source / "tools" / "registry.json").read_text(encoding="utf-8") == "{}\n"


def test_empty_added_and_deleted_files_have_patch_headers(tmp_path):
    baseline = tmp_path / "baseline"
    worker = tmp_path / "worker"
    baseline.mkdir()
    worker.mkdir()
    (baseline / "removed-empty.txt").write_bytes(b"")
    (worker / "added-empty.txt").write_bytes(b"")

    changes = worker_runner.compute_file_changes(baseline, worker)
    patch_path = worker_runner._write_patch(tmp_path, changes)
    patch = patch_path.read_text(encoding="utf-8")

    assert "--- /dev/null\n+++ worker/added-empty.txt\n" in patch
    assert "--- baseline/removed-empty.txt\n+++ /dev/null\n" in patch


def test_run_ids_are_unique_and_reject_traversal(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    runs = tmp_path / "runs"
    worker_runner.create_worker_run(source, runs, run_id="same")
    with pytest.raises(FileExistsError):
        worker_runner.create_worker_run(source, runs, run_id="same")
    with pytest.raises(ValueError):
        worker_runner.create_worker_run(source, runs, run_id="../escape")
    assert not (tmp_path / "escape").exists()


def test_run_retention_prunes_only_old_completed_runs(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "main.py").write_text("pass\n", encoding="utf-8")
    runs = tmp_path / "runs"
    runs.mkdir()
    unrelated = runs / "notes"
    unrelated.mkdir()
    (unrelated / "keep.txt").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(worker_runner, "MAX_RETAINED_RUNS", 1)

    first = worker_runner.create_worker_run(source, runs, run_id="first")
    first_record = json.loads((first["run_dir"] / "run.json").read_text(encoding="utf-8"))
    first_record["status"] = "completed"
    worker_runner._write_record(first["run_dir"], first_record)
    second = worker_runner.create_worker_run(source, runs, run_id="second")

    assert not first["run_dir"].exists()
    assert second["run_dir"].is_dir()
    assert (unrelated / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_run_copy_size_limit_leaves_no_partial_run(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "large.txt").write_text("too large", encoding="utf-8")
    runs = tmp_path / "runs"
    monkeypatch.setattr(worker_runner, "MAX_COPY_BYTES", 2)

    with pytest.raises(worker_runner.WorkerRunError, match="copy limits"):
        worker_runner.create_worker_run(source, runs, run_id="limited")
    assert not (runs / "limited").exists()


def test_worker_copy_rejects_symlink_created_by_worker(tmp_path, monkeypatch):
    baseline = tmp_path / "baseline"
    worker = tmp_path / "worker"
    baseline.mkdir()
    worker.mkdir()
    link = worker / "link"
    link.write_text("simulated link", encoding="utf-8")
    original_is_symlink = pathlib.Path.is_symlink
    monkeypatch.setattr(
        pathlib.Path,
        "is_symlink",
        lambda path: path == link or original_is_symlink(path),
    )
    with pytest.raises(worker_runner.WorkerRunError, match="symbolic link"):
        worker_runner.compute_file_changes(baseline, worker)


def test_missing_docker_and_gateway_fail_closed_without_fallback(monkeypatch, tmp_path):
    work = tmp_path / "worker"
    work.mkdir()
    monkeypatch.setattr(sandbox.shutil, "which", lambda _: "docker")
    monkeypatch.setattr(sandbox, "is_docker_available", lambda: False)
    monkeypatch.setattr(sandbox, "_run_raw_subprocess", lambda *args, **kwargs: pytest.fail("must not use subprocess fallback"))
    result = sandbox.run_worker_container(
        str(work), "task", "abc123", "http://worker-gateway:9000", "scoped-token"
    )
    assert result["ok"] is False
    assert result["error"] == "docker_unavailable"

    no_gateway = sandbox.run_worker_container(str(work), "task", "abc123", "", "")
    assert no_gateway["ok"] is False
    assert no_gateway["error"] == "gateway_unavailable"


def test_worker_container_command_has_only_worker_mount_and_hardening(tmp_path):
    command = sandbox._worker_container_command(
        "docker", "agent-worker-run1", str(tmp_path), "run1", "task",
        "http://worker-gateway:8765", "run-scoped-token",
    )
    for option in (
        "--network", "agent-worker-run1", "--read-only", "--pids-limit", "128",
        "--user", "65534:65534", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true", "--memory", "1024m",
    ):
        assert option in command
    mounts = [command[index + 1] for index, value in enumerate(command[:-1]) if value == "-v"]
    assert mounts == [f"{tmp_path}:/workspace:rw"]
    assert not any(".env" in value or "API_KEY" in value for value in command)
    assert "--privileged" not in command
    assert "--network=host" not in command


def test_run_worker_task_persists_failed_docker_attempt_and_patch(monkeypatch, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "main.py").write_text("print('master')\n", encoding="utf-8")
    class FakeBroker:
        def __init__(self, run_dir, run_id):
            self.exchange_dir = pathlib.Path(run_dir) / "exchange"
            self.exchange_dir.mkdir()

        def start(self):
            return self

        def stop(self):
            return True

        def cleanup_exchange(self):
            return None

    monkeypatch.setattr(worker_runner, "HostBroker", FakeBroker)
    monkeypatch.setattr(
        worker_runner,
        "create_worker_network",
        lambda run_id: {"ok": False, "error": "docker_unavailable", "detail": "Docker unavailable"},
    )

    result = worker_runner.run_worker_task(
        "test", run_id="failed1", source_root=source, runs_root=tmp_path / "runs",
    )
    run_dir = pathlib.Path(result["run_dir"])
    record = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert record["status"] == "failed"
    assert result["error"] == "docker_unavailable"
    assert (run_dir / "changes.patch").read_text(encoding="utf-8") == ""
    assert (source / "main.py").read_text(encoding="utf-8") == "print('master')\n"


def test_internal_network_preflight_requires_gateway_and_denies_egress(monkeypatch):
    target = sandbox._gateway_target("http://worker-gateway:8123/v1/worker")
    assert target == ("worker-gateway", 8123)
    assert sandbox._gateway_target("http://127.0.0.1:8123") is None
    assert sandbox._gateway_target("https://worker-gateway:8123") is None
    captured = {}

    def fake_capture(command, timeout, output_limit):
        captured["command"] = command
        captured["timeout"] = timeout
        return {"ok": True}

    monkeypatch.setattr(sandbox, "_capture_process", fake_capture)
    assert sandbox._worker_network_preflight("docker", "isolated-net", target)["ok"]
    probe = captured["command"][-1]
    compile(probe, "worker_network_probe", "exec")
    assert "1.1.1.1" in probe
    assert "worker-gateway" in probe


def test_worker_launch_uses_internal_network_and_cleans_it_up(monkeypatch, tmp_path):
    work = tmp_path / "worker"
    work.mkdir()
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if command[1:3] == ["network", "inspect"]:
            return sandbox.subprocess.CompletedProcess(
                command,
                0,
                stdout='[{"Internal": true, "Driver": "bridge", "Labels": {"com.self-evolving-agent.worker": "true"}}]',
                stderr="",
            )
        return sandbox.subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    captured = []

    def fake_capture(command, timeout, output_limit=sandbox.WORKER_OUTPUT_LIMIT):
        captured.append(command)
        return {"ok": True, "exit_code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(sandbox.shutil, "which", lambda _: "docker")
    monkeypatch.setattr(sandbox, "is_docker_available", lambda: True)
    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)
    monkeypatch.setattr(sandbox, "_capture_process", fake_capture)
    result = sandbox.run_worker_container(
        str(work), "task", "run123", "http://worker-gateway:9000/v1/worker", "scoped-token"
    )

    assert result["ok"] is True
    assert calls[0][1:5] == ["network", "create", "--driver", "bridge"]
    assert "--internal" in calls[0]
    assert calls[-1][1:3] == ["network", "rm"]
    assert len(captured) == 2
    assert "1.1.1.1" in captured[0][-1]
    worker_command = captured[1]
    assert str(work) + ":/workspace:rw" in worker_command
    assert not any("API_KEY" in arg or ".env" in arg for arg in worker_command)


def test_worker_container_real_docker_isolation(tmp_path):
    docker_bin = shutil.which("docker")
    if not docker_bin or not sandbox.is_docker_available():
        pytest.skip("Docker daemon is not reachable")
    image = subprocess.run(
        [docker_bin, "image", "inspect", sandbox.WORKER_IMAGE],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if image.returncode != 0:
        pytest.skip("Worker image has not been built")

    run_id = "integration1"
    network = sandbox.create_worker_network(run_id)
    assert network["ok"] is True, network
    gateway_name = f"agent-worker-gateway-{run_id}"
    gateway_code = (
        "import socket\n"
        "server = socket.socket()\n"
        "server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        "server.bind(('0.0.0.0', 8765))\n"
        "server.listen()\n"
        "while True:\n"
        "    connection, _ = server.accept()\n"
        "    connection.close()\n"
    )
    gateway_command = [
        docker_bin, "run", "--detach", "--rm", "--init", "--name", gateway_name,
        "--network", network["network_name"], "--network-alias", "worker-gateway",
        "--memory", "128m", "--cpus", "0.25", "--pids-limit", "32",
        "--user", "65534:65534", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true", "--read-only",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=16m",
        "--entrypoint", "python", sandbox.WORKER_IMAGE, "-I", "-c", gateway_code,
    ]
    gateway_start = subprocess.run(
        gateway_command, capture_output=True, text=True, timeout=20, check=False
    )
    work = tmp_path / "worker"
    work.mkdir()
    (work / "main.py").write_text(
        "import json, os, pathlib, socket, sys\n"
        "try:\n"
        "    socket.create_connection(('1.1.1.1', 443), timeout=2).close()\n"
        "    egress_blocked = False\n"
        "except OSError:\n"
        "    egress_blocked = True\n"
        "try:\n"
        "    pathlib.Path('/worker_root_write').write_text('bad')\n"
        "    root_read_only = False\n"
        "except OSError:\n"
        "    root_read_only = True\n"
        "pathlib.Path('/workspace/worker-output.txt').write_text('isolated')\n"
        "print(json.dumps({'uid': os.getuid(), 'egress_blocked': egress_blocked, "
        "'root_read_only': root_read_only, 'workspace_writable': True, "
        "'scoped_token_present': bool(os.environ.get('WORKER_RUN_TOKEN')), "
        "'task': sys.argv[-1]}))\n",
        encoding="utf-8",
    )
    try:
        assert gateway_start.returncode == 0, gateway_start.stderr
        relay_ready = False
        for _ in range(20):
            relay_probe = subprocess.run(
                [
                    docker_bin, "run", "--rm", "--network", network["network_name"],
                    sandbox.WORKER_IMAGE, "-c",
                    "import socket; socket.create_connection(('worker-gateway', 8765), timeout=1).close()",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if relay_probe.returncode == 0:
                relay_ready = True
                break
            time.sleep(0.25)
        assert relay_ready, relay_probe.stderr
        result = sandbox.run_worker_container(
            str(work),
            "isolated task",
            run_id,
            "http://worker-gateway:8765/v1/worker",
            "integration-scoped-token",
            timeout=30,
            network_name=network["network_name"],
        )
    finally:
        subprocess.run(
            [docker_bin, "rm", "--force", gateway_name],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        sandbox.remove_worker_network(run_id)

    assert result["ok"] is True, result
    output = json.loads(result["stdout"].strip())
    assert output["uid"] != 0
    assert output["egress_blocked"] is True
    assert output["root_read_only"] is True
    assert output["workspace_writable"] is True
    assert output["scoped_token_present"] is True
    assert output["task"] == "isolated task"
    assert (work / "worker-output.txt").read_text(encoding="utf-8") == "isolated"
