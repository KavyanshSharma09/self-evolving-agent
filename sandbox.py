"""
Sandbox — runs tool code in a separate process or Docker container.

This provides two execution backends:
1. Subprocess backend (default):
   Runs Python in a subprocess with timeout, restricted environment, and
   workspace confinement (overrides file I/O to stay within workspace).
2. Docker backend (enabled via USE_DOCKER=true):
   OS-level container isolation with networking disabled, resource limits,
   a non-root user, dropped capabilities, and a read-only root filesystem.
   The writable workspace is snapshotted before each execution for recovery.
"""

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from urllib.parse import urlsplit

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


DOCKER_IMAGE = (
    "python:3.12-slim@sha256:"
    "5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"
)
WORKER_IMAGE = "self-evolving-agent-worker:0.1.0"
GATEWAY_IMAGE = "self-evolving-agent-gateway:0.1.0"
WORKER_MAX_TIMEOUT = 1800
WORKER_OUTPUT_LIMIT = 65536
MAX_WORKSPACE_BACKUPS = 10
MAX_WORKSPACE_SNAPSHOT_BYTES = 256 * 1024 * 1024
MAX_WORKSPACE_SNAPSHOT_FILES = 10000


# ---------------------------------------------------------------------------
# Workspace confinement wrapper for subprocess backend
# ---------------------------------------------------------------------------

_WORKSPACE_WRAPPER = '''
import builtins
import os
import pathlib
import sys

_ALLOWED_DIR = os.path.realpath(os.environ["_HARNESS_WORKSPACE"])
_ENTRY_FILE = os.path.realpath(os.environ["_HARNESS_ENTRY"])

def _is_allowed(path, write=False):
    """Allow workspace paths and read-only access to the entry script."""
    try:
        p = pathlib.Path(path).resolve()
        w = pathlib.Path(_ALLOWED_DIR).resolve()
        if p == pathlib.Path(_ENTRY_FILE).resolve():
            return not write
        return p == w or p.is_relative_to(w)
    except Exception:
        return False

def _is_write_mode(mode):
    return any(flag in mode for flag in ("w", "a", "x", "+"))

# Override builtins.open to restrict file access
_original_open = builtins.open
def _restricted_open(file, mode="r", *args, **kwargs):
    if hasattr(file, "read"):
        return _original_open(file, mode, *args, **kwargs)
    resolved = os.path.realpath(str(file))
    if not _is_allowed(resolved, write=_is_write_mode(mode)):
        raise PermissionError(
            "Access denied: path '" + resolved + "' is outside the workspace directory. "
            "Tools can only access files within the workspace."
        )
    return _original_open(file, mode, *args, **kwargs)

builtins.open = _restricted_open

# Override os.open
_original_os_open = os.open
def _restricted_os_open(file, flags, *args, **kwargs):
    resolved = os.path.realpath(str(file))
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
    if not _is_allowed(resolved, write=bool(flags & write_flags)):
        raise PermissionError(
            "Access denied: path '" + resolved + "' is outside the workspace directory."
        )
    return _original_os_open(file, flags, *args, **kwargs)

os.open = _restricted_os_open

# Override pathlib.Path.open
_original_path_open = pathlib.Path.open
def _restricted_path_open(self, mode="r", *args, **kwargs):
    resolved = os.path.realpath(str(self))
    if not _is_allowed(resolved, write=_is_write_mode(mode)):
        raise PermissionError(
            "Access denied: path '" + resolved + "' is outside the workspace directory."
        )
    return _original_path_open(self, mode, *args, **kwargs)

pathlib.Path.open = _restricted_path_open

# Override pathlib.Path.read_text / read_bytes / write_text / write_bytes
for _attr in ("read_text", "read_bytes", "write_text", "write_bytes"):
    _orig = getattr(pathlib.Path, _attr, None)
    if _orig:
        def _make_wrapper(attr, orig):
            def wrapper(self, *a, **kw):
                resolved = os.path.realpath(str(self))
                if not _is_allowed(resolved, write=attr in ("write_text", "write_bytes")):
                    raise PermissionError(
                        "Access denied: path '" + resolved + "' is outside the workspace directory."
                    )
                return orig(self, *a, **kw)
            return wrapper
        setattr(pathlib.Path, _attr, _make_wrapper(_attr, _orig))

# Now run the actual tool code
with _original_open(_ENTRY_FILE, "r", encoding="utf-8") as _f:
    _code = _f.read()
exec(_code, {"__name__": "__main__", "__file__": _ENTRY_FILE})
'''


def is_docker_enabled() -> bool:
    """Return True if USE_DOCKER environment variable is enabled."""
    return os.environ.get("USE_DOCKER", "false").lower() in ("true", "1", "yes")


def is_docker_available() -> bool:
    """Check if Docker CLI and daemon are reachable."""
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return False
    try:
        res = subprocess.run([docker_bin, "info"], capture_output=True, timeout=3.0)
        return res.returncode == 0
    except Exception:
        return False


def _backup_workspace(cwd) -> pathlib.Path:
    """Create a bounded, recoverable snapshot beside a persistent workspace."""
    if not cwd:
        return None

    workspace = pathlib.Path(cwd).resolve()
    if not workspace.is_dir():
        return None

    backup_dir = workspace.parent / ".agent_workspace_backups" / workspace.name
    backup_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup_path = backup_dir / f"snapshot-{timestamp}-{uuid.uuid4().hex[:8]}.zip"
    files = [
        path for path in workspace.rglob("*")
        if path.is_file() and not path.is_symlink()
    ]
    if len(files) > MAX_WORKSPACE_SNAPSHOT_FILES:
        raise ValueError(
            f"Workspace snapshot exceeds the {MAX_WORKSPACE_SNAPSHOT_FILES}-file limit"
        )
    total_size = sum(path.stat().st_size for path in files)
    if total_size > MAX_WORKSPACE_SNAPSHOT_BYTES:
        raise ValueError(
            f"Workspace snapshot exceeds the {MAX_WORKSPACE_SNAPSHOT_BYTES}-byte limit"
        )

    try:
        with zipfile.ZipFile(backup_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in files:
                archive.write(path, path.relative_to(workspace).as_posix())
    except Exception:
        backup_path.unlink(missing_ok=True)
        raise

    snapshots = sorted(backup_dir.glob("snapshot-*.zip"))
    for stale_snapshot in snapshots[:-MAX_WORKSPACE_BACKUPS]:
        stale_snapshot.unlink(missing_ok=True)
    return backup_path


# ---------------------------------------------------------------------------
# Subprocess execution functions
# ---------------------------------------------------------------------------

def _run_tool_subprocess(
    entry,
    payload: dict,
    timeout: float = 5.0,
    cwd: str | None = None,
    env_extra: dict | None = None,
) -> dict:
    """Run a Python file in a subprocess with workspace confinement."""
    work_dir = cwd
    cleanup = False
    if work_dir is None:
        work_dir = tempfile.mkdtemp()
        cleanup = True

    resolved_work_dir = str(pathlib.Path(work_dir).resolve())
    resolved_entry = str(pathlib.Path(entry).resolve())

    env = {
        "PYTHONIOENCODING": "utf-8",
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", "C:\\Windows"),
        "SystemDrive": os.environ.get("SystemDrive", "C:"),
        "_HARNESS_WORKSPACE": resolved_work_dir,
        "_HARNESS_ENTRY": resolved_entry,
    }
    if os.name == "nt":
        env["PYTHONPATH"] = str(pathlib.Path(__file__).parent)
    if env_extra:
        env.update(env_extra)

    tmp_dir = pathlib.Path(tempfile.mkdtemp())
    wrapper_script = tmp_dir / "wrapper.py"
    wrapper_script.write_text(_WORKSPACE_WRAPPER, encoding="utf-8")

    try:
        proc = subprocess.run(
            [sys.executable, "-I", str(wrapper_script)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            cwd=work_dir,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "timeout", "detail": f"exceeded {timeout}s"}
    finally:
        if cleanup:
            try:
                shutil.rmtree(work_dir, ignore_errors=True)
            except OSError:
                pass
        try:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        except OSError:
            pass

    if proc.returncode != 0:
        return {"ok": False, "error": "crash", "detail": proc.stderr[-500:]}
    try:
        return {"ok": True, "output": json.loads(proc.stdout)}
    except json.JSONDecodeError:
        detail = proc.stdout[:200] if proc.stdout.strip() else (
            "stdout was empty: the code must read JSON from stdin and print ONE JSON object "
            "(defining a function is not enough, it must be called)")
        return {"ok": False, "error": "invalid_output", "detail": detail}


def _run_raw_subprocess(entry, timeout: float = 10.0, cwd=None) -> dict:
    """Run a script in a subprocess with workspace confinement and return stdout/stderr as text."""
    work_dir = str(cwd) if cwd else None
    cleanup = False
    if work_dir is None:
        work_dir = tempfile.mkdtemp()
        cleanup = True

    resolved_work_dir = str(pathlib.Path(work_dir).resolve())
    resolved_entry = str(pathlib.Path(entry).resolve())

    env = {
        "PYTHONIOENCODING": "utf-8",
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", "C:\\Windows"),
        "SystemDrive": os.environ.get("SystemDrive", "C:"),
        "_HARNESS_WORKSPACE": resolved_work_dir,
        "_HARNESS_ENTRY": resolved_entry,
    }

    tmp_dir = pathlib.Path(tempfile.mkdtemp())
    wrapper_script = tmp_dir / "wrapper_raw.py"
    wrapper_script.write_text(_WORKSPACE_WRAPPER, encoding="utf-8")

    try:
        proc = subprocess.run(
            [sys.executable, "-I", str(wrapper_script)],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            cwd=work_dir,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "timeout", "detail": f"exceeded {timeout}s"}
    finally:
        if cleanup:
            try:
                shutil.rmtree(work_dir, ignore_errors=True)
            except OSError:
                pass
        try:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        except OSError:
            pass

    return {
        "ok": proc.returncode == 0,
        "stdout": proc.stdout[-8000:],
        "stderr": proc.stderr[-3000:],
        "exit_code": proc.returncode,
    }


# ---------------------------------------------------------------------------
# Docker execution functions
# ---------------------------------------------------------------------------

def _run_tool_docker(
    entry,
    payload: dict,
    timeout: float = 5.0,
    cwd: str | None = None,
    env_extra: dict | None = None,
) -> dict:
    """Run a Python file in a hardened Docker container."""
    docker_bin = shutil.which("docker")
    if not docker_bin or not is_docker_available():
        return {"ok": False, "error": "docker_unavailable", "detail": "Docker CLI or daemon is not reachable"}

    work_dir = cwd
    cleanup = False
    if work_dir is None:
        work_dir = tempfile.mkdtemp()
        cleanup = True

    work_dir_abs = str(pathlib.Path(work_dir).resolve())
    entry_abs = str(pathlib.Path(entry).resolve())

    cmd = [
        docker_bin, "run", "--rm", "-i",
        "--network", "none",
        "--memory", "256m",
        "--cpus", "0.5",
        "--pids-limit", "64",
        "--user", "65534:65534",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true",
        "--read-only",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m",
        "-v", f"{work_dir_abs}:/workspace:rw",
        "-v", f"{entry_abs}:/tool/main.py:ro",
        "-w", "/workspace",
    ]

    container_env = {
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", "C:\\Windows"),
        "SystemDrive": os.environ.get("SystemDrive", "C:"),
    }
    if env_extra:
        container_env.update(env_extra)
    for k, v in container_env.items():
        cmd.extend(["-e", f"{k}={v}"])

    cmd.extend([DOCKER_IMAGE, "python", "-I", "/tool/main.py"])

    try:
        proc = subprocess.run(
            cmd,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=timeout + 5.0,  # Startup allowance for container engine
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "timeout", "detail": f"exceeded {timeout}s"}
    except Exception as e:
        return {"ok": False, "error": "docker_error", "detail": str(e)}
    finally:
        if cleanup:
            try:
                shutil.rmtree(work_dir, ignore_errors=True)
            except OSError:
                pass

    if proc.returncode != 0:
        return {"ok": False, "error": "crash", "detail": proc.stderr[-500:]}
    try:
        return {"ok": True, "output": json.loads(proc.stdout)}
    except json.JSONDecodeError:
        detail = proc.stdout[:200] if proc.stdout.strip() else (
            "stdout was empty: the code must read JSON from stdin and print ONE JSON object "
            "(defining a function is not enough, it must be called)")
        return {"ok": False, "error": "invalid_output", "detail": detail}


def _run_raw_docker(entry, timeout: float = 10.0, cwd=None) -> dict:
    """Run a script in a hardened Docker container and return text."""
    docker_bin = shutil.which("docker")
    if not docker_bin or not is_docker_available():
        return {"ok": False, "error": "docker_unavailable", "detail": "Docker CLI or daemon is not reachable", "exit_code": 1}

    work_dir = str(cwd) if cwd else None
    cleanup = False
    if work_dir is None:
        work_dir = tempfile.mkdtemp()
        cleanup = True

    work_dir_abs = str(pathlib.Path(work_dir).resolve())
    entry_abs = str(pathlib.Path(entry).resolve())

    cmd = [
        docker_bin, "run", "--rm", "-i",
        "--network", "none",
        "--memory", "256m",
        "--cpus", "0.5",
        "--pids-limit", "64",
        "--user", "65534:65534",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true",
        "--read-only",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m",
        "-v", f"{work_dir_abs}:/workspace:rw",
        "-v", f"{entry_abs}:/tool/snippet.py:ro",
        "-w", "/workspace",
    ]
    container_env = {
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", "C:\\Windows"),
        "SystemDrive": os.environ.get("SystemDrive", "C:"),
    }
    for k, v in container_env.items():
        cmd.extend(["-e", f"{k}={v}"])
    cmd.extend([DOCKER_IMAGE, "python", "-I", "/tool/snippet.py"])

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout + 5.0,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "timeout", "detail": f"exceeded {timeout}s"}
    except Exception as e:
        return {"ok": False, "error": "docker_error", "detail": str(e), "exit_code": 1}
    finally:
        if cleanup:
            try:
                shutil.rmtree(work_dir, ignore_errors=True)
            except OSError:
                pass

    return {
        "ok": proc.returncode == 0,
        "stdout": proc.stdout[-8000:],
        "stderr": proc.stderr[-3000:],
        "exit_code": proc.returncode,
    }


# ---------------------------------------------------------------------------
# Full-agent worker container
# ---------------------------------------------------------------------------

def _worker_network_name(run_id: str) -> str:
    if not isinstance(run_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", run_id):
        raise ValueError("Invalid worker run ID")
    return f"agent-worker-{run_id}"


def _gateway_target(gateway_url: str):
    try:
        parsed = urlsplit(gateway_url)
        port = parsed.port
    except (TypeError, ValueError):
        return None
    if (
        parsed.scheme != "http"
        or parsed.hostname != "worker-gateway"
        or port is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        return None
    return parsed.hostname, port


def _capture_process(command, timeout: float, output_limit: int = WORKER_OUTPUT_LIMIT):
    """Run Docker while draining output into bounded in-memory tail buffers."""
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        return {"ok": False, "error": "docker_error", "detail": str(exc), "exit_code": 1}

    buffers = {"stdout": bytearray(), "stderr": bytearray()}

    def drain(name, stream):
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            buffer = buffers[name]
            buffer.extend(chunk)
            if len(buffer) > output_limit:
                del buffer[:-output_limit]

    readers = [
        threading.Thread(target=drain, args=(name, stream), daemon=True)
        for name, stream in (("stdout", process.stdout), ("stderr", process.stderr))
    ]
    for reader in readers:
        reader.start()
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        for reader in readers:
            reader.join(timeout=2)
        return {
            "ok": False,
            "error": "timeout",
            "detail": f"worker exceeded {timeout} seconds",
            "exit_code": process.returncode,
            "stdout": buffers["stdout"].decode("utf-8", errors="replace"),
            "stderr": buffers["stderr"].decode("utf-8", errors="replace"),
        }
    for reader in readers:
        reader.join(timeout=2)

    stdout = buffers["stdout"].decode("utf-8", errors="replace")
    stderr = buffers["stderr"].decode("utf-8", errors="replace")
    return {
        "ok": process.returncode == 0,
        "error": None if process.returncode == 0 else "worker_failed",
        "detail": stderr[-3000:] if process.returncode else "",
        "exit_code": process.returncode,
        "stdout": stdout,
        "stderr": stderr,
    }


def _inspect_worker_network(docker_bin: str, network_name: str) -> bool:
    try:
        inspected = subprocess.run(
            [docker_bin, "network", "inspect", network_name],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        data = json.loads(inspected.stdout) if inspected.returncode == 0 else None
        network = data[0] if isinstance(data, list) and data else None
        labels = network.get("Labels", {}) if isinstance(network, dict) else {}
        return bool(
            isinstance(network, dict)
            and network.get("Internal") is True
            and network.get("Driver") == "bridge"
            and isinstance(labels, dict)
            and labels.get("com.self-evolving-agent.worker") == "true"
        )
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return False


def create_worker_network(run_id: str) -> dict:
    """Create and verify a run-specific internal bridge for worker/relay traffic."""
    try:
        network_name = _worker_network_name(run_id)
    except ValueError as exc:
        return {"ok": False, "error": "invalid_run_id", "detail": str(exc)}
    docker_bin = shutil.which("docker")
    if not docker_bin or not is_docker_available():
        return {"ok": False, "error": "docker_unavailable", "detail": "Docker CLI or daemon is not reachable"}
    try:
        created = subprocess.run(
            [
                docker_bin, "network", "create", "--driver", "bridge", "--internal",
                "--label", "com.self-evolving-agent.worker=true", network_name,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": "worker_network_unavailable", "detail": str(exc)}
    if created.returncode != 0:
        return {"ok": False, "error": "worker_network_unavailable", "detail": "Could not create a unique internal Docker network"}
    if not _inspect_worker_network(docker_bin, network_name):
        try:
            subprocess.run(
                [docker_bin, "network", "rm", network_name],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        return {"ok": False, "error": "worker_network_unverified", "detail": "Docker did not confirm an internal bridge network"}
    return {"ok": True, "network_name": network_name}


def remove_worker_network(run_id: str) -> bool:
    """Remove a run-specific network; never remove a caller-selected network."""
    try:
        network_name = _worker_network_name(run_id)
    except ValueError:
        return False
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return False
    try:
        result = subprocess.run(
            [docker_bin, "network", "rm", network_name],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def start_worker_gateway(run_id: str, network_name: str, exchange_dir: str, run_token: str) -> dict:
    """Start the trusted, credential-free relay on a per-run internal network."""
    try:
        expected_network = _worker_network_name(run_id)
    except ValueError as exc:
        return {"ok": False, "error": "invalid_run_id", "detail": str(exc)}
    docker_bin = shutil.which("docker")
    if not docker_bin or not is_docker_available():
        return {"ok": False, "error": "docker_unavailable", "detail": "Docker CLI or daemon is not reachable"}
    if network_name != expected_network or not _inspect_worker_network(docker_bin, network_name):
        return {"ok": False, "error": "worker_network_unverified", "detail": "Relay requires this run's verified internal network"}
    if not isinstance(run_token, str) or not 32 <= len(run_token) <= 256:
        return {"ok": False, "error": "gateway_auth_invalid", "detail": "Invalid scoped relay token"}
    exchange_path = pathlib.Path(exchange_dir)
    if exchange_path.is_symlink():
        return {"ok": False, "error": "gateway_exchange_invalid", "detail": "Run exchange directory is unavailable"}
    exchange = exchange_path.resolve()
    if not exchange.is_dir():
        return {"ok": False, "error": "gateway_exchange_invalid", "detail": "Run exchange directory is unavailable"}
    container_name = f"agent-gateway-{run_id}"
    command = [
        docker_bin, "run", "--detach", "--rm", "--init",
        "--name", container_name,
        "--label", "com.self-evolving-agent.worker-gateway=true",
        "--label", f"com.self-evolving-agent.run-id={run_id}",
        "--network", network_name, "--network-alias", "worker-gateway",
        "--memory", "128m", "--cpus", "0.25", "--pids-limit", "32",
        "--user", "65534:65534", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true", "--read-only",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=16m",
        "-v", f"{exchange}:/exchange:rw",
        "-e", f"WORKER_RUN_ID={run_id}",
        "-e", f"WORKER_RUN_TOKEN={run_token}",
        "-e", "WORKER_EXCHANGE_DIR=/exchange",
        "-e", "WORKER_GATEWAY_PORT=8765",
        GATEWAY_IMAGE,
    ]
    try:
        launched = subprocess.run(
            command, capture_output=True, text=True, timeout=20, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": "gateway_unavailable", "detail": str(exc)}
    if launched.returncode != 0:
        return {"ok": False, "error": "gateway_unavailable", "detail": "Could not start the private relay container"}

    probe = [
        docker_bin, "run", "--rm", "--network", network_name,
        "--memory", "128m", "--cpus", "0.25", "--pids-limit", "32",
        "--user", "65534:65534", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true", "--read-only",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=16m",
        WORKER_IMAGE, "-c",
        "import socket; socket.create_connection(('worker-gateway', 8765), timeout=1).close()",
    ]
    for _ in range(30):
        result = _capture_process(probe, timeout=5, output_limit=4096)
        if result.get("ok"):
            return {"ok": True, "container_name": container_name}
        time.sleep(0.2)
    stop_worker_gateway(run_id)
    return {"ok": False, "error": "gateway_unavailable", "detail": "Private relay did not become reachable"}


def stop_worker_gateway(run_id: str) -> bool:
    """Stop only the trusted relay named for this validated run ID."""
    try:
        _worker_network_name(run_id)
    except ValueError:
        return False
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return False
    try:
        result = subprocess.run(
            [docker_bin, "rm", "--force", f"agent-gateway-{run_id}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _worker_network_preflight(docker_bin: str, network_name: str, gateway):
    """Prove this network blocks public egress while the private relay is reachable."""
    host, port = gateway
    probe = (
        "import socket, sys\n"
        "blocked = True\n"
        "try:\n"
        "    socket.create_connection(('1.1.1.1', 443), timeout=2).close()\n"
        "    blocked = False\n"
        "except OSError:\n"
        "    pass\n"
        "if not blocked:\n"
        "    sys.exit(41)\n"
        f"socket.create_connection(({host!r}, {port}), timeout=3).close()\n"
    )
    command = [
        docker_bin, "run", "--rm", "--network", network_name,
        "--memory", "128m", "--cpus", "0.25", "--pids-limit", "32",
        "--user", "65534:65534", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true", "--read-only",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=16m",
        WORKER_IMAGE, "-c", probe,
    ]
    return _capture_process(command, timeout=15, output_limit=4096)


def _worker_container_command(
    docker_bin: str,
    network_name: str,
    work_dir: str,
    run_id: str,
    task: str,
    gateway_url: str,
    run_token: str,
):
    return [
        docker_bin, "run", "--rm", "--init",
        "--network", network_name,
        "--memory", "1024m", "--cpus", "1.0", "--pids-limit", "128",
        "--user", "65534:65534", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true", "--read-only",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=128m",
        "-v", f"{work_dir}:/workspace/project:rw", "-w", "/workspace/project",
        "-e", f"WORKER_RUN_ID={run_id}",
        "-e", f"WORKER_GATEWAY_URL={gateway_url}",
        "-e", f"WORKER_RUN_TOKEN={run_token}",
        "-e", "WORKER_PROJECT_DIR=/workspace/project",
        WORKER_IMAGE, "/workspace/project/isolated_worker/runtime.py", task,
    ]


def run_worker_container(
    work_dir: str,
    task: str,
    run_id: str,
    gateway_url: str,
    run_token: str,
    timeout: float = 1800,
    network_name: str | None = None,
) -> dict:
    """Run the staged minimal harness; never use the subprocess fallback."""
    try:
        expected_network = _worker_network_name(run_id)
    except ValueError as exc:
        return {"ok": False, "error": "invalid_run_id", "detail": str(exc)}
    gateway = _gateway_target(gateway_url)
    if gateway is None or not isinstance(run_token, str) or not run_token or len(run_token) > 256:
        return {
            "ok": False,
            "error": "gateway_unavailable",
            "detail": "A valid private gateway URL and scoped run token are required",
        }
    if not isinstance(task, str) or not task.strip() or len(task) > 20000 or "\0" in task:
        return {"ok": False, "error": "invalid_task", "detail": "Task must be non-empty and at most 20000 characters"}
    if not isinstance(timeout, (int, float)) or timeout <= 0 or timeout > WORKER_MAX_TIMEOUT:
        return {"ok": False, "error": "invalid_timeout", "detail": "Worker timeout is outside the allowed limit"}
    worker_dir = pathlib.Path(work_dir).resolve()
    if not worker_dir.is_dir() or worker_dir.is_symlink():
        return {"ok": False, "error": "invalid_worker_copy", "detail": "Worker copy directory is unavailable"}

    docker_bin = shutil.which("docker")
    if not docker_bin or not is_docker_available():
        return {"ok": False, "error": "docker_unavailable", "detail": "Docker CLI or daemon is not reachable"}

    owns_network = network_name is None
    if network_name is not None and network_name != expected_network:
        return {"ok": False, "error": "invalid_worker_network", "detail": "Network must be scoped to this run"}
    try:
        if owns_network:
            created = create_worker_network(run_id)
            if not created.get("ok"):
                return created
            network_name = created["network_name"]
        else:
            network_name = expected_network
            if not _inspect_worker_network(docker_bin, network_name):
                return {"ok": False, "error": "worker_network_unverified", "detail": "Docker did not confirm this run's internal bridge network"}
        preflight = _worker_network_preflight(docker_bin, network_name, gateway)
        if not preflight.get("ok"):
            probe_detail = preflight.get("stderr", "").strip()
            return {
                "ok": False,
                "error": "worker_network_unverified",
                "detail": (
                    "Gateway reachability or blocked public egress could not be verified"
                    + (f": {probe_detail[-1000:]}" if probe_detail else "")
                ),
            }
        command = _worker_container_command(
            docker_bin,
            network_name,
            str(worker_dir),
            run_id,
            task,
            gateway_url,
            run_token,
        )
        return _capture_process(command, timeout=float(timeout) + 10)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": "docker_error", "detail": str(exc)}
    finally:
        if owns_network and network_name:
            remove_worker_network(run_id)


def run_worker_tests(
    work_dir: str,
    test_paths: list[str],
    timeout: float = 120,
) -> dict:
    """Replay selected worker tests in a separate networkless, read-only container."""
    if (
        not isinstance(test_paths, list)
        or not 1 <= len(test_paths) <= 8
        or any(
            not isinstance(path, str)
            or not path.startswith("tests/")
            or "\0" in path
            or pathlib.PurePosixPath(path).is_absolute()
            or ".." in pathlib.PurePosixPath(path).parts
            for path in test_paths
        )
    ):
        return {"ok": False, "error": "invalid_test_paths", "detail": "Tests must be selected under tests/"}
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not 1 <= timeout <= 180
    ):
        return {"ok": False, "error": "invalid_timeout", "detail": "Test timeout is outside the allowed limit"}
    root = pathlib.Path(work_dir)
    if root.is_symlink() or not root.is_dir():
        return {"ok": False, "error": "invalid_worker_copy", "detail": "Worker copy directory is unavailable"}
    root = root.resolve(strict=True)
    for path in test_paths:
        candidate = root.joinpath(*path.split("/"))
        try:
            if candidate.is_symlink() or not candidate.is_file():
                return {"ok": False, "error": "invalid_test_paths", "detail": "A selected test file is unavailable"}
            candidate.resolve(strict=True).relative_to(root)
        except (OSError, ValueError):
            return {"ok": False, "error": "invalid_test_paths", "detail": "A selected test file is unsafe"}
    docker_bin = shutil.which("docker")
    if not docker_bin or not is_docker_available():
        return {"ok": False, "error": "docker_unavailable", "detail": "Docker CLI or daemon is not reachable"}
    command = [
        docker_bin, "run", "--rm", "--init",
        "--network", "none",
        "--memory", "256m", "--cpus", "0.5", "--pids-limit", "64",
        "--user", "65534:65534", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true", "--read-only",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m",
        "-v", f"{root}:/workspace/project:ro",
        "-w", "/workspace/project",
        "-e", "PYTHONDONTWRITEBYTECODE=1",
        "-e", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
        WORKER_IMAGE, "python", "-I", "-m", "pytest", "-q",
        "-p", "no:cacheprovider", "--", *test_paths,
    ]
    result = _capture_process(command, timeout=float(timeout) + 10)
    return {
        "ok": result.get("ok") is True,
        "error": result.get("error"),
        "detail": result.get("detail", "")[-1000:],
        "exit_code": result.get("exit_code"),
        "output": result.get("stdout", "")[-4000:],
    }


# ---------------------------------------------------------------------------
# Public Entrypoints (router)
# ---------------------------------------------------------------------------

def run_tool(
    entry,
    payload: dict,
    timeout: float = 5.0,
    cwd: str | None = None,
    env_extra: dict | None = None,
    *,
    require_docker: bool = False,
) -> dict:
    """Run a Python file with workspace confinement.

    Routes to Docker when enabled, or when require_docker is true. The subprocess
    backend is best-effort only and must not run untrusted code.

    Args:
        entry: Path to the Python file to run.
        payload: Dict sent as JSON on stdin.
        timeout: Max seconds before killing the process.
        cwd: Working directory (workspace).
        env_extra: Additional environment variables to merge.

    Returns:
        {"ok": True, "output": ...} on success.
        {"ok": False, "error": "timeout"|"crash"|"invalid_output", "detail": ...} on failure.
    """
    if require_docker:
        if not is_docker_available():
            return {
                "ok": False,
                "error": "docker_unavailable",
                "detail": "Docker isolation is required for this code",
            }
        try:
            _backup_workspace(cwd)
        except Exception as exc:
            return {"ok": False, "error": "workspace_backup_failed", "detail": str(exc)}
        return _run_tool_docker(entry, payload, timeout=timeout, cwd=cwd, env_extra=env_extra)

    if is_docker_enabled():
        if not is_docker_available():
            result = _run_tool_subprocess(
                entry, payload, timeout=timeout, cwd=cwd, env_extra=env_extra
            )
            result["sandbox_warning"] = (
                "Docker is unavailable; this tool ran in the best-effort subprocess sandbox."
            )
            return result
        try:
            _backup_workspace(cwd)
        except Exception as exc:
            return {"ok": False, "error": "workspace_backup_failed", "detail": str(exc)}
        return _run_tool_docker(entry, payload, timeout=timeout, cwd=cwd, env_extra=env_extra)
    return _run_tool_subprocess(entry, payload, timeout=timeout, cwd=cwd, env_extra=env_extra)


def run_raw(
    entry,
    timeout: float = 10.0,
    cwd=None,
    *,
    require_docker: bool = False,
) -> dict:
    """Run a script with workspace confinement and return stdout/stderr as text.

    Routes to Docker when enabled, or when require_docker is true. The subprocess
    backend is best-effort only and must not run untrusted code.
    """
    if require_docker:
        if not is_docker_available():
            return {
                "ok": False,
                "error": "docker_unavailable",
                "detail": "Docker isolation is required for this code",
                "exit_code": 1,
            }
        try:
            _backup_workspace(cwd)
        except Exception as exc:
            return {
                "ok": False,
                "error": "workspace_backup_failed",
                "detail": str(exc),
                "exit_code": 1,
            }
        return _run_raw_docker(entry, timeout=timeout, cwd=cwd)

    if is_docker_enabled():
        if not is_docker_available():
            result = _run_raw_subprocess(entry, timeout=timeout, cwd=cwd)
            result["sandbox_warning"] = (
                "Docker is unavailable; this code ran in the best-effort subprocess sandbox."
            )
            return result
        try:
            _backup_workspace(cwd)
        except Exception as exc:
            return {
                "ok": False,
                "error": "workspace_backup_failed",
                "detail": str(exc),
                "exit_code": 1,
            }
        return _run_raw_docker(entry, timeout=timeout, cwd=cwd)
    return _run_raw_subprocess(entry, timeout=timeout, cwd=cwd)
