"""Trusted host launcher and bounded worker broker for the app container."""

import argparse
import hmac
import http.server
import json
import os
import pathlib
import secrets
import shutil
import subprocess
import sys
import threading

from dotenv import load_dotenv


PROJECT_ROOT = pathlib.Path(__file__).resolve().parent
APP_IMAGE = "self-evolving-agent-app:0.1.0"
WORKER_IMAGE = "self-evolving-agent-worker:0.1.0"
GATEWAY_IMAGE = "self-evolving-agent-gateway:0.1.0"
SUPERVISOR_PORT = 8767
MAX_BROKER_REQUEST_BYTES = 64 * 1024
MAX_BROKER_RESPONSE_BYTES = 256 * 1024
APP_MEMORY_LIMIT = "1g"
APP_CPU_LIMIT = "2.0"
APP_PIDS_LIMIT = "256"
APP_DATA_MOUNTS = (
    ("workspace", "/app/workspace"),
    ("tools", "/app/tools"),
    ("logs", "/app/logs"),
    (".agent_worker_runs", "/app/.agent_worker_runs"),
)
MODEL_ENVIRONMENT = (
    "API_KEY", "BASE_URL", "MODEL", "GEMINI_API_KEY", "GEMINI_BASE_URL",
    "GOOGLE_API_KEY",
)


class SupervisorError(RuntimeError):
    """Raised when the trusted launch or broker boundary cannot be verified."""


def _runtime_mounts(project_root: pathlib.Path = PROJECT_ROOT) -> list[tuple[pathlib.Path, str]]:
    """Create and return only the explicit writable runtime directories."""
    root = pathlib.Path(project_root).resolve()
    mounts = []
    for relative, target in APP_DATA_MOUNTS:
        path = root / relative
        if path.is_symlink():
            raise SupervisorError(f"Runtime data path cannot be a symbolic link: {relative}")
        path.mkdir(parents=True, exist_ok=True)
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root) or not resolved.is_dir():
            raise SupervisorError(f"Runtime data path is outside the project: {relative}")
        if "," in str(resolved):
            raise SupervisorError("Runtime mount paths cannot contain commas")
        mounts.append((resolved, target))
    return mounts


def _app_user() -> str:
    """Use the invoking POSIX user's identity for writable bind mounts."""
    if os.name == "posix" and hasattr(os, "getuid") and hasattr(os, "getgid"):
        uid, gid = os.getuid(), os.getgid()
        if uid > 0 and gid > 0:
            return f"{uid}:{gid}"
    return "10001:10001"


def build_app_command(
    *,
    project_root: pathlib.Path = PROJECT_ROOT,
    token: str,
    container_name: str,
    app_args: list[str] | None = None,
    environment: dict[str, str] | None = None,
    supervisor_port: int = SUPERVISOR_PORT,
) -> list[str]:
    """Build a constrained Docker command for the full, read-only app image."""
    if not isinstance(token, str) or len(token) < 32:
        raise SupervisorError("A supervisor token with at least 32 characters is required")
    if not isinstance(container_name, str) or not container_name.startswith("self-evolving-agent-app-"):
        raise SupervisorError("Invalid managed app container name")
    if not isinstance(supervisor_port, int) or isinstance(supervisor_port, bool) or not 1 <= supervisor_port <= 65535:
        raise SupervisorError("Invalid supervisor port")

    env = os.environ if environment is None else environment
    command = [
        "docker", "run", "--rm", "--init", "-i", "--name", container_name,
        "--read-only", "--user", _app_user(), "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true", "--pids-limit", APP_PIDS_LIMIT,
        "--memory", APP_MEMORY_LIMIT, "--cpus", APP_CPU_LIMIT,
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m",
        "--add-host", "host.docker.internal:host-gateway",
        "-p", "127.0.0.1:8766:8766",
    ]
    for source, target in _runtime_mounts(project_root):
        command.extend(("--mount", f"type=bind,source={source},target={target}"))
    app_environment = {
        "USE_DOCKER": "true",
        "OBSERVER_HOST": "0.0.0.0",
        "SUPERVISOR_URL": f"http://host.docker.internal:{supervisor_port}",
        "SUPERVISOR_TOKEN": token,
    }
    app_environment.update({name: env[name] for name in MODEL_ENVIRONMENT if env.get(name)})
    for name, value in app_environment.items():
        if not isinstance(value, str) or "\0" in value:
            raise SupervisorError("Invalid app environment value")
        command.extend(("-e", f"{name}={value}"))
    command.extend((APP_IMAGE, *(app_args or [])))
    verify_app_command(command, project_root=project_root)
    return command


def verify_app_command(command: list[str], *, project_root: pathlib.Path = PROJECT_ROOT) -> None:
    """Fail closed unless every app-container security control is explicit."""
    if not isinstance(command, list) or not command or "--read-only" not in command:
        raise SupervisorError("App container must have a read-only root filesystem")
    if command.count("--read-only") != 1 or "--read-only=false" in command:
        raise SupervisorError("App container must have exactly one read-only root setting")
    try:
        image_index = command.index(APP_IMAGE)
    except ValueError as exc:
        raise SupervisorError("App image is missing from the launch command") from exc
    docker_options = command[:image_index]
    if any(option in docker_options for option in ("--privileged", "-v", "--volume")):
        raise SupervisorError("App container contains a forbidden privilege or mount option")
    if "--network" in docker_options:
        network_index = docker_options.index("--network")
        if network_index + 1 >= len(docker_options) or docker_options[network_index + 1] == "host":
            raise SupervisorError("App container must not use the host network")
    if "--network=host" in docker_options:
        raise SupervisorError("App container must not use the host network")
    required_pairs = {
        "--user": _app_user(),
        "--cap-drop": "ALL",
        "--security-opt": "no-new-privileges:true",
        "--pids-limit": APP_PIDS_LIMIT,
        "--memory": APP_MEMORY_LIMIT,
        "--cpus": APP_CPU_LIMIT,
    }
    for option, value in required_pairs.items():
        try:
            index = command.index(option)
        except ValueError as exc:
            raise SupervisorError(f"App container is missing {option}") from exc
        if index + 1 >= len(command) or command[index + 1] != value:
            raise SupervisorError(f"App container has an unsafe {option} setting")
    if any("docker.sock" in value.casefold() for value in command):
        raise SupervisorError("The Docker socket must not be exposed to the app")

    expected_mounts = {
        target: str(source)
        for source, target in _runtime_mounts(project_root)
    }
    allowed_targets = set(expected_mounts)
    actual_targets = set()
    index = 0
    while index < len(command):
        if command[index] == "--mount":
            if index + 1 >= len(command):
                raise SupervisorError("Invalid app mount declaration")
            fields = dict(
                field.split("=", 1)
                for field in command[index + 1].split(",")
                if "=" in field
            )
            target = fields.get("target")
            if (
                set(fields) != {"type", "source", "target"}
                or fields.get("type") != "bind"
                or not fields.get("source")
                or target not in allowed_targets
                or str(pathlib.Path(fields["source"]).resolve()) != expected_mounts[target]
            ):
                raise SupervisorError("App container mount is outside the writable-path allowlist")
            if target in actual_targets:
                raise SupervisorError("App container mount targets must be unique")
            actual_targets.add(target)
            index += 2
            continue
        index += 1
    if actual_targets != allowed_targets:
        raise SupervisorError("App container writable mounts do not match the allowlist")


def _worker_handler(token: str, project_root: pathlib.Path, runner=None):
    if not isinstance(token, str) or len(token) < 32:
        raise SupervisorError("A supervisor token with at least 32 characters is required")
    if runner is None:
        import worker_runner
        runner = worker_runner

    class BrokerHandler(http.server.BaseHTTPRequestHandler):
        server_version = "AgentSupervisor/1"
        sys_version = ""

        def log_message(self, _format, *_args):
            return

        def setup(self):
            self.request.settimeout(10)
            super().setup()

        def _respond(self, status: int, payload: dict) -> None:
            encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            if len(encoded) > MAX_BROKER_RESPONSE_BYTES:
                status = 502
                encoded = b'{"error":"worker_response_too_large"}'
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(encoded)

        def do_POST(self):
            if self.path != "/v1/worker":
                self._respond(404, {"error": "not_found"})
                return
            authorization = self.headers.get("Authorization", "")
            expected = f"Bearer {token}"
            if not hmac.compare_digest(authorization, expected):
                self._respond(401, {"error": "unauthorized"})
                return
            try:
                length = int(self.headers.get("Content-Length", "-1"))
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BROKER_REQUEST_BYTES:
                self._respond(413, {"error": "request_too_large"})
                return
            raw = self.rfile.read(length)
            if len(raw) != length:
                self._respond(400, {"error": "invalid_request"})
                return
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._respond(400, {"error": "invalid_request"})
                return
            if not isinstance(payload, dict) or set(payload) != {"task", "source_paths", "timeout"}:
                self._respond(400, {"error": "invalid_request"})
                return
            task = payload.get("task")
            source_paths = payload.get("source_paths")
            timeout = payload.get("timeout")
            if (
                not isinstance(task, str) or not task.strip()
                or len(task) > runner.MAX_TASK_CHARACTERS or "\0" in task
                or not isinstance(source_paths, list) or len(source_paths) > runner.MAX_COPY_FILES
                or any(
                    not isinstance(path, str) or not path or len(path) > 4096 or "\0" in path
                    for path in source_paths
                )
                or not isinstance(timeout, (int, float)) or isinstance(timeout, bool)
                or not 1 <= timeout <= 1800
            ):
                self._respond(400, {"error": "invalid_request"})
                return
            try:
                for source_path in source_paths:
                    runner._validate_source_file(project_root, source_path)
            except (OSError, ValueError):
                self._respond(400, {"error": "invalid_source_path"})
                return
            if not self.server._worker_slot.acquire(blocking=False):
                self._respond(429, {"error": "worker_busy"})
                return
            try:
                result = runner.run_worker_task(
                    task,
                    source_root=project_root,
                    source_paths=source_paths,
                    timeout=timeout,
                )
            except (OSError, ValueError, runner.WorkerRunError):
                self._respond(500, {"error": "worker_request_failed"})
                return
            finally:
                self.server._worker_slot.release()
            if not isinstance(result, dict):
                self._respond(502, {"error": "invalid_worker_result"})
                return
            run_id = result.get("run_id")
            if isinstance(run_id, str) and runner._RUN_ID_RE.fullmatch(run_id):
                result["run_dir"] = f"/app/.agent_worker_runs/{run_id}"
                result["patch_path"] = f"/app/.agent_worker_runs/{run_id}/changes.patch"
            self._respond(200, result)

    return BrokerHandler


class _SupervisorHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 8

    def __init__(self, address, handler):
        self._connection_slots = threading.BoundedSemaphore(16)
        self._worker_slot = threading.BoundedSemaphore(1)
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        if not self._connection_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._connection_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connection_slots.release()


def _docker_binary() -> str:
    binary = shutil.which("docker")
    if not binary:
        raise SupervisorError("Docker CLI is required by the trusted host supervisor")
    return binary


def build_images(project_root: pathlib.Path = PROJECT_ROOT) -> None:
    docker = _docker_binary()
    builds = (
        (APP_IMAGE, "Dockerfile"),
        (WORKER_IMAGE, "isolated_worker/Dockerfile"),
        (GATEWAY_IMAGE, "Dockerfile.gateway"),
    )
    for image, dockerfile in builds:
        result = subprocess.run(
            [docker, "build", "--tag", image, "--file", str(project_root / dockerfile), str(project_root)],
            check=False,
        )
        if result.returncode:
            raise SupervisorError(f"Docker image build failed for {image}")


def run_app(app_args: list[str], project_root: pathlib.Path = PROJECT_ROOT) -> int:
    """Build managed images, serve worker requests, and run the app container."""
    load_dotenv(pathlib.Path(project_root) / ".env")
    docker = _docker_binary()
    info = subprocess.run([docker, "info"], capture_output=True, check=False, timeout=20)
    if info.returncode:
        raise SupervisorError("Docker daemon is unavailable")
    build_images(project_root)
    token = secrets.token_urlsafe(32)
    container_name = f"self-evolving-agent-app-{secrets.token_hex(4)}"
    command = build_app_command(
        project_root=project_root,
        token=token,
        container_name=container_name,
        app_args=app_args,
    )
    handler = _worker_handler(token, pathlib.Path(project_root).resolve())
    server = _SupervisorHTTPServer(("0.0.0.0", SUPERVISOR_PORT), handler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    process = None
    try:
        command[0] = docker
        process = subprocess.Popen(command)
        return process.wait()
    except KeyboardInterrupt:
        return 130
    finally:
        if process is not None and process.poll() is None:
            subprocess.run([docker, "stop", "--time", "10", container_name], check=False, timeout=20)
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("run",))
    parser.add_argument("app_args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    try:
        return run_app(args.app_args)
    except (OSError, subprocess.SubprocessError, SupervisorError) as exc:
        print(f"Supervisor refused to start: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())