"""Stage and supervise minimal disposable inputs for isolated worker runs."""

import difflib
import json
import os
import pathlib
import re
import shutil
import secrets
import uuid
from datetime import datetime, timezone

from sandbox import (
    create_worker_network,
    remove_worker_network,
    run_worker_container,
    start_worker_gateway,
    stop_worker_gateway,
)
from worker_gateway import HostBroker, RELAY_PORT


PROJECT_ROOT = pathlib.Path(__file__).resolve().parent
RUNS_DIR = PROJECT_ROOT / ".agent_worker_runs"
WORKER_RUNTIME_PATH = "isolated_worker/runtime.py"
MAX_COPY_FILES = 10000
MAX_COPY_BYTES = 256 * 1024 * 1024
MAX_PATCH_BYTES = 20 * 1024 * 1024
MAX_RETAINED_RUNS = 10
MAX_RUN_STORAGE_BYTES = 2 * 1024 * 1024 * 1024
MAX_TASK_CHARACTERS = 20000
_RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_EXCLUDED_DIRS = {
    ".agent_worker_runs", ".agent_workspace_backups", ".git", ".idea", ".junie",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".venv",
    "__pycache__", "build", "dist", "env", "logs", "node_modules", "venv",
}
_EXCLUDED_SUFFIXES = {".jks", ".key", ".pem", ".p12", ".pfx", ".ppk"}
_EXCLUDED_NAMES = {
    "credentials", "credentials.json", "id_ed25519", "id_rsa",
    "secrets.json", "secrets.yaml", "secrets.yml", "service-account.json",
}


class WorkerRunError(RuntimeError):
    """Raised when a run copy or its output cannot be handled safely."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
        raise ValueError("Run ID must contain 1-32 lowercase letters, digits, underscores, or hyphens")
    return run_id


def _excluded_file(path: pathlib.Path) -> bool:
    name = path.name.casefold()
    if name.startswith(".env") or name in _EXCLUDED_NAMES:
        return True
    return path.suffix.casefold() in _EXCLUDED_SUFFIXES


def _validate_source_file(source: pathlib.Path, relative_path: str) -> tuple[pathlib.Path, str]:
    if not isinstance(relative_path, str) or not relative_path or len(relative_path) > 4096 or "\0" in relative_path:
        raise ValueError("Invalid selected source path")
    normalized = relative_path.replace("\\", "/")
    pure_path = pathlib.PurePosixPath(normalized)
    windows_path = pathlib.PureWindowsPath(relative_path)
    parts = [part for part in pure_path.parts if part not in ("", ".")]
    if pure_path.is_absolute() or windows_path.is_absolute() or windows_path.drive or not parts or ".." in parts:
        raise ValueError("Selected source path must stay inside the project")
    if any(part.casefold() in _EXCLUDED_DIRS for part in parts) or any(
        _excluded_file(pathlib.Path(part)) for part in parts
    ):
        raise ValueError("Selected source path is excluded")
    if pathlib.PurePosixPath(*parts).as_posix().casefold() == "tools/registry.json":
        raise ValueError("The live capability registry cannot be staged")

    candidate = source.joinpath(*parts)
    current = source
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("Selected source path cannot contain a symbolic link")
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise ValueError("Selected source file is unavailable") from exc
    if not resolved.is_relative_to(source) or not resolved.is_file():
        raise ValueError("Selected source path must name a project file")
    return resolved, pathlib.PurePosixPath(*parts).as_posix()


def _copy_input_file(source_file: pathlib.Path, destination: pathlib.Path, totals: dict) -> None:
    try:
        size = source_file.stat().st_size
    except OSError as exc:
        raise WorkerRunError("Unable to inspect a worker input file") from exc
    totals["files"] += 1
    totals["bytes"] += size
    if totals["files"] > MAX_COPY_FILES or totals["bytes"] > MAX_COPY_BYTES:
        raise WorkerRunError("Worker input exceeds the configured copy limits")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source_file, destination)


def _copy_task_workspace(source: pathlib.Path, destination: pathlib.Path, totals: dict) -> None:
    workspace = source / "workspace"
    if not workspace.exists():
        return
    if workspace.is_symlink() or not workspace.is_dir():
        raise WorkerRunError("Task workspace is unavailable or unsafe")
    for current, dirnames, filenames in os.walk(workspace, topdown=True, followlinks=False):
        current_path = pathlib.Path(current)
        dirnames[:] = [
            name for name in dirnames
            if name.casefold() not in _EXCLUDED_DIRS
            and not (current_path / name).is_symlink()
        ]
        for filename in filenames:
            source_file = current_path / filename
            if source_file.is_symlink() or _excluded_file(source_file):
                continue
            relative = pathlib.Path("workspace") / source_file.relative_to(workspace)
            _copy_input_file(source_file, destination / relative, totals)


def _stage_worker_inputs(
    source: pathlib.Path,
    destination: pathlib.Path,
    source_paths: list[str] | None = None,
) -> list[str]:
    """Stage the minimal runtime template, task workspace, and explicit source files."""
    if source_paths is None:
        source_paths = []
    if not isinstance(source_paths, list) or len(source_paths) > MAX_COPY_FILES:
        raise ValueError("Selected source files must be a bounded list of relative paths")
    destination.mkdir(parents=True, exist_ok=False)
    totals = {"files": 0, "bytes": 0}
    included = set()
    runtime_source = PROJECT_ROOT / pathlib.PurePosixPath(WORKER_RUNTIME_PATH)
    if not runtime_source.is_file() or runtime_source.is_symlink():
        raise WorkerRunError("Minimal worker harness template is unavailable")
    _copy_input_file(runtime_source, destination / pathlib.PurePosixPath(WORKER_RUNTIME_PATH), totals)
    included.add(WORKER_RUNTIME_PATH)
    _copy_task_workspace(source, destination, totals)
    for relative_path in source_paths:
        source_file, relative = _validate_source_file(source, relative_path)
        if relative == "workspace" or relative.startswith("workspace/"):
            raise ValueError("Workspace files are staged separately from selected source files")
        if relative in included:
            continue
        _copy_input_file(source_file, destination / pathlib.PurePosixPath(relative), totals)
        included.add(relative)
    return sorted(included)


def _run_storage_size(run_dir: pathlib.Path) -> int:
    total = 0
    for current, _, filenames in os.walk(run_dir, followlinks=False):
        current_path = pathlib.Path(current)
        for filename in filenames:
            path = current_path / filename
            if path.is_symlink():
                continue
            try:
                total += path.stat().st_size
            except OSError:
                continue
    return total


def _enforce_run_retention(storage: pathlib.Path, protected_run_id: str) -> None:
    """Prune only known, completed run directories within count and size limits."""
    records = []
    for run_dir in storage.iterdir():
        if (
            not _RUN_ID_RE.fullmatch(run_dir.name)
            or run_dir.is_symlink()
            or not run_dir.is_dir()
        ):
            continue
        record_path = run_dir / "run.json"
        if record_path.is_symlink() or not record_path.is_file():
            continue
        try:
            record = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(record, dict) or record.get("run_id") != run_dir.name:
            continue
        records.append({
            "path": run_dir,
            "status": record.get("status"),
            "created_at": record.get("created_at", ""),
            "size": _run_storage_size(run_dir),
        })

    total_size = sum(item["size"] for item in records)
    count = len(records)
    candidates = sorted(
        (
            item for item in records
            if item["path"].name != protected_run_id
            and item["status"] in ("completed", "failed")
        ),
        key=lambda item: (item["created_at"], item["path"].name),
    )
    to_remove = []
    for item in candidates:
        if count <= MAX_RETAINED_RUNS and total_size <= MAX_RUN_STORAGE_BYTES:
            break
        to_remove.append(item)
        count -= 1
        total_size -= item["size"]
    if count > MAX_RETAINED_RUNS or total_size > MAX_RUN_STORAGE_BYTES:
        raise WorkerRunError("Worker run storage limit is occupied by active or unrecognized runs")
    for item in to_remove:
        shutil.rmtree(item["path"])


def create_worker_run(
    source_root: pathlib.Path | str | None = None,
    runs_root: pathlib.Path | str | None = None,
    run_id: str | None = None,
    source_paths: list[str] | None = None,
) -> dict:
    """Create a minimal baseline and mutable copy from explicitly selected inputs."""
    source = pathlib.Path(source_root or PROJECT_ROOT)
    if source.is_symlink() or not source.is_dir():
        raise WorkerRunError("Worker source must be a non-symlink directory")
    source = source.resolve(strict=True)
    storage = pathlib.Path(runs_root or RUNS_DIR).resolve()
    selected_id = _validate_run_id(run_id or uuid.uuid4().hex)
    run_dir = storage / selected_id
    run_dir.mkdir(parents=True, exist_ok=False)
    baseline_dir = run_dir / "baseline"
    worker_dir = run_dir / "worker"
    try:
        included_files = _stage_worker_inputs(source, baseline_dir, source_paths)
        _stage_worker_inputs(baseline_dir, worker_dir, included_files)
        record = {
            "run_id": selected_id,
            "status": "created",
            "created_at": _now(),
            "source_files": [path for path in included_files if path != WORKER_RUNTIME_PATH and not path.startswith("workspace/")],
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
            "error": None,
        }
        _write_record(run_dir, record)
        _enforce_run_retention(storage, selected_id)
    except Exception:
        shutil.rmtree(run_dir, ignore_errors=True)
        raise
    return {
        "run_id": selected_id,
        "run_dir": run_dir,
        "baseline_dir": baseline_dir,
        "worker_dir": worker_dir,
        "source_files": [path for path in included_files if path != WORKER_RUNTIME_PATH and not path.startswith("workspace/")],
    }


def _write_record(run_dir: pathlib.Path, record: dict) -> None:
    record_path = run_dir / "run.json"
    temporary_path = run_dir / "run.json.tmp"
    temporary_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    os.replace(temporary_path, record_path)


def _snapshot_tree(root: pathlib.Path) -> dict[str, bytes]:
    if not root.is_dir() or root.is_symlink():
        raise WorkerRunError("Run copy is missing or unsafe")
    files = {}
    total_bytes = 0
    for current, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current_path = pathlib.Path(current)
        for dirname in list(dirnames):
            if (current_path / dirname).is_symlink():
                raise WorkerRunError("Worker output contains a symbolic link")
        for filename in filenames:
            path = current_path / filename
            if path.is_symlink():
                raise WorkerRunError("Worker output contains a symbolic link")
            if not path.is_file():
                raise WorkerRunError("Worker output contains an unsupported file entry")
            relative = path.relative_to(root).as_posix()
            if relative.startswith("../") or pathlib.PurePosixPath(relative).is_absolute():
                raise WorkerRunError("Worker output contains an unsafe path")
            data = path.read_bytes()
            files[relative] = data
            total_bytes += len(data)
            if len(files) > MAX_COPY_FILES or total_bytes > MAX_COPY_BYTES:
                raise WorkerRunError("Worker output exceeds the configured size limits")
    return files


def compute_file_changes(baseline_dir: pathlib.Path | str, worker_dir: pathlib.Path | str) -> list[dict]:
    """Return added, modified, and deleted files with full UTF-8 diffs where possible."""
    baseline = _snapshot_tree(pathlib.Path(baseline_dir))
    current = _snapshot_tree(pathlib.Path(worker_dir))
    changes = []
    for relative in sorted(set(baseline) | set(current)):
        old = baseline.get(relative)
        new = current.get(relative)
        if old == new:
            continue
        status = "added" if old is None else "deleted" if new is None else "modified"
        try:
            old_text = old.decode("utf-8") if old is not None else ""
            new_text = new.decode("utf-8") if new is not None else ""
        except UnicodeDecodeError:
            old_text = new_text = None
            diff = f"Binary files baseline/{relative} and worker/{relative} differ\n"
        else:
            diff = "".join(
                difflib.unified_diff(
                    old_text.splitlines(keepends=True),
                    new_text.splitlines(keepends=True),
                    fromfile=f"baseline/{relative}",
                    tofile=f"worker/{relative}",
                )
            )
            if not diff:
                source_path = f"baseline/{relative}" if old is not None else "/dev/null"
                target_path = f"worker/{relative}" if new is not None else "/dev/null"
                diff = f"--- {source_path}\n+++ {target_path}\n"
        changes.append({
            "path": relative,
            "status": status,
            "baseline": old_text,
            "current": new_text if new is not None else None,
            "diff": diff,
        })
    return changes


def _write_patch(run_dir: pathlib.Path, changes: list[dict]) -> pathlib.Path:
    patch = "".join(change["diff"] for change in changes)
    if len(patch.encode("utf-8")) > MAX_PATCH_BYTES:
        raise WorkerRunError("Generated patch exceeds the configured size limit")
    patch_path = run_dir / "changes.patch"
    temporary_path = run_dir / "changes.patch.tmp"
    temporary_path.write_text(patch, encoding="utf-8")
    os.replace(temporary_path, patch_path)
    return patch_path


def run_worker_task(
    task: str,
    run_id: str | None = None,
    source_root: pathlib.Path | str | None = None,
    runs_root: pathlib.Path | str | None = None,
    source_paths: list[str] | None = None,
    timeout: float = 1800,
) -> dict:
    """Run a task against minimal, explicitly staged inputs and retain its patch."""
    if not isinstance(task, str) or not task.strip() or len(task) > MAX_TASK_CHARACTERS or "\0" in task:
        raise ValueError("Task must be non-empty and at most 20000 characters")
    run = create_worker_run(
        source_root=source_root,
        runs_root=runs_root,
        run_id=run_id,
        source_paths=source_paths,
    )
    record_path = run["run_dir"] / "run.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record.update({"status": "running", "started_at": _now()})
    _write_record(run["run_dir"], record)

    run_token = secrets.token_urlsafe(32)
    network_name = None
    gateway_started = False
    broker = None
    result = {"ok": False, "error": "worker_not_started", "detail": "Worker setup did not complete"}
    try:
        broker = HostBroker(run["run_dir"], run["run_id"])
        broker.start()
        network = create_worker_network(run["run_id"])
        if not network.get("ok"):
            result = network
        else:
            network_name = network["network_name"]
            broker.record_event("run_started", "Worker runtime is starting.", status="running")
            gateway = start_worker_gateway(
                run["run_id"], network_name, str(broker.exchange_dir), run_token
            )
            if not gateway.get("ok"):
                result = gateway
                broker.record_event(
                    "error", "Worker relay could not be started.", status="failure"
                )
            else:
                gateway_started = True
                result = run_worker_container(
                    work_dir=str(run["worker_dir"]),
                    task=task,
                    run_id=run["run_id"],
                    gateway_url=f"http://worker-gateway:{RELAY_PORT}",
                    run_token=run_token,
                    timeout=timeout,
                    network_name=network_name,
                )
                broker.record_event(
                    "task_finished" if result.get("ok") else "error",
                    "Worker container finished." if result.get("ok") else "Worker container failed.",
                    status="completed" if result.get("ok") else "failure",
                )
    except Exception as exc:
        result = {
            "ok": False,
            "error": "worker_setup_failed",
            "detail": str(exc),
        }
        if broker:
            try:
                broker.record_event("error", "Worker setup failed.", status="failure")
            except Exception:
                pass
    finally:
        cleanup_errors = []
        if gateway_started and not stop_worker_gateway(run["run_id"]):
            cleanup_errors.append("gateway_cleanup_failed")
        if broker:
            broker_stopped = broker.stop()
            if not broker_stopped:
                cleanup_errors.append("broker_shutdown_failed")
            else:
                broker.cleanup_exchange()
        if network_name and not remove_worker_network(run["run_id"]):
            cleanup_errors.append("network_cleanup_failed")
        if cleanup_errors:
            result["ok"] = False
            result["error"] = "worker_cleanup_failed"
            result["detail"] = ", ".join(cleanup_errors)

    try:
        changes = compute_file_changes(run["baseline_dir"], run["worker_dir"])
        patch_path = _write_patch(run["run_dir"], changes)
        record["status"] = "completed" if result.get("ok") else "failed"
        record["exit_code"] = result.get("exit_code")
        record["error"] = None if result.get("ok") else result.get("error", "worker_failed")
        record["finished_at"] = _now()
        _write_record(run["run_dir"], record)
        result.update({
            "run_id": run["run_id"],
            "status": record["status"],
            "run_dir": str(run["run_dir"]),
            "patch_path": str(patch_path),
            "source_files": run["source_files"],
            "file_changes": [
                {"path": item["path"], "status": item["status"]}
                for item in changes
            ],
        })
        return result
    except Exception as exc:
        record.update({
            "status": "failed",
            "finished_at": _now(),
            "error": "unsafe_or_unreadable_worker_output",
        })
        _write_record(run["run_dir"], record)
        return {
            "ok": False,
            "error": "unsafe_or_unreadable_worker_output",
            "detail": str(exc),
            "run_id": run["run_id"],
            "status": "failed",
            "run_dir": str(run["run_dir"]),
        }