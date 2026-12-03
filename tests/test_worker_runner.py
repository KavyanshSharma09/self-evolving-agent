"""Tests for minimal worker staging, supervision, and Docker isolation."""

import json
import pathlib
import secrets
import shutil
import subprocess

import pytest

import sandbox
import worker_runner
import worker_gateway


def test_run_copy_contains_only_minimal_runtime_workspace_and_selected_sources(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "harness.py").write_text("before\n", encoding="utf-8")
    (source / "unselected.py").write_text("not copied\n", encoding="utf-8")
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

    run = worker_runner.create_worker_run(
        source,
        tmp_path / "runs",
        run_id="run_1",
        source_paths=["harness.py", "remove.txt"],
    )
    assert (run["baseline_dir"] / "harness.py").read_text(encoding="utf-8") == "before\n"
    assert (run["baseline_dir"] / worker_runner.WORKER_RUNTIME_PATH).is_file()
    assert not (run["worker_dir"] / "unselected.py").exists()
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


def test_selected_source_paths_reject_unsafe_or_non_file_inputs(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "folder").mkdir()
    (source / "folder" / "module.py").write_text("pass\n", encoding="utf-8")
    (source / ".env").write_text("secret", encoding="utf-8")
    (source / "tools").mkdir()
    (source / "tools" / "registry.json").write_text("{}\n", encoding="utf-8")

    for path in ("../outside.py", ".env", "folder", "tools/registry.json"):
        with pytest.raises(ValueError):
            worker_runner._validate_source_file(source, path)

    outside = tmp_path / "outside.py"
    outside.write_text("pass\n", encoding="utf-8")
    try:
        (source / "link.py").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable")
    with pytest.raises(ValueError, match="symbolic link"):
        worker_runner._validate_source_file(source, "link.py")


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
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    runtime_package = runtime_root / "isolated_worker"
    runtime_package.mkdir()
    (runtime_package / "runtime.py").write_text("x", encoding="utf-8")
    runs = tmp_path / "runs"
    monkeypatch.setattr(worker_runner, "MAX_COPY_BYTES", 2)
    monkeypatch.setattr(worker_runner, "PROJECT_ROOT", runtime_root)

    with pytest.raises(worker_runner.WorkerRunError, match="copy limits"):
        worker_runner.create_worker_run(
            source, runs, run_id="limited", source_paths=["large.txt"]
        )
    assert not (runs / "limited").exists()


def _create_runtime_candidate(tmp_path, monkeypatch, test_status="success"):
    project = tmp_path / "project"
    runtime_dir = project / "isolated_worker"
    runtime_dir.mkdir(parents=True)
    runtime_file = runtime_dir / "runtime.py"
    runtime_file.write_text("VALUE = 1\n", encoding="utf-8")
    runs = tmp_path / "runs"
    monkeypatch.setattr(worker_runner, "PROJECT_ROOT", project)
    run = worker_runner.create_worker_run(project, runs, run_id="upgrade")
    candidate_path = run["worker_dir"] / worker_runner.WORKER_RUNTIME_PATH
    candidate_path.write_text("VALUE = 2\n", encoding="utf-8")
    test_events = [{
            "run_id": "upgrade",
            "sequence": 1,
            "type": "tool_finished",
            "tool": "worker_run_tests",
            "status": "success",
        }, {
            "run_id": "upgrade",
            "sequence": 2,
            "type": "tool_finished",
            "tool": "worker_run_tests",
            "status": test_status,
        }]
    (run["run_dir"] / "events.jsonl").write_text(
        "\n".join(json.dumps(event) for event in test_events) + "\n",
        encoding="utf-8",
    )
    record = json.loads((run["run_dir"] / "run.json").read_text(encoding="utf-8"))
    record["status"] = "completed"
    record["error"] = None
    record["worker_runtime"] = worker_runner._worker_runtime_candidate(
        run["run_dir"], run["baseline_dir"], run["worker_dir"], task_succeeded=True
    )
    worker_runner._write_record(run["run_dir"], record)
    return project, runs, run, runtime_file


def test_runtime_candidate_requires_exact_approval_and_can_be_rolled_back(
    tmp_path, monkeypatch
):
    project, runs, run, active_runtime = _create_runtime_candidate(tmp_path, monkeypatch)
    record = json.loads((run["run_dir"] / "run.json").read_text(encoding="utf-8"))
    candidate_hash = record["worker_runtime"]["candidate_sha256"]
    previous_hash = record["worker_runtime"]["active_sha256"]

    assert record["worker_runtime"]["candidate_status"] == "pending_review"
    rejected = worker_runner.promote_worker_runtime(
        "upgrade", "approve", project_root=project, runs_root=runs
    )
    assert rejected["error"] == "approval_phrase_mismatch"
    assert active_runtime.read_text(encoding="utf-8") == "VALUE = 1\n"

    promoted = worker_runner.promote_worker_runtime(
        "upgrade",
        "promote worker runtime upgrade",
        project_root=project,
        runs_root=runs,
    )
    assert promoted["ok"] is True
    assert promoted["active_sha256"] == candidate_hash
    assert active_runtime.read_text(encoding="utf-8") == "VALUE = 2\n"

    releases = worker_runner.list_worker_runtime_releases(
        project_root=project, runs_root=runs
    )
    assert {item["sha256"] for item in releases["releases"]} == {
        previous_hash, candidate_hash
    }

    rolled_back = worker_runner.rollback_worker_runtime(
        previous_hash,
        f"rollback worker runtime {previous_hash}",
        project_root=project,
        runs_root=runs,
    )
    assert rolled_back["ok"] is True
    assert active_runtime.read_text(encoding="utf-8") == "VALUE = 1\n"


def test_runtime_candidate_requires_latest_worker_test_to_pass(tmp_path, monkeypatch):
    project, runs, run, active_runtime = _create_runtime_candidate(
        tmp_path, monkeypatch, test_status="failure"
    )
    record = json.loads((run["run_dir"] / "run.json").read_text(encoding="utf-8"))

    assert record["worker_runtime"]["candidate_status"] == "not_promotable"
    assert record["worker_runtime"]["tests_passed"] is False
    result = worker_runner.promote_worker_runtime(
        "upgrade",
        "promote worker runtime upgrade",
        project_root=project,
        runs_root=runs,
    )
    assert result["ok"] is False
    assert active_runtime.read_text(encoding="utf-8") == "VALUE = 1\n"


def test_runtime_candidate_does_not_activate_supporting_package_changes(
    tmp_path, monkeypatch
):
    _project, _runs, run, _active_runtime = _create_runtime_candidate(
        tmp_path, monkeypatch
    )
    (run["worker_dir"] / "isolated_worker" / "helper.py").write_text(
        "VALUE = 2\n", encoding="utf-8"
    )

    runtime = worker_runner._worker_runtime_candidate(
        run["run_dir"],
        run["baseline_dir"],
        run["worker_dir"],
        task_succeeded=True,
    )

    assert runtime["candidate_status"] == "not_promotable"
    assert "only isolated_worker/runtime.py is activated" in runtime["reason"].lower()


def test_runtime_promotion_rejects_stale_active_runtime(tmp_path, monkeypatch):
    project, runs, _run, active_runtime = _create_runtime_candidate(tmp_path, monkeypatch)
    active_runtime.write_text("VALUE = 3\n", encoding="utf-8")

    result = worker_runner.promote_worker_runtime(
        "upgrade",
        "promote worker runtime upgrade",
        project_root=project,
        runs_root=runs,
    )

    assert result["ok"] is False
    assert "changed since this candidate" in result["detail"]
    assert active_runtime.read_text(encoding="utf-8") == "VALUE = 3\n"


def test_runtime_rollback_rejects_invalid_python_release(tmp_path, monkeypatch):
    project = tmp_path / "project"
    runtime_dir = project / "isolated_worker"
    runtime_dir.mkdir(parents=True)
    active_runtime = runtime_dir / "runtime.py"
    active_runtime.write_text("VALUE = 1\n", encoding="utf-8")
    runs = tmp_path / "runs"
    releases_root = runs / "runtime_releases"
    releases_root.mkdir(parents=True)
    invalid_runtime = b"def broken(:\n"
    invalid_hash = worker_runner._sha256(invalid_runtime)
    worker_runner._store_runtime_release(
        releases_root,
        invalid_runtime,
        invalid_hash,
        parent_sha256=None,
        source_run_id=None,
    )
    monkeypatch.setattr(worker_runner, "PROJECT_ROOT", project)

    result = worker_runner.rollback_worker_runtime(
        invalid_hash,
        f"rollback worker runtime {invalid_hash}",
        project_root=project,
        runs_root=runs,
    )

    assert result["ok"] is False
    assert "not valid Python source" in result["detail"]
    assert active_runtime.read_text(encoding="utf-8") == "VALUE = 1\n"


def test_runtime_promotion_rechecks_persisted_test_events(tmp_path, monkeypatch):
    project, runs, run, active_runtime = _create_runtime_candidate(tmp_path, monkeypatch)
    (run["run_dir"] / "events.jsonl").write_text(
        json.dumps({
            "run_id": "upgrade",
            "sequence": 1,
            "type": "tool_finished",
            "tool": "worker_run_tests",
            "status": "failure",
        }) + "\n",
        encoding="utf-8",
    )

    result = worker_runner.promote_worker_runtime(
        "upgrade",
        "promote worker runtime upgrade",
        project_root=project,
        runs_root=runs,
    )

    assert result["ok"] is False
    assert "tests must pass" in result["detail"]
    assert active_runtime.read_text(encoding="utf-8") == "VALUE = 1\n"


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
    assert mounts == [f"{tmp_path}:/workspace/project:rw"]
    assert "WORKER_PROJECT_DIR=/workspace/project" in command
    assert "/workspace/project/isolated_worker/runtime.py" in command
    assert "main.py" not in command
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
        source_paths=["main.py"],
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
    assert str(work) + ":/workspace/project:rw" in worker_command
    assert "WORKER_PROJECT_DIR=/workspace/project" in worker_command
    assert "/workspace/project/isolated_worker/runtime.py" in worker_command
    assert not any("API_KEY" in arg or ".env" in arg for arg in worker_command)


def test_real_worker_run_edits_only_selected_sources_and_returns_patch(tmp_path, monkeypatch):
    docker_bin = shutil.which("docker")
    if not docker_bin or not sandbox.is_docker_available():
        pytest.skip("Docker daemon is not reachable")
    for image_name in (sandbox.WORKER_IMAGE, sandbox.GATEWAY_IMAGE):
        image = subprocess.run(
            [docker_bin, "image", "inspect", image_name],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if image.returncode != 0:
            pytest.skip(f"Required image has not been built: {image_name}")

    source = tmp_path / "source"
    source.mkdir()
    module_source = 'VALUE = "before"\n'
    (source / "module.py").write_text(module_source, encoding="utf-8")
    (source / "test_module.py").write_text(
        'from module import VALUE\n\ndef test_value_is_updated():\n    assert VALUE == "after"\n',
        encoding="utf-8",
    )
    (source / "unselected.py").write_text("MUST_NOT_BE_STAGED = True\n", encoding="utf-8")

    def model_ask(messages, system, config):
        tool_results = [
            message for message in messages
            if message["role"] == "user" and message["content"].startswith("Tool result:")
        ]
        if not tool_results:
            return json.dumps({"tool": "worker_read_file", "args": {"path": "module.py"}})
        if len(tool_results) == 1:
            return json.dumps({
                "tool": "worker_write_file",
                "args": {"path": "module.py", "content": 'VALUE = "after"\n'},
            })
        if len(tool_results) == 2:
            return json.dumps({
                "tool": "worker_run_tests",
                "args": {"paths": ["test_module.py"], "timeout": 30},
            })
        return json.dumps({"final": "Updated module.py and verified its test."})

    monkeypatch.setattr(
        worker_runner,
        "HostBroker",
        lambda run_dir, run_id: worker_gateway.HostBroker(
            run_dir, run_id, model_ask=model_ask
        ),
    )
    result = worker_runner.run_worker_task(
        "Update module.py so the supplied test passes.",
        run_id=secrets.token_hex(8),
        source_root=source,
        runs_root=tmp_path / "runs",
        source_paths=["module.py", "test_module.py"],
        timeout=90,
    )

    assert result["ok"] is True, result
    assert result["source_files"] == ["module.py", "test_module.py"]
    assert result["file_changes"] == [{"path": "module.py", "status": "modified"}]
    assert (source / "module.py").read_text(encoding="utf-8") == module_source
    patch = pathlib.Path(result["patch_path"]).read_text(encoding="utf-8")
    assert '-VALUE = "before"' in patch
    assert '+VALUE = "after"' in patch
    assert "unselected.py" not in patch


def test_worker_container_real_docker_isolation(tmp_path):
    docker_bin = shutil.which("docker")
    if not docker_bin or not sandbox.is_docker_available():
        pytest.skip("Docker daemon is not reachable")
    for image_name in (sandbox.WORKER_IMAGE, sandbox.GATEWAY_IMAGE):
        image = subprocess.run(
            [docker_bin, "image", "inspect", image_name],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if image.returncode != 0:
            pytest.skip(f"Required image has not been built: {image_name}")

    run_id = secrets.token_hex(8)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    work = tmp_path / "project"
    work.mkdir()
    runtime_dir = work / "isolated_worker"
    runtime_dir.mkdir()
    shutil.copyfile(
        pathlib.Path(worker_runner.__file__).parent
        / pathlib.PurePosixPath(worker_runner.WORKER_RUNTIME_PATH),
        runtime_dir / "runtime.py",
    )
    (work / "test_isolation.py").write_text(
        "import os, pathlib, socket\n"
        "def test_container_boundary():\n"
        "    assert os.getuid() != 0\n"
        "    try:\n"
        "        socket.create_connection(('1.1.1.1', 443), timeout=2).close()\n"
        "    except OSError:\n"
        "        pass\n"
        "    else:\n"
        "        raise AssertionError('public egress is available')\n"
        "    try:\n"
        "        pathlib.Path('/worker_root_write').write_text('bad')\n"
        "    except OSError:\n"
        "        pass\n"
        "    else:\n"
        "        raise AssertionError('container root is writable')\n"
        "    assert 'WORKER_RUN_TOKEN' not in os.environ\n"
        "    assert 'GEMINI_API_KEY' not in os.environ\n"
        "    pathlib.Path('worker-output.txt').write_text('isolated')\n"
    , encoding="utf-8")

    def model_ask(messages, system, config):
        if any(message["content"].startswith("Tool result:") for message in messages):
            return json.dumps({"final": "Isolation checks passed."})
        return json.dumps({
            "tool": "worker_run_tests",
            "args": {"paths": ["test_isolation.py"], "timeout": 30},
        })

    broker = worker_gateway.HostBroker(run_dir, run_id, model_ask=model_ask)
    network = sandbox.create_worker_network(run_id)
    if not network["ok"] and network.get("error") == "docker_unavailable":
        pytest.skip("Docker daemon became unavailable before worker setup")
    assert network["ok"] is True, network
    token = secrets.token_urlsafe(32)
    broker.start()
    relay = None
    try:
        relay = sandbox.start_worker_gateway(
            run_id, network["network_name"], str(broker.exchange_dir), token
        )
        assert relay["ok"] is True, relay
        result = sandbox.run_worker_container(
            str(work),
            "Check this container's isolation by running the supplied pytest test.",
            run_id,
            f"http://worker-gateway:{worker_gateway.RELAY_PORT}",
            token,
            timeout=60,
            network_name=network["network_name"],
        )
    finally:
        if relay and relay.get("ok"):
            sandbox.stop_worker_gateway(run_id)
        broker.stop()
        broker.cleanup_exchange()
        sandbox.remove_worker_network(run_id)

    assert result["ok"] is True, result
    assert result["stdout"].strip().splitlines()[-1] == "FINAL: Isolation checks passed."
    assert (work / "worker-output.txt").read_text(encoding="utf-8") == "isolated"
