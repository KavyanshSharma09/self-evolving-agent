"""Worker-only project editing and test tools stay inside the disposable copy."""

import json
import pathlib
import shutil
import subprocess
import sys
from types import SimpleNamespace

import harness
import main
import pytest


def test_worker_task_runs_agent_instead_of_recursively_starting_another_worker(
    monkeypatch, capsys
):
    task = "Improve the harness and add tests"
    called = []
    monkeypatch.setenv("WORKER_RUN_ID", "worker_test_1")
    monkeypatch.setattr(main, "run_agent", lambda received: called.append(received) or "tested")
    monkeypatch.setattr(
        main.worker_runner,
        "run_worker_task",
        lambda *_args, **_kwargs: pytest.fail("nested worker launch"),
    )

    main._run_task(task)

    assert called == [task]
    assert "FINAL: tested" in capsys.readouterr().out


def test_worker_cli_passes_only_explicit_source_files(monkeypatch):
    calls = []
    monkeypatch.setattr(
        main,
        "_run_worker_task",
        lambda task, source_paths=None: calls.append((task, source_paths)),
    )

    main.main([
        "--worker",
        "--files=agent_loop.py,tests/test_review_fixes.py",
        "Improve the isolated harness",
    ])

    assert calls == [(
        "Improve the isolated harness",
        ["agent_loop.py", "tests/test_review_fixes.py"],
    )]


def test_worker_files_option_forces_worker_route(monkeypatch):
    calls = []
    monkeypatch.setattr(
        main,
        "_run_task",
        lambda task, force_worker=False, source_paths=None: calls.append(
            (task, force_worker, source_paths)
        ),
    )

    main.main([
        "--worker-files=protocol.py",
        "Update the worker instructions",
    ])

    assert calls == [
        ("Update the worker instructions", True, ["protocol.py"])
    ]


def test_project_editing_tools_are_only_advertised_in_worker_mode(monkeypatch):
    monkeypatch.delenv("WORKER_RUN_ID", raising=False)
    master_tools = {item["name"] for item in harness.list_available_tools()}
    assert not master_tools.intersection({
        "worker_list_files", "worker_read_file", "worker_write_file", "worker_run_tests"
    })

    monkeypatch.setenv("WORKER_RUN_ID", "worker_test_1")
    worker_tools = {item["name"] for item in harness.list_available_tools()}
    assert {
        "worker_list_files", "worker_read_file", "worker_write_file", "worker_run_tests"
    } <= worker_tools


def test_project_file_tools_read_write_and_reject_escape(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKER_RUN_ID", "worker_test_1")
    monkeypatch.setattr(harness, "WORKER_PROJECT_DIR", tmp_path, raising=False)
    (tmp_path / "harness.py").write_text("original\n", encoding="utf-8")

    listed = harness.execute("worker_list_files", {"path": "."})
    assert "harness.py" in listed["result"]
    assert harness.execute("worker_read_file", {"path": "harness.py"})["content"] == "original\n"
    written = harness.execute(
        "worker_write_file", {"path": "harness.py", "content": "updated\n"}
    )
    assert written["ok"] is True
    assert (tmp_path / "harness.py").read_text(encoding="utf-8") == "updated\n"

    escaped = harness.execute("worker_write_file", {
        "path": "../outside.py", "content": "not allowed"
    })
    assert escaped["error"] == "path_escape"
    assert not (tmp_path.parent / "outside.py").exists()


def test_project_file_tools_reject_symlinks(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKER_RUN_ID", "worker_test_1")
    monkeypatch.setattr(harness, "WORKER_PROJECT_DIR", tmp_path, raising=False)
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    try:
        (tmp_path / "link.txt").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable")

    assert harness.execute("worker_read_file", {"path": "link.txt"})["error"] == "path_escape"
    assert harness.execute("worker_write_file", {
        "path": "link.txt", "content": "changed"
    })["error"] == "path_escape"
    assert outside.read_text(encoding="utf-8") == "outside"


def test_project_tools_are_denied_to_master_even_if_requested(monkeypatch, tmp_path):
    monkeypatch.delenv("WORKER_RUN_ID", raising=False)
    monkeypatch.setattr(harness, "WORKER_PROJECT_DIR", tmp_path, raising=False)

    assert harness.execute("worker_read_file", {"path": "harness.py"}) == {
        "error": "tool_not_allowed"
    }
    assert harness.execute("worker_write_file", {
        "path": "harness.py", "content": "master write"
    }) == {"error": "tool_not_allowed"}


def test_worker_test_runner_uses_pytest_in_copy_without_gateway_credentials(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("WORKER_RUN_ID", "worker_test_1")
    monkeypatch.setenv("WORKER_RUN_TOKEN", "secret-run-token")
    monkeypatch.setenv("WORKER_GATEWAY_URL", "http://worker-gateway:8765")
    monkeypatch.setattr(harness, "WORKER_PROJECT_DIR", tmp_path, raising=False)
    (tmp_path / "test_sample.py").write_text("def test_ok(): pass\n", encoding="utf-8")
    captured = {}

    def fake_run(command, **kwargs):
        captured.update(command=command, **kwargs)
        kwargs["stdout"].write(b"1 passed")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(harness.subprocess, "run", fake_run, raising=False)
    result = harness.execute("worker_run_tests", {
        "paths": ["test_sample.py"], "timeout": 8
    })

    assert result["ok"] is True
    assert result["exit_code"] == 0
    assert captured["command"][:3] == [sys.executable, "-m", "pytest"]
    assert captured["command"][6] == "--"
    assert captured["cwd"] == tmp_path
    assert captured["timeout"] == 8
    assert "WORKER_RUN_TOKEN" not in captured["env"]
    assert "WORKER_GATEWAY_URL" not in captured["env"]


def test_worker_test_runner_rejects_paths_outside_copy(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKER_RUN_ID", "worker_test_1")
    monkeypatch.setattr(harness, "WORKER_PROJECT_DIR", tmp_path, raising=False)
    result = harness.execute("worker_run_tests", {"paths": ["../outside"]})
    assert result["error"] == "path_escape"


def test_worker_prompt_explains_harness_edit_and_test_workflow():
    from protocol import build_worker_system_prompt

    prompt = build_worker_system_prompt([
        {"name": "worker_read_file"},
        {"name": "worker_write_file"},
        {"name": "worker_run_tests"},
    ])
    normalized = " ".join(prompt.split())

    assert "worker_read_file to inspect the relevant implementation, tests, and project guidance" in normalized
    assert "worker_write_file" in prompt
    assert "worker_run_tests" in prompt
    assert "fix failures caused by your changes, and rerun" in normalized
    assert "Summarize confirmed files changed and test outcomes" in normalized


def test_minimal_worker_runtime_tools_in_docker_image(tmp_path):
    import sandbox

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

    project = tmp_path / "worker-project"
    project.mkdir()
    (project / "test_sample.py").write_text(
        "def test_sample():\n    assert True\n", encoding="utf-8"
    )
    script = (
        "import importlib.util, json\n"
        "spec = importlib.util.spec_from_file_location('worker_runtime', '/opt/isolated_worker/runtime.py')\n"
        "runtime = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(runtime)\n"
        "read = runtime.read_file('test_sample.py')\n"
        "write = runtime.write_file('agent_loop.py', 'isolated edit\\n')\n"
        "escape = runtime.write_file('../outside.py', 'no')\n"
        "tests = runtime.run_tests(['test_sample.py'], timeout=30)\n"
        "print(json.dumps({'read': read, 'write': write, 'escape': escape, 'tests': tests}))\n"
    )
    command = [
        docker_bin, "run", "--rm", "--network", "none",
        "--memory", "256m", "--cpus", "0.5", "--pids-limit", "32",
        "--user", "65534:65534", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true", "--read-only",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=128m",
        "-v", f"{project}:/workspace/project:rw", "-w", "/workspace/project",
        "-e", "WORKER_PROJECT_DIR=/workspace/project",
        sandbox.WORKER_IMAGE, "-c", script,
    ]
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=60, check=False
    )

    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout.strip())
    assert output["read"]["content"].startswith("def test_sample")
    assert output["write"]["ok"] is True
    assert output["escape"]["error"] == "path_escape"
    assert output["tests"]["ok"] is True, output["tests"]
    assert "1 passed" in output["tests"]["output"]
    assert (project / "agent_loop.py").read_text(encoding="utf-8") == "isolated edit\n"