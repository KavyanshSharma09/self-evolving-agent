"""
Tests for sandbox isolation, security hardening, and Docker backend routing.

Run with: python -m pytest tests/test_sandbox.py -v
"""

import os
import pathlib
import tempfile
import zipfile
import pytest

import harness
import sandbox


class TestWorkspaceConfinement:
    def test_subprocess_confinement_blocks_writing_tool_entry(self, tmp_path, monkeypatch):
        """The subprocess backend must not let a tool overwrite its own script."""
        monkeypatch.setenv("USE_DOCKER", "false")
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        tool_script = tmp_path / "tool.py"
        original = '''
import json, pathlib
try:
    pathlib.Path(__file__).write_text("modified", encoding="utf-8")
    print(json.dumps({"wrote": True}))
except Exception as exc:
    print(json.dumps({"error": type(exc).__name__}))
'''
        tool_script.write_text(original, encoding="utf-8")

        result = sandbox.run_tool(str(tool_script), {}, cwd=str(workspace))

        assert result["ok"] is True
        assert result["output"].get("error") == "PermissionError"
        assert tool_script.read_text(encoding="utf-8") == original

    def test_subprocess_confinement_blocks_external_read(self, tmp_path, monkeypatch):
        """Tool in subprocess sandbox cannot read files outside its workspace."""
        monkeypatch.setenv("USE_DOCKER", "false")
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        secret_file = tmp_path / "secret.txt"
        secret_file.write_text("SUPER_SECRET_DATA", encoding="utf-8")

        leak_script = tmp_path / "leak.py"
        leak_script.write_text(f"""
import json, pathlib
try:
    data = pathlib.Path(r"{secret_file}").read_text(encoding="utf-8")
    print(json.dumps({{"leaked": data}}))
except Exception as e:
    print(json.dumps({{"error": type(e).__name__, "message": str(e)}}))
""")
        res = sandbox.run_tool(str(leak_script), {}, cwd=str(workspace))
        assert res["ok"] is True
        # Should catch PermissionError from the sandbox wrapper
        assert res["output"].get("error") == "PermissionError" or "Access denied" in res["output"].get("message", "")

    def test_subprocess_confinement_blocks_external_write(self, tmp_path, monkeypatch):
        """Tool in subprocess sandbox cannot write files outside its workspace."""
        monkeypatch.setenv("USE_DOCKER", "false")
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        target_file = tmp_path / "pwned.txt"

        write_script = tmp_path / "write_outside.py"
        write_script.write_text(f"""
import json, pathlib
try:
    pathlib.Path(r"{target_file}").write_text("hacked", encoding="utf-8")
    print(json.dumps({{"wrote": True}}))
except Exception as e:
    print(json.dumps({{"error": type(e).__name__, "message": str(e)}}))
""")
        res = sandbox.run_tool(str(write_script), {}, cwd=str(workspace))
        assert res["ok"] is True
        assert not target_file.exists()
        assert res["output"].get("error") == "PermissionError" or "Access denied" in res["output"].get("message", "")

    def test_workspace_sibling_directory_blocked(self, tmp_path, monkeypatch):
        """A directory named 'workspace_sibling' must not be accessible via path prefix bug."""
        ws = tmp_path / "workspace"
        ws.mkdir()
        ws_sibling = tmp_path / "workspace_sibling"
        ws_sibling.mkdir()
        (ws_sibling / "secret.txt").write_text("SECRET", encoding="utf-8")

        monkeypatch.setattr(harness, "WORKSPACE_DIR", ws)
        # Attempt relative escape using sibling name
        res = harness.execute("ws_write", {"path": "../workspace_sibling/secret.txt", "content": "attack"})
        assert "error" in res
        assert res["error"] == "path_escape"

        res_list = harness.execute("ws_list", {"path": "../workspace_sibling"})
        assert "error" in res_list
        assert res_list["error"] == "path_escape"


class TestStaticSecurityCheck:
    def test_run_code_blocks_unauthorized_imports(self, tmp_path, monkeypatch):
        """_run_code rejects dangerous imports via static check before running."""
        ws = tmp_path / "workspace"
        ws.mkdir()
        monkeypatch.setattr(harness, "WORKSPACE_DIR", ws)

        # Network module
        res = harness.execute("run_code", {"code": "import socket\ns = socket.socket()"})
        assert res["ok"] is False
        assert res["error"] == "static_check_failed"

        # Subprocess module
        res2 = harness.execute("run_code", {"code": "import subprocess\nsubprocess.run(['ls'])"})
        assert res2["ok"] is False
        assert res2["error"] == "static_check_failed"

        # __import__ call
        res3 = harness.execute("run_code", {"code": "m = __import__('os')"})
        assert res3["ok"] is False
        assert res3["error"] == "static_check_failed"

    def test_run_code_allows_safe_code(self, tmp_path, monkeypatch):
        """_run_code executes safe python code normally."""
        ws = tmp_path / "workspace"
        ws.mkdir()
        monkeypatch.setattr(harness, "WORKSPACE_DIR", ws)

        code = "print('hello from sandbox')"
        monkeypatch.setattr(sandbox, "is_docker_available", lambda: True)
        monkeypatch.setattr(sandbox, "_backup_workspace", lambda _cwd: None)
        monkeypatch.setattr(
            sandbox,
            "_run_raw_docker",
            lambda *_args, **_kwargs: {
                "ok": True,
                "stdout": "hello from sandbox\n",
                "stderr": "",
                "exit_code": 0,
            },
        )
        res = harness.execute("run_code", {"code": code})
        assert res["ok"] is True
        assert "hello from sandbox" in res["stdout"]

    @pytest.mark.parametrize("code", [
        "import os\nos.system('echo unsafe')",
        "import os\nos.popen('echo unsafe')",
    ])
    def test_static_check_rejects_os_process_calls(self, code):
        manifest = {"permissions": {}}
        result = harness._static_check(code, manifest)
        assert result["ok"] is False
        assert any("OS process call" in detail for detail in result["details"])

    def test_run_code_never_falls_back_to_subprocess(self, monkeypatch, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        monkeypatch.setattr(harness, "WORKSPACE_DIR", workspace)
        monkeypatch.setattr(sandbox, "is_docker_available", lambda: False)
        monkeypatch.setattr(
            sandbox,
            "_run_raw_subprocess",
            lambda *_args, **_kwargs: pytest.fail("untrusted code must not run locally"),
        )

        result = harness.execute("run_code", {"code": "print('no local run')"})

        assert result["ok"] is False
        assert result["error"] == "docker_unavailable"

    def test_require_docker_never_falls_back_to_subprocess(self, monkeypatch, tmp_path):
        monkeypatch.setattr(sandbox, "is_docker_available", lambda: False)
        monkeypatch.setattr(
            sandbox,
            "_run_tool_subprocess",
            lambda *_args, **_kwargs: pytest.fail("candidate code must not run locally"),
        )

        result = sandbox.run_tool(
            str(tmp_path / "candidate.py"), {}, require_docker=True
        )

        assert result["ok"] is False
        assert result["error"] == "docker_unavailable"

    def test_ast_fallback_static_check(self):
        """Static check via AST catches forbidden modules accurately."""
        manifest = {"permissions": {}}
        code = "import socket\nimport sys"
        res = harness._static_check_ast(code, manifest)
        assert res["ok"] is False
        assert any("socket" in d for d in res["details"])

        # With permission granted
        manifest_perm = {"permissions": {"network": True}}
        res_perm = harness._static_check_ast(code, manifest_perm)
        assert res_perm["ok"] is True


class TestSecretScrubbing:
    def test_scrub_removes_api_keys(self, monkeypatch):
        """_scrub removes API keys from error messages."""
        monkeypatch.setenv("API_KEY", "SECRET_KEY_123456789")
        dirty = "Error communicating with endpoint using key SECRET_KEY_123456789 at line 4"
        clean = harness._scrub(dirty)
        assert "SECRET_KEY_123456789" not in clean
        assert "[REDACTED]" in clean


class TestDockerSandboxBackend:
    def test_docker_toggle_flag(self, monkeypatch):
        """USE_DOCKER environment variable toggles docker status."""
        monkeypatch.delenv("USE_DOCKER", raising=False)
        assert sandbox.is_docker_enabled() is False

        monkeypatch.setenv("USE_DOCKER", "true")
        assert sandbox.is_docker_enabled() is True

        monkeypatch.setenv("USE_DOCKER", "false")
        assert sandbox.is_docker_enabled() is False

    def test_docker_backend_routes_and_handles_unavailable(self, monkeypatch, tmp_path):
        """Docker unavailability uses the reported best-effort fallback for ordinary tools."""
        monkeypatch.setenv("USE_DOCKER", "true")
        script = tmp_path / "test_tool.py"
        script.write_text("import sys, json; print(json.dumps({'status': 'ok'}))")

        res = sandbox.run_tool(str(script), {}, cwd=str(tmp_path))
        # res must return structured dict, never crash
        assert isinstance(res, dict)
        assert "ok" in res
        if not sandbox.is_docker_available():
            assert res["ok"] is True
            assert res["output"] == {"status": "ok"}
            assert "sandbox_warning" in res
        else:
            assert res["ok"] is True
            assert res["output"] == {"status": "ok"}

    def test_docker_unavailable_fallback_is_reported(self, monkeypatch, tmp_path):
        monkeypatch.setenv("USE_DOCKER", "true")
        monkeypatch.setattr(sandbox, "is_docker_available", lambda: False)
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        script = tmp_path / "tool.py"
        script.write_text("import json; print(json.dumps({'status': 'ok'}))")

        result = sandbox.run_tool(str(script), {}, cwd=str(workspace))

        assert result["ok"] is True
        assert result["output"] == {"status": "ok"}
        assert "best-effort subprocess sandbox" in result["sandbox_warning"]

    def test_docker_command_is_hardened_and_workspace_is_backed_up(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("USE_DOCKER", "true")
        monkeypatch.setattr(sandbox, "is_docker_available", lambda: True)
        monkeypatch.setattr(sandbox.shutil, "which", lambda _: "docker")
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "keep.txt").write_text("original", encoding="utf-8")
        script = tmp_path / "tool.py"
        script.write_text("pass", encoding="utf-8")
        captured = {}

        def fake_run(command, **kwargs):
            captured["command"] = command
            return sandbox.subprocess.CompletedProcess(
                command, 0, stdout='{"ok": true}', stderr=""
            )

        monkeypatch.setattr(sandbox.subprocess, "run", fake_run)

        result = sandbox.run_tool(str(script), {}, cwd=str(workspace))

        assert result == {"ok": True, "output": {"ok": True}}
        command = captured["command"]
        for expected in (
            "--network", "none", "--read-only", "--pids-limit", "64",
            "--user", "65534:65534", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges:true",
        ):
            assert expected in command
        assert sandbox.DOCKER_IMAGE in command
        backups = list(
            (tmp_path / ".agent_workspace_backups" / "workspace").glob("snapshot-*.zip")
        )
        assert len(backups) == 1
        with zipfile.ZipFile(backups[0]) as archive:
            assert archive.read("keep.txt") == b"original"

    @pytest.mark.skipif(not sandbox.is_docker_available(), reason="Docker daemon not reachable")
    def test_docker_network_and_filesystem_isolation(self, monkeypatch, tmp_path):
        """Verify Docker container blocks network, makes root FS read-only, and mounts workspace RW."""
        monkeypatch.setenv("USE_DOCKER", "true")
        ws = tmp_path / "ws"
        ws.mkdir()

        script = tmp_path / "probe.py"
        script.write_text("""
import json, os, pathlib, socket

net_blocked = False
try:
    socket.create_connection(("8.8.8.8", 53), timeout=1)
except OSError:
    net_blocked = True

root_ro = False
try:
    pathlib.Path("/root_test.txt").write_text("nope")
except OSError:
    root_ro = True

pathlib.Path("/workspace/hello.txt").write_text("from_docker", encoding="utf-8")
print(json.dumps({"net_blocked": net_blocked, "root_ro": root_ro, "uid": os.getuid()}))
""")
        res = sandbox.run_tool(str(script), {}, cwd=str(ws))
        assert res["ok"] is True
        assert res["output"]["net_blocked"] is True
        assert res["output"]["root_ro"] is True
        assert res["output"]["uid"] == 65534
        assert (ws / "hello.txt").read_text(encoding="utf-8") == "from_docker"
