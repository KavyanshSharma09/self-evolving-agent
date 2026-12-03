"""Stage and supervise minimal disposable inputs for isolated worker runs."""

import difflib
import ast
import hashlib
import json
import os
import pathlib
import re
import shutil
import secrets
import urllib.error
import urllib.parse
import urllib.request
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
MAX_SUPERVISOR_RESPONSE_BYTES = 256 * 1024
MAX_WORKER_RUNTIME_BYTES = 512 * 1024
MAX_EVENT_LOG_BYTES = 2 * 1024 * 1024
_RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_RUNTIME_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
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


def _read_runtime_bytes(path: pathlib.Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise WorkerRunError("Worker runtime source is missing or unsafe")
    try:
        if path.stat().st_size > MAX_WORKER_RUNTIME_BYTES:
            raise WorkerRunError("Worker runtime source exceeds the size limit")
        data = path.read_bytes()
    except OSError as exc:
        raise WorkerRunError("Worker runtime source cannot be read") from exc
    if len(data) > MAX_WORKER_RUNTIME_BYTES:
        raise WorkerRunError("Worker runtime source exceeds the size limit")
    return data


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _worker_tests_passed(run_dir: pathlib.Path, run_id: str) -> bool:
    events_path = run_dir / "events.jsonl"
    if events_path.is_symlink() or not events_path.is_file():
        return False
    try:
        if events_path.stat().st_size > MAX_EVENT_LOG_BYTES:
            return False
        lines = events_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return False

    latest_test_status = None
    previous_sequence = 0
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        sequence = event.get("sequence") if isinstance(event, dict) else None
        if not (
            isinstance(event, dict)
            and event.get("run_id") == run_id
            and isinstance(sequence, int)
            and not isinstance(sequence, bool)
            and sequence > previous_sequence
        ):
            continue
        previous_sequence = sequence
        if (
            event.get("type") == "tool_finished"
            and event.get("tool") == "worker_run_tests"
            and event.get("status") in ("success", "failure")
        ):
            latest_test_status = event["status"]
    return latest_test_status == "success"


def _runtime_file_in_tree(tree_root: pathlib.Path) -> pathlib.Path:
    if tree_root.is_symlink() or not tree_root.is_dir():
        raise WorkerRunError("Worker runtime tree is missing or unsafe")
    root = tree_root.resolve(strict=True)
    candidate = root
    for part in pathlib.PurePosixPath(WORKER_RUNTIME_PATH).parts:
        candidate = candidate / part
        if candidate.is_symlink():
            raise WorkerRunError("Worker runtime path cannot contain a symbolic link")
    if not candidate.is_file():
        raise WorkerRunError("Worker runtime source is missing or unsafe")
    try:
        candidate.resolve(strict=True).relative_to(root)
    except (OSError, ValueError) as exc:
        raise WorkerRunError("Worker runtime path is outside its run tree") from exc
    return candidate


def _changed_worker_runtime_support(
    baseline_dir: pathlib.Path,
    worker_dir: pathlib.Path,
    changed_paths: list[str] | None = None,
) -> list[str]:
    if changed_paths is None:
        changed_paths = [
            item["path"]
            for item in compute_file_changes(baseline_dir, worker_dir)
        ]
    return [
        path for path in changed_paths
        if path.startswith("isolated_worker/") and path != WORKER_RUNTIME_PATH
    ]


def _worker_runtime_candidate(
    run_dir: pathlib.Path,
    baseline_dir: pathlib.Path,
    worker_dir: pathlib.Path,
    task_succeeded: bool,
    changed_paths: list[str] | None = None,
) -> dict:
    try:
        baseline = _read_runtime_bytes(_runtime_file_in_tree(baseline_dir))
        candidate = _read_runtime_bytes(_runtime_file_in_tree(worker_dir))
    except WorkerRunError as exc:
        return {
            "active_sha256": None,
            "candidate_sha256": None,
            "candidate_status": "not_promotable",
            "tests_passed": False,
            "reason": str(exc),
        }

    active_hash = _sha256(baseline)
    candidate_hash = _sha256(candidate)
    runtime = {
        "active_sha256": active_hash,
        "candidate_sha256": None,
        "candidate_status": "unchanged",
        "tests_passed": False,
        "reason": None,
    }
    if candidate_hash == active_hash:
        return runtime

    tests_passed = _worker_tests_passed(run_dir, run_dir.name)
    runtime.update({
        "candidate_sha256": candidate_hash,
        "tests_passed": tests_passed,
    })
    unsupported_runtime_changes = _changed_worker_runtime_support(
        baseline_dir, worker_dir, changed_paths
    )
    try:
        ast.parse(candidate.decode("utf-8"), filename=WORKER_RUNTIME_PATH)
    except (UnicodeDecodeError, SyntaxError):
        syntax_valid = False
    else:
        syntax_valid = True
    if not syntax_valid:
        runtime.update({
            "candidate_status": "not_promotable",
            "reason": "Candidate runtime is not valid UTF-8 Python source.",
        })
    elif not task_succeeded:
        runtime.update({
            "candidate_status": "not_promotable",
            "reason": "The worker task did not complete successfully.",
        })
    elif unsupported_runtime_changes:
        runtime.update({
            "candidate_status": "not_promotable",
            "reason": (
                "Only isolated_worker/runtime.py is activated; other isolated_worker "
                "changes must be reviewed and applied separately."
            ),
        })
    elif not tests_passed:
        runtime.update({
            "candidate_status": "not_promotable",
            "reason": "The latest worker_run_tests result did not pass.",
        })
    else:
        runtime["candidate_status"] = "pending_review"
        runtime["reason"] = "Review the patch before approving this runtime."
    return runtime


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
            "worker_runtime": {
                "active_sha256": _sha256(
                    _read_runtime_bytes(baseline_dir / pathlib.PurePosixPath(WORKER_RUNTIME_PATH))
                ),
                "candidate_sha256": None,
                "candidate_status": "unchanged",
                "tests_passed": False,
                "reason": None,
            },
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


def _read_finished_run(run_id: str, runs_root: pathlib.Path | str | None = None):
    selected_id = _validate_run_id(run_id)
    root = pathlib.Path(runs_root or RUNS_DIR)
    if root.is_symlink() or not root.is_dir():
        raise WorkerRunError("Worker run storage is unavailable or unsafe")
    root = root.resolve(strict=True)
    run_dir = root / selected_id
    if run_dir.is_symlink() or not run_dir.is_dir():
        raise WorkerRunError("Worker run was not found")
    resolved_run_dir = run_dir.resolve(strict=True)
    try:
        resolved_run_dir.relative_to(root)
    except ValueError as exc:
        raise WorkerRunError("Worker run path is outside run storage") from exc
    record_path = resolved_run_dir / "run.json"
    if record_path.is_symlink() or not record_path.is_file():
        raise WorkerRunError("Worker run record is missing or unsafe")
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkerRunError("Worker run record is unreadable") from exc
    if (
        not isinstance(record, dict)
        or record.get("run_id") != selected_id
        or record.get("status") != "completed"
        or record.get("error") is not None
    ):
        raise WorkerRunError("Only successfully completed worker runs can promote a runtime")
    return resolved_run_dir, record


def inspect_worker_runtime_candidate(
    run_id: str,
    *,
    runs_root: pathlib.Path | str | None = None,
) -> dict:
    try:
        run_dir, record = _read_finished_run(run_id, runs_root)
        runtime = record.get("worker_runtime")
        if not isinstance(runtime, dict):
            raise WorkerRunError("Worker runtime status was not recorded for this run")
        if runtime.get("candidate_status") != "pending_review":
            return {
                "ok": False,
                "error": "runtime_candidate_not_promotable",
                "detail": runtime.get("reason") or "This run has no promotable runtime candidate.",
                "worker_runtime": runtime,
            }
        if (
            runtime.get("tests_passed") is not True
            or not _worker_tests_passed(run_dir, run_id)
        ):
            raise WorkerRunError("Candidate runtime tests were not confirmed as passing")
        if _changed_worker_runtime_support(
            run_dir / "baseline", run_dir / "worker"
        ):
            raise WorkerRunError(
                "Only isolated_worker/runtime.py is activated; other package changes "
                "must be reviewed and applied separately"
            )
        candidate_path = _runtime_file_in_tree(run_dir / "worker")
        candidate_hash = _sha256(_read_runtime_bytes(candidate_path))
        if candidate_hash != runtime.get("candidate_sha256"):
            raise WorkerRunError("Candidate runtime changed after its run was recorded")
        return {
            "ok": True,
            "run_id": run_id,
            "worker_runtime": runtime,
            "patch_path": str(run_dir / "changes.patch"),
        }
    except (OSError, ValueError, WorkerRunError) as exc:
        return {"ok": False, "error": "runtime_candidate_invalid", "detail": str(exc)}


def _active_runtime_path(project_root: pathlib.Path | str | None = None) -> pathlib.Path:
    root = pathlib.Path(project_root or PROJECT_ROOT)
    if root.is_symlink() or not root.is_dir():
        raise WorkerRunError("Project root is unavailable or unsafe")
    root = root.resolve(strict=True)
    runtime_path = root / pathlib.PurePosixPath(WORKER_RUNTIME_PATH)
    package_dir = runtime_path.parent
    if package_dir.is_symlink() or not package_dir.is_dir():
        raise WorkerRunError("Worker runtime directory is unavailable or unsafe")
    resolved = runtime_path.resolve(strict=False)
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise WorkerRunError("Worker runtime path is outside the project") from exc
    return runtime_path


def _atomic_write(path: pathlib.Path, data: bytes) -> None:
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(data)
            stream.flush()
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _store_runtime_release(
    releases_root: pathlib.Path,
    data: bytes,
    digest: str,
    *,
    parent_sha256: str | None,
    source_run_id: str | None,
) -> None:
    release_dir = releases_root / digest
    if release_dir.is_symlink():
        raise WorkerRunError("Runtime release directory cannot be a symbolic link")
    release_dir.mkdir(parents=True, exist_ok=True)
    runtime_path = release_dir / "runtime.py"
    if runtime_path.exists():
        if _sha256(_read_runtime_bytes(runtime_path)) != digest:
            raise WorkerRunError("Existing runtime release does not match its digest")
    else:
        _atomic_write(runtime_path, data)

    record_path = release_dir / "release.json"
    if record_path.is_symlink():
        raise WorkerRunError("Runtime release record cannot be a symbolic link")
    release = {
        "sha256": digest,
        "parent_sha256": parent_sha256,
        "source_run_id": source_run_id,
        "created_at": _now(),
    }
    if record_path.exists():
        try:
            existing = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkerRunError("Existing runtime release record is unreadable") from exc
        if not isinstance(existing, dict) or existing.get("sha256") != digest:
            raise WorkerRunError("Existing runtime release record does not match its digest")
    else:
        _atomic_write(
            record_path,
            json.dumps(release, indent=2).encode("utf-8"),
        )


def list_worker_runtime_releases(
    *,
    project_root: pathlib.Path | str | None = None,
    runs_root: pathlib.Path | str | None = None,
) -> dict:
    try:
        active_path = _active_runtime_path(project_root)
        active_hash = _sha256(_read_runtime_bytes(active_path))
        root = pathlib.Path(runs_root or RUNS_DIR)
        if root.is_symlink():
            raise WorkerRunError("Worker run storage cannot be a symbolic link")
        releases_root = root.resolve() / "runtime_releases"
        if releases_root.is_symlink():
            raise WorkerRunError("Runtime release storage cannot be a symbolic link")
        releases = []
        if releases_root.is_dir():
            for release_dir in releases_root.iterdir():
                if (
                    not _RUNTIME_HASH_RE.fullmatch(release_dir.name)
                    or release_dir.is_symlink()
                    or not release_dir.is_dir()
                ):
                    continue
                runtime_path = release_dir / "runtime.py"
                metadata_path = release_dir / "release.json"
                if (
                    runtime_path.is_symlink()
                    or not runtime_path.is_file()
                    or metadata_path.is_symlink()
                    or not metadata_path.is_file()
                ):
                    continue
                try:
                    digest = _sha256(_read_runtime_bytes(runtime_path))
                    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError, WorkerRunError):
                    continue
                if digest != release_dir.name or not isinstance(metadata, dict):
                    continue
                created_at = metadata.get("created_at")
                if not isinstance(created_at, str) or len(created_at) > 80:
                    created_at = ""
                source_run_id = metadata.get("source_run_id")
                if not isinstance(source_run_id, str) or not _RUN_ID_RE.fullmatch(source_run_id):
                    source_run_id = None
                parent_hash = metadata.get("parent_sha256")
                if not isinstance(parent_hash, str) or not _RUNTIME_HASH_RE.fullmatch(parent_hash):
                    parent_hash = None
                releases.append({
                    "sha256": digest,
                    "active": digest == active_hash,
                    "created_at": created_at or None,
                    "source_run_id": source_run_id,
                    "parent_sha256": parent_hash,
                })
        releases.sort(key=lambda item: (item["created_at"] or "", item["sha256"]), reverse=True)
        return {"ok": True, "active_sha256": active_hash, "releases": releases}
    except (OSError, ValueError, WorkerRunError) as exc:
        return {"ok": False, "error": "runtime_release_unavailable", "detail": str(exc)}


def promote_worker_runtime(
    run_id: str,
    approval: str,
    *,
    project_root: pathlib.Path | str | None = None,
    runs_root: pathlib.Path | str | None = None,
) -> dict:
    if os.environ.get("SUPERVISOR_URL"):
        return {
            "ok": False,
            "error": "host_promotion_required",
            "detail": "Promote the runtime from the host project, not the read-only app container.",
        }
    expected_approval = f"promote worker runtime {run_id}"
    if approval != expected_approval:
        return {"ok": False, "error": "approval_phrase_mismatch"}

    try:
        run_dir, record = _read_finished_run(run_id, runs_root)
        runtime = record.get("worker_runtime")
        if not isinstance(runtime, dict) or runtime.get("candidate_status") != "pending_review":
            raise WorkerRunError("This worker run has no pending runtime candidate")
        if (
            runtime.get("tests_passed") is not True
            or not _worker_tests_passed(run_dir, run_id)
        ):
            raise WorkerRunError("Candidate runtime tests must pass before promotion")
        if _changed_worker_runtime_support(
            run_dir / "baseline", run_dir / "worker"
        ):
            raise WorkerRunError(
                "Only isolated_worker/runtime.py is activated; other package changes "
                "must be reviewed and applied separately"
            )

        active_path = _active_runtime_path(project_root)
        active_data = _read_runtime_bytes(active_path)
        active_hash = _sha256(active_data)
        if active_hash != runtime.get("active_sha256"):
            raise WorkerRunError("Active runtime changed since this candidate was created")
        candidate_path = _runtime_file_in_tree(run_dir / "worker")
        candidate_data = _read_runtime_bytes(candidate_path)
        candidate_hash = _sha256(candidate_data)
        if candidate_hash != runtime.get("candidate_sha256"):
            raise WorkerRunError("Candidate runtime changed after its run was recorded")
        if candidate_hash == active_hash:
            raise WorkerRunError("Candidate runtime is unchanged")
        try:
            ast.parse(candidate_data.decode("utf-8"), filename=WORKER_RUNTIME_PATH)
        except (UnicodeDecodeError, SyntaxError) as exc:
            raise WorkerRunError("Candidate runtime is not valid UTF-8 Python source") from exc

        project = pathlib.Path(project_root or PROJECT_ROOT).resolve(strict=True)
        root = pathlib.Path(runs_root or RUNS_DIR)
        if root.is_symlink():
            raise WorkerRunError("Worker run storage cannot be a symbolic link")
        releases_root = root.resolve() / "runtime_releases"
        if releases_root.is_symlink():
            raise WorkerRunError("Runtime release storage cannot be a symbolic link")
        releases_root.mkdir(parents=True, exist_ok=True)
        lock_path = project / "isolated_worker" / ".runtime-promotion.lock"
        try:
            with lock_path.open("x", encoding="ascii") as lock:
                lock.write(run_id)
        except FileExistsError as exc:
            raise WorkerRunError("Another worker runtime promotion is in progress") from exc
        try:
            if _sha256(_read_runtime_bytes(active_path)) != active_hash:
                raise WorkerRunError("Active runtime changed during promotion")
            _store_runtime_release(
                releases_root,
                active_data,
                active_hash,
                parent_sha256=None,
                source_run_id=None,
            )
            _store_runtime_release(
                releases_root,
                candidate_data,
                candidate_hash,
                parent_sha256=active_hash,
                source_run_id=run_id,
            )
            try:
                _atomic_write(active_path, candidate_data)
                runtime.update({
                    "candidate_status": "promoted",
                    "promoted_at": _now(),
                    "reason": "Approved and activated for subsequent worker runs.",
                })
                _write_record(run_dir, record)
            except Exception:
                _atomic_write(active_path, active_data)
                raise
        finally:
            lock_path.unlink(missing_ok=True)

        return {
            "ok": True,
            "run_id": run_id,
            "active_sha256": candidate_hash,
            "previous_sha256": active_hash,
        }
    except (OSError, ValueError, WorkerRunError) as exc:
        return {"ok": False, "error": "runtime_promotion_failed", "detail": str(exc)}


def rollback_worker_runtime(
    version_sha256: str,
    approval: str,
    *,
    project_root: pathlib.Path | str | None = None,
    runs_root: pathlib.Path | str | None = None,
) -> dict:
    if os.environ.get("SUPERVISOR_URL"):
        return {
            "ok": False,
            "error": "host_promotion_required",
            "detail": "Rollback the runtime from the host project, not the read-only app container.",
        }
    expected_approval = f"rollback worker runtime {version_sha256}"
    if (
        not isinstance(version_sha256, str)
        or not _RUNTIME_HASH_RE.fullmatch(version_sha256)
        or approval != expected_approval
    ):
        return {"ok": False, "error": "approval_phrase_mismatch"}
    try:
        active_path = _active_runtime_path(project_root)
        active_data = _read_runtime_bytes(active_path)
        active_hash = _sha256(active_data)
        root = pathlib.Path(runs_root or RUNS_DIR)
        if root.is_symlink():
            raise WorkerRunError("Worker run storage cannot be a symbolic link")
        releases_root = root.resolve() / "runtime_releases"
        release_dir = releases_root / version_sha256
        if releases_root.is_symlink() or release_dir.is_symlink():
            raise WorkerRunError("Runtime release path cannot be a symbolic link")
        target_data = _read_runtime_bytes(release_dir / "runtime.py")
        if _sha256(target_data) != version_sha256:
            raise WorkerRunError("Selected runtime release does not match its digest")
        try:
            ast.parse(target_data.decode("utf-8"), filename=WORKER_RUNTIME_PATH)
        except (UnicodeDecodeError, SyntaxError) as exc:
            raise WorkerRunError("Selected runtime release is not valid Python source") from exc

        project = pathlib.Path(project_root or PROJECT_ROOT).resolve(strict=True)
        lock_path = project / "isolated_worker" / ".runtime-promotion.lock"
        try:
            with lock_path.open("x", encoding="ascii") as lock:
                lock.write("rollback")
        except FileExistsError as exc:
            raise WorkerRunError("Another worker runtime promotion is in progress") from exc
        try:
            if _sha256(_read_runtime_bytes(active_path)) != active_hash:
                raise WorkerRunError("Active runtime changed during rollback")
            _store_runtime_release(
                releases_root,
                active_data,
                active_hash,
                parent_sha256=None,
                source_run_id=None,
            )
            _atomic_write(active_path, target_data)
        finally:
            lock_path.unlink(missing_ok=True)
        return {
            "ok": True,
            "active_sha256": version_sha256,
            "previous_sha256": active_hash,
        }
    except (OSError, ValueError, WorkerRunError) as exc:
        return {"ok": False, "error": "runtime_rollback_failed", "detail": str(exc)}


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


def _run_supervised_worker_task(
    task: str,
    source_paths: list[str] | None,
    timeout: float,
) -> dict:
    """Ask the trusted host supervisor to create the disposable worker."""
    supervisor_url = os.environ.get("SUPERVISOR_URL", "")
    token = os.environ.get("SUPERVISOR_TOKEN", "")
    try:
        parsed = urllib.parse.urlsplit(supervisor_url)
        valid_url = (
            parsed.scheme == "http"
            and parsed.hostname == "host.docker.internal"
            and parsed.port == 8767
            and parsed.path in ("", "/")
            and not parsed.query
            and not parsed.fragment
            and parsed.username is None
            and parsed.password is None
        )
    except ValueError:
        valid_url = False
    if not valid_url or len(token) < 32:
        raise WorkerRunError("Trusted worker supervisor configuration is invalid")
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 1 <= timeout <= 1800:
        raise ValueError("Worker timeout is outside the configured limit")
    payload = json.dumps({
        "task": task,
        "source_paths": source_paths or [],
        "timeout": timeout,
    }).encode("utf-8")
    if len(payload) > 64 * 1024:
        raise ValueError("Worker request exceeds the configured size limit")
    request = urllib.request.Request(
        f"{supervisor_url.rstrip('/')}/v1/worker",
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=float(timeout) + 60) as response:
            raw = response.read(MAX_SUPERVISOR_RESPONSE_BYTES + 1)
            if response.status != 200:
                raise WorkerRunError("Trusted supervisor rejected the worker request")
    except urllib.error.HTTPError as exc:
        raise WorkerRunError("Trusted supervisor rejected the worker request") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise WorkerRunError("Trusted worker supervisor is unavailable") from exc
    if len(raw) > MAX_SUPERVISOR_RESPONSE_BYTES:
        raise WorkerRunError("Trusted supervisor response exceeds the configured size limit")
    try:
        result = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkerRunError("Trusted supervisor returned an invalid response") from exc
    if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
        raise WorkerRunError("Trusted supervisor returned an invalid response")
    return result


def run_worker_task(
    task: str,
    run_id: str | None = None,
    source_root: pathlib.Path | str | None = None,
    runs_root: pathlib.Path | str | None = None,
    source_paths: list[str] | None = None,
    timeout: float = 900,
) -> dict:
    """Run a task against minimal, explicitly staged inputs and retain its patch."""
    if not isinstance(task, str) or not task.strip() or len(task) > MAX_TASK_CHARACTERS or "\0" in task:
        raise ValueError("Task must be non-empty and at most 20000 characters")
    if os.environ.get("SUPERVISOR_URL"):
        return _run_supervised_worker_task(task, source_paths, timeout)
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
        record["worker_runtime"] = _worker_runtime_candidate(
            run["run_dir"],
            run["baseline_dir"],
            run["worker_dir"],
            task_succeeded=record["status"] == "completed",
            changed_paths=[item["path"] for item in changes],
        )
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
            "worker_runtime": record["worker_runtime"],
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