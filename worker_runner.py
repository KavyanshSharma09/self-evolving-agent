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
import time
from datetime import datetime, timezone

from sandbox import (
    create_worker_network,
    remove_worker_network,
    run_worker_container,
    run_worker_tests,
    start_worker_gateway,
    stop_worker_gateway,
)
from worker_gateway import HostBroker, RELAY_PORT
from isolated_worker.contracts import validate_task_plan


PROJECT_ROOT = pathlib.Path(__file__).resolve().parent
TRUSTED_PROJECT_ROOT = pathlib.Path(__file__).resolve().parent
RUNS_DIR = PROJECT_ROOT / ".agent_worker_runs"
WORKER_RUNTIME_PATH = "isolated_worker/runtime.py"
WORKER_CONTRACTS_PATH = "isolated_worker/contracts.py"
RUNTIME_BENCHMARK_PROFILE = "worker-runtime-contract-v1"
RUNTIME_BENCHMARK_TESTS = ("tests/test_worker_runtime.py",)
RUNTIME_BENCHMARK_TIMEOUT = 120
MAX_RUNTIME_LINEAGE_RECORDS = 2000
MAX_RUNTIME_LINEAGE_BYTES = 8 * 1024 * 1024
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


def _read_task_plan(run_dir: pathlib.Path, run_id: str) -> dict | None:
    event_path = run_dir / "events.jsonl"
    if event_path.is_symlink() or not event_path.is_file():
        return None
    try:
        if event_path.stat().st_size > MAX_EVENT_LOG_BYTES:
            return None
        lines = event_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    plans = []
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
        if event.get("type") == "task_plan":
            try:
                plans.append(validate_task_plan(event.get("plan")))
            except ValueError:
                return None
    return plans[0] if len(plans) == 1 else None


def _safe_worker_test_path(worker_dir: pathlib.Path, relative_path: str) -> pathlib.Path:
    normalized = relative_path.replace("\\", "/")
    pure_path = pathlib.PurePosixPath(normalized)
    if (
        not normalized.startswith("tests/")
        or pure_path.is_absolute()
        or pathlib.PureWindowsPath(relative_path).is_absolute()
        or pathlib.PureWindowsPath(relative_path).drive
        or any(part in ("", ".", "..") for part in normalized.split("/"))
    ):
        raise WorkerRunError("Acceptance test path is outside the tests directory")
    candidate = worker_dir.joinpath(*pure_path.parts)
    current = worker_dir
    for part in pure_path.parts:
        current = current / part
        if current.is_symlink():
            raise WorkerRunError("Acceptance test path cannot contain a symbolic link")
    if not candidate.is_file():
        raise WorkerRunError("Acceptance test file is unavailable in the worker copy")
    candidate.resolve(strict=True).relative_to(worker_dir.resolve(strict=True))
    return candidate


def _replay_task_plan(
    plan: dict | None,
    worker_dir: pathlib.Path,
    timeout: float = 120,
) -> dict:
    """Replay declared tests and literal workspace assertions in a fresh container."""
    if plan is None:
        return {
            "status": "failed",
            "checks": [],
            "reason": "A valid, host-recorded task plan is missing.",
        }
    test_paths = []
    check_results = []
    replay_error = None
    validation_error = None
    for check in plan["acceptance_checks"]:
        paths = check["test_paths"]
        if paths:
            try:
                checked_paths = []
                for path in paths:
                    _safe_worker_test_path(worker_dir, path)
                    checked_paths.append(path)
                test_paths.extend(checked_paths)
                check_results.append({"id": check["id"], "status": "pending", "detail": ""})
                continue
            except (OSError, ValueError, WorkerRunError) as exc:
                validation_error = "invalid_test_paths"
                check_results.append({
                    "id": check["id"],
                    "status": "failed",
                    "detail": str(exc)[:240],
                })
                continue

        assertion = check["input"]
        relative = assertion.get("path") if isinstance(assertion, dict) else None
        if (
            isinstance(relative, str)
            and relative.startswith("workspace/")
            and check["expected"] is not None
        ):
            try:
                pure_path = pathlib.PurePosixPath(relative)
                windows_path = pathlib.PureWindowsPath(relative)
                if (
                    "\\" in relative
                    or pure_path.is_absolute()
                    or windows_path.is_absolute()
                    or windows_path.drive
                    or any(part in ("", ".", "..") for part in relative.split("/"))
                ):
                    raise WorkerRunError("Workspace assertion path is unsafe")
                target = worker_dir.joinpath(*pure_path.parts)
                current = worker_dir
                for part in pure_path.parts:
                    current = current / part
                    if current.is_symlink():
                        raise WorkerRunError("Workspace assertion path contains a symbolic link")
                if not target.exists():
                    check_results.append({
                        "id": check["id"],
                        "status": "failed",
                        "detail": "Expected workspace output file is unavailable.",
                    })
                    continue
                if not target.is_file():
                    raise WorkerRunError("Workspace assertion must name a regular file")
                target.resolve(strict=True).relative_to(worker_dir.resolve(strict=True))
                content = target.read_text(encoding="utf-8")
                if isinstance(check["expected"], str):
                    passed = content == check["expected"]
                else:
                    passed = json.loads(content) == check["expected"]
                check_results.append({
                    "id": check["id"],
                    "status": "passed" if passed else "failed",
                    "detail": "Workspace output matched the expected value." if passed
                    else "Workspace output did not match the expected value.",
                })
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, WorkerRunError) as exc:
                if isinstance(exc, WorkerRunError):
                    validation_error = "unsafe_workspace_path"
                check_results.append({
                    "id": check["id"],
                    "status": "failed",
                    "detail": str(exc)[:240],
                })
            continue
        check_results.append({
            "id": check["id"],
            "status": "unverified",
            "detail": "No replayable test path or literal workspace assertion was declared.",
        })

    tests_passed = True
    if test_paths:
        if validation_error:
            tests_passed = False
        else:
            unique_paths = list(dict.fromkeys(test_paths))
            replay = run_worker_tests(
                str(worker_dir),
                unique_paths,
                timeout=max(1, min(180, int(timeout))),
            )
            tests_passed = replay.get("ok") is True
            replay_failure = replay.get("error")
            if not tests_passed and isinstance(replay_failure, str):
                if replay_failure.startswith(("docker_", "worker_network_")):
                    replay_error = replay_failure
                elif replay_failure not in {
                    "test_timeout",
                    "process_timeout",
                    "test_output_limit",
                    "output_limit",
                }:
                    validation_error = replay_failure
        for check in check_results:
            if check["status"] == "pending":
                check["status"] = (
                    "passed" if tests_passed
                    else "unverified" if replay_error
                    else "failed"
                )
                check["detail"] = (
                    "Independent Docker test replay passed."
                    if tests_passed
                    else "Docker test replay was unavailable."
                    if replay_error
                    else "Independent Docker test replay failed."
                )
    statuses = {check["status"] for check in check_results}
    if replay_error:
        overall = "unverified"
    elif validation_error:
        overall = "failed"
    elif "failed" in statuses or not tests_passed:
        overall = "failed"
    elif "unverified" in statuses:
        overall = "unverified"
    elif statuses and statuses == {"passed"}:
        overall = "passed"
    else:
        overall = "unverified"
    return {
        "status": overall,
        "checks": check_results,
        "tests_passed": tests_passed if test_paths else None,
        "error": validation_error or replay_error,
    }


def _sync_workspace_changes(
    source_root: pathlib.Path,
    baseline_dir: pathlib.Path,
    worker_dir: pathlib.Path,
    changes: list[dict],
) -> list[str]:
    """Persist only validated worker workspace file changes with conflict checks."""
    project = source_root.resolve(strict=True)
    workspace = project / "workspace"
    if workspace.is_symlink():
        raise WorkerRunError("Host workspace cannot be a symbolic link")
    workspace.mkdir(parents=True, exist_ok=True)
    baseline_workspace = baseline_dir / "workspace"
    worker_workspace = worker_dir / "workspace"
    prepared = []

    for change in changes:
        relative = change.get("path")
        if not isinstance(relative, str) or not relative.startswith("workspace/"):
            continue
        parts = pathlib.PurePosixPath(relative).parts
        if (
            len(parts) < 2
            or "\\" in relative
            or any(part in ("", ".", "..") or ":" in part for part in parts)
        ):
            raise WorkerRunError("Worker workspace change has an unsafe path")
        host_path = workspace.joinpath(*parts[1:])
        baseline_path = baseline_workspace.joinpath(*parts[1:])
        worker_path = worker_workspace.joinpath(*parts[1:])
        current = workspace
        for part in parts[1:]:
            current = current / part
            if current.is_symlink():
                raise WorkerRunError("Host workspace path cannot contain a symbolic link")
        status = change.get("status")
        if baseline_path.is_symlink() or worker_path.is_symlink():
            raise WorkerRunError("Worker workspace path cannot contain a symbolic link")
        if (
            baseline_path.exists() and not baseline_path.is_file()
            or host_path.exists() and not host_path.is_file()
        ):
            raise WorkerRunError("Workspace changes must target regular files")
        baseline_bytes = baseline_path.read_bytes() if baseline_path.is_file() else None
        current_bytes = host_path.read_bytes() if host_path.is_file() else None
        if current_bytes != baseline_bytes:
            raise WorkerRunError("Host workspace changed during worker execution")
        if status == "deleted":
            prepared.append((relative, status, host_path, None))
            continue
        if status not in ("added", "modified") or not worker_path.is_file():
            raise WorkerRunError("Worker workspace output is missing or unsafe")
        data = worker_path.read_bytes()
        if len(data) > MAX_COPY_BYTES:
            raise WorkerRunError("Worker workspace output exceeds the size limit")
        prepared.append((relative, status, host_path, data))

    applied = []
    for relative, status, host_path, data in prepared:
        if status == "deleted":
            if host_path.is_file():
                host_path.unlink()
                applied.append(relative)
            continue
        current = workspace
        for part in pathlib.PurePosixPath(relative).parts[1:-1]:
            current = current / part
            if current.is_symlink():
                raise WorkerRunError("Host workspace path cannot contain a symbolic link")
        if not isinstance(data, bytes):
            raise WorkerRunError("Worker workspace output is missing or unsafe")
        host_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = host_path.with_name(f".{host_path.name}.{secrets.token_hex(8)}.tmp")
        try:
            with temporary.open("xb") as stream:
                stream.write(data)
                stream.flush()
            os.replace(temporary, host_path)
        finally:
            temporary.unlink(missing_ok=True)
        applied.append(relative)
    return applied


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
    master_validation_passed: bool = True,
    benchmark: dict | None = None,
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
        "parent_sha256": active_hash,
        "benchmark": None,
        "reason": None,
    }
    if candidate_hash == active_hash:
        return runtime

    tests_passed = _worker_tests_passed(run_dir, run_dir.name)
    runtime.update({
        "candidate_sha256": candidate_hash,
        "tests_passed": tests_passed,
        "benchmark": benchmark,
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
    elif not master_validation_passed:
        runtime.update({
            "candidate_status": "not_promotable",
            "reason": "Independent host validation did not pass.",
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
    elif not _runtime_benchmark_passed(runtime):
        runtime.update({
            "candidate_status": "not_promotable",
            "reason": (
                benchmark.get("reason", "Independent runtime benchmark did not pass.")
                if isinstance(benchmark, dict)
                else "Independent runtime benchmark was not run."
            ),
        })
    else:
        runtime["candidate_status"] = "pending_review"
        runtime["reason"] = "Review the patch before approving this runtime."
    return runtime


def _stage_runtime_benchmark_suite(run_dir: pathlib.Path) -> str:
    """Snapshot trusted runtime tests outside the worker's writable project tree."""
    relative_paths = [
        *RUNTIME_BENCHMARK_TESTS,
        WORKER_CONTRACTS_PATH,
        "isolated_worker/Dockerfile",
        "isolated_worker/requirements.txt",
    ]
    package_init = TRUSTED_PROJECT_ROOT / "isolated_worker" / "__init__.py"
    if package_init.is_file() and not package_init.is_symlink():
        relative_paths.append("isolated_worker/__init__.py")

    suite_root = run_dir / "runtime_benchmark" / "suite"
    suite_root.mkdir(parents=True, exist_ok=False)
    digest = hashlib.sha256()
    for relative in sorted(relative_paths):
        source = TRUSTED_PROJECT_ROOT / pathlib.PurePosixPath(relative)
        if source.is_symlink() or not source.is_file():
            raise WorkerRunError("Trusted runtime benchmark input is missing or unsafe")
        try:
            source.resolve(strict=True).relative_to(TRUSTED_PROJECT_ROOT.resolve(strict=True))
            data = source.read_bytes()
        except (OSError, ValueError) as exc:
            raise WorkerRunError("Trusted runtime benchmark input cannot be read") from exc
        if len(data) > MAX_WORKER_RUNTIME_BYTES:
            raise WorkerRunError("Trusted runtime benchmark input exceeds the size limit")
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
        destination = suite_root / pathlib.PurePosixPath(relative)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
    return digest.hexdigest()


def _pytest_score(result: dict) -> dict:
    output = result.get("output")
    if not isinstance(output, str):
        output = ""
    counts = {"passed": 0, "failed": 0, "skipped": 0}
    for amount, label in re.findall(
        r"\b(\d+)\s+(passed|failed|error|errors|skipped|xfailed|xpassed)\b",
        output,
    ):
        value = int(amount)
        if label in ("failed", "error", "errors"):
            counts["failed"] += value
        elif label in ("skipped", "xfailed"):
            counts["skipped"] += value
        else:
            counts["passed"] += value
    executed = counts["passed"] + counts["failed"]
    score = round(counts["passed"] / executed, 6) if executed else None
    return {
        **counts,
        "score": score,
        "ok": result.get("ok") is True and counts["failed"] == 0 and counts["passed"] > 0,
    }


def _runtime_benchmark_passed(
    runtime: dict,
    expected_suite_sha256: str | None = None,
) -> bool:
    benchmark = runtime.get("benchmark") if isinstance(runtime, dict) else None
    if not isinstance(benchmark, dict) or benchmark.get("status") not in ("passed", "improved"):
        return False
    baseline = benchmark.get("baseline")
    candidate = benchmark.get("candidate")
    baseline_score = baseline.get("score") if isinstance(baseline, dict) else None
    candidate_score = candidate.get("score") if isinstance(candidate, dict) else None
    delta = benchmark.get("score_delta")
    return (
        benchmark.get("profile") == RUNTIME_BENCHMARK_PROFILE
        and (
            expected_suite_sha256 is None
            or benchmark.get("suite_sha256") == expected_suite_sha256
        )
        and isinstance(benchmark.get("suite_sha256"), str)
        and _RUNTIME_HASH_RE.fullmatch(benchmark["suite_sha256"]) is not None
        and isinstance(baseline, dict)
        and baseline.get("runtime_sha256") == runtime.get("parent_sha256")
        and isinstance(runtime.get("parent_sha256"), str)
        and _RUNTIME_HASH_RE.fullmatch(runtime["parent_sha256"]) is not None
        and runtime.get("parent_sha256") == runtime.get("active_sha256")
        and isinstance(candidate, dict)
        and candidate.get("runtime_sha256") == runtime.get("candidate_sha256")
        and isinstance(runtime.get("candidate_sha256"), str)
        and _RUNTIME_HASH_RE.fullmatch(runtime["candidate_sha256"]) is not None
        and candidate.get("ok") is True
        and isinstance(baseline_score, (int, float))
        and not isinstance(baseline_score, bool)
        and 0 <= baseline_score <= 1
        and isinstance(candidate_score, (int, float))
        and not isinstance(candidate_score, bool)
        and 0 <= candidate_score <= 1
        and isinstance(delta, (int, float))
        and not isinstance(delta, bool)
        and round(candidate_score - baseline_score, 6) == delta
        and candidate_score >= baseline_score
    )


def _safe_runtime_benchmark(value: dict) -> dict | None:
    if (
        not isinstance(value, dict)
        or value.get("profile") != RUNTIME_BENCHMARK_PROFILE
        or value.get("status") not in (
            "passed", "improved", "regression", "failed", "unavailable", "invalid",
        )
        or not isinstance(value.get("suite_sha256"), str)
        or _RUNTIME_HASH_RE.fullmatch(value["suite_sha256"]) is None
    ):
        return None

    safe = {
        "profile": RUNTIME_BENCHMARK_PROFILE,
        "suite_sha256": value["suite_sha256"],
        "status": value["status"],
    }
    for label in ("baseline", "candidate"):
        result = value.get(label)
        if not isinstance(result, dict):
            continue
        runtime_hash = result.get("runtime_sha256")
        if not isinstance(runtime_hash, str) or _RUNTIME_HASH_RE.fullmatch(runtime_hash) is None:
            continue
        score = result.get("score")
        if (
            isinstance(score, bool)
            or not isinstance(score, (int, float))
            or not 0 <= score <= 1
        ):
            score = None
        safe[label] = {
            "runtime_sha256": runtime_hash,
            "score": score,
            "ok": result.get("ok") if isinstance(result.get("ok"), bool) else None,
        }
    delta = value.get("score_delta")
    if (
        isinstance(delta, (int, float))
        and not isinstance(delta, bool)
        and -1 <= delta <= 1
    ):
        safe["score_delta"] = delta
    return safe


def _runtime_benchmark_tree(
    suite_root: pathlib.Path,
    destination: pathlib.Path,
    runtime_bytes: bytes,
) -> pathlib.Path:
    if destination.exists() or destination.is_symlink():
        raise WorkerRunError("Runtime benchmark destination already exists")
    shutil.copytree(suite_root, destination, symlinks=False)
    runtime_path = destination / pathlib.PurePosixPath(WORKER_RUNTIME_PATH)
    runtime_path.parent.mkdir(parents=True, exist_ok=True)
    runtime_path.write_bytes(runtime_bytes)
    return destination


def _run_runtime_benchmark(
    run_dir: pathlib.Path,
    baseline_dir: pathlib.Path,
    worker_dir: pathlib.Path,
    suite_sha256: str,
) -> dict:
    benchmark_root = run_dir / "runtime_benchmark"
    suite_root = benchmark_root / "suite"
    try:
        baseline_runtime = _read_runtime_bytes(_runtime_file_in_tree(baseline_dir))
        candidate_runtime = _read_runtime_bytes(_runtime_file_in_tree(worker_dir))
        baseline_tree = _runtime_benchmark_tree(
            suite_root, benchmark_root / "baseline", baseline_runtime
        )
        candidate_tree = _runtime_benchmark_tree(
            suite_root, benchmark_root / "candidate", candidate_runtime
        )
    except (OSError, WorkerRunError) as exc:
        return {
            "profile": RUNTIME_BENCHMARK_PROFILE,
            "suite_sha256": suite_sha256,
            "status": "invalid",
            "reason": str(exc)[:240],
        }

    baseline_result = run_worker_tests(
        str(baseline_tree),
        list(RUNTIME_BENCHMARK_TESTS),
        timeout=RUNTIME_BENCHMARK_TIMEOUT,
    )
    candidate_result = run_worker_tests(
        str(candidate_tree),
        list(RUNTIME_BENCHMARK_TESTS),
        timeout=RUNTIME_BENCHMARK_TIMEOUT,
    )
    baseline = {
        "runtime_sha256": _sha256(baseline_runtime),
        **_pytest_score(baseline_result),
    }
    candidate = {
        "runtime_sha256": _sha256(candidate_runtime),
        **_pytest_score(candidate_result),
    }
    infrastructure_errors = {
        "docker_unavailable",
        "docker_error",
        "worker_network_unavailable",
        "worker_network_unverified",
    }
    if (
        baseline_result.get("error") in infrastructure_errors
        or candidate_result.get("error") in infrastructure_errors
    ):
        status = "unavailable"
        reason = "Docker was unavailable for the trusted runtime benchmark."
    elif baseline["score"] is None:
        status = "invalid"
        reason = "The trusted runtime benchmark produced no measurable baseline score."
    elif candidate["score"] is None:
        status = "failed"
        reason = "The candidate produced no measurable runtime benchmark score."
    elif not candidate["ok"]:
        status = "failed"
        reason = "The candidate failed one or more trusted runtime benchmark tests."
    elif candidate["score"] < baseline["score"]:
        status = "regression"
        reason = "The candidate runtime score is lower than its parent runtime."
    elif candidate["score"] > baseline["score"]:
        status = "improved"
        reason = None
    else:
        status = "passed"
        reason = None
    return {
        "profile": RUNTIME_BENCHMARK_PROFILE,
        "suite_sha256": suite_sha256,
        "status": status,
        "baseline": baseline,
        "candidate": candidate,
        "score_delta": (
            round(candidate["score"] - baseline["score"], 6)
            if baseline["score"] is not None and candidate["score"] is not None
            else None
        ),
        "reason": reason,
    }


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
    contracts_source = PROJECT_ROOT / pathlib.PurePosixPath(WORKER_CONTRACTS_PATH)
    if not contracts_source.is_file() or contracts_source.is_symlink():
        raise WorkerRunError("Worker contract template is unavailable")
    _copy_input_file(
        contracts_source,
        destination / pathlib.PurePosixPath(WORKER_CONTRACTS_PATH),
        totals,
    )
    included.add(WORKER_CONTRACTS_PATH)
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
        benchmark_suite_sha256 = _stage_runtime_benchmark_suite(run_dir)
        active_runtime_sha256 = _sha256(
            _read_runtime_bytes(baseline_dir / pathlib.PurePosixPath(WORKER_RUNTIME_PATH))
        )
        record = {
            "run_id": selected_id,
            "status": "created",
            "created_at": _now(),
            "source_files": [
                path for path in included_files
                if path not in (WORKER_RUNTIME_PATH, WORKER_CONTRACTS_PATH)
                and not path.startswith("workspace/")
            ],
            "worker_runtime": {
                "active_sha256": active_runtime_sha256,
                "parent_sha256": active_runtime_sha256,
                "candidate_sha256": None,
                "candidate_status": "unchanged",
                "tests_passed": False,
                "reason": None,
            },
            "runtime_benchmark_suite_sha256": benchmark_suite_sha256,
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
        "source_files": [
            path for path in included_files
            if path not in (WORKER_RUNTIME_PATH, WORKER_CONTRACTS_PATH)
            and not path.startswith("workspace/")
        ],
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
        if not _runtime_benchmark_passed(
            runtime, record.get("runtime_benchmark_suite_sha256")
        ):
            raise WorkerRunError("Candidate runtime benchmark was not confirmed as passing")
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


def _append_runtime_lineage(runs_root: pathlib.Path, entry: dict) -> None:
    if (
        not isinstance(entry, dict)
        or not isinstance(entry.get("run_id"), str)
        or not _RUN_ID_RE.fullmatch(entry["run_id"])
        or not isinstance(entry.get("candidate_sha256"), str)
        or not _RUNTIME_HASH_RE.fullmatch(entry["candidate_sha256"])
        or not isinstance(entry.get("parent_sha256"), str)
        or not _RUNTIME_HASH_RE.fullmatch(entry["parent_sha256"])
    ):
        raise WorkerRunError("Runtime candidate lineage metadata is invalid")
    root = pathlib.Path(runs_root)
    if root.is_symlink() or not root.is_dir():
        raise WorkerRunError("Runtime lineage storage is unavailable or unsafe")
    root = root.resolve(strict=True)
    ledger_path = root / "runtime_lineage.jsonl"
    lock_path = root / ".runtime_lineage.lock"
    if ledger_path.is_symlink() or lock_path.is_symlink():
        raise WorkerRunError("Runtime lineage storage contains an unsafe path")

    encoded_entry = json.dumps(entry, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded_entry) > 16 * 1024:
        raise WorkerRunError("Runtime lineage record exceeds the size limit")
    try:
        with lock_path.open("a+b") as lock:
            if lock.seek(0, os.SEEK_END) == 0:
                lock.write(b"\0")
                lock.flush()
            lock.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                if ledger_path.exists():
                    if ledger_path.is_symlink() or not ledger_path.is_file():
                        raise WorkerRunError("Runtime lineage ledger is unsafe")
                    existing = ledger_path.read_bytes()
                    if len(existing) > MAX_RUNTIME_LINEAGE_BYTES:
                        raise WorkerRunError("Runtime lineage ledger exceeds the size limit")
                    rows = [
                        json.loads(line.decode("utf-8"))
                        for line in existing.splitlines()
                        if line
                    ]
                else:
                    rows = []
                rows.append(entry)
                rows = rows[-MAX_RUNTIME_LINEAGE_RECORDS:]
                data = b"".join(
                    json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                    + b"\n"
                    for row in rows
                )
                if len(data) > MAX_RUNTIME_LINEAGE_BYTES:
                    raise WorkerRunError("Runtime lineage ledger exceeds the size limit")
                _atomic_write(ledger_path, data)
            finally:
                lock.seek(0)
                if os.name == "nt":
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkerRunError("Runtime lineage ledger could not be updated") from exc


def list_worker_runtime_lineage(
    *,
    runs_root: pathlib.Path | str | None = None,
    limit: int = 50,
) -> dict:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        return {"ok": False, "error": "invalid_limit", "detail": "Lineage limit must be 1-200"}
    root = pathlib.Path(runs_root or RUNS_DIR)
    if root.is_symlink() or not root.is_dir():
        return {"ok": False, "error": "runtime_lineage_unavailable", "detail": "Runtime lineage storage is unavailable."}
    path = root / "runtime_lineage.jsonl"
    if path.is_symlink():
        return {"ok": False, "error": "runtime_lineage_unavailable", "detail": "Runtime lineage ledger is unsafe."}
    if not path.exists():
        return {"ok": True, "entries": []}
    try:
        if not path.is_file() or path.stat().st_size > MAX_RUNTIME_LINEAGE_BYTES:
            raise WorkerRunError("Runtime lineage ledger exceeds the size limit or is not a file")
        lines = path.read_text(encoding="utf-8").splitlines()
        entries = []
        for line in lines:
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(value, dict):
                continue
            run_id = value.get("run_id")
            parent = value.get("parent_sha256")
            candidate = value.get("candidate_sha256")
            benchmark = _safe_runtime_benchmark(value.get("benchmark"))
            if not (
                isinstance(run_id, str)
                and _RUN_ID_RE.fullmatch(run_id)
                and isinstance(parent, str)
                and _RUNTIME_HASH_RE.fullmatch(parent)
                and isinstance(candidate, str)
                and _RUNTIME_HASH_RE.fullmatch(candidate)
                and benchmark is not None
            ):
                continue
            entries.append({
                "run_id": run_id,
                "created_at": value.get("created_at")
                if isinstance(value.get("created_at"), str) else None,
                "parent_sha256": parent,
                "candidate_sha256": candidate,
                "candidate_status": value.get("candidate_status")
                if value.get("candidate_status") in (
                    "pending_review", "promoted", "not_promotable", "unchanged",
                ) else "not_promotable",
                "benchmark": benchmark,
            })
        return {"ok": True, "entries": entries[-limit:]}
    except (OSError, UnicodeDecodeError, WorkerRunError) as exc:
        return {"ok": False, "error": "runtime_lineage_unavailable", "detail": str(exc)}


def _store_runtime_release(
    releases_root: pathlib.Path,
    data: bytes,
    digest: str,
    *,
    parent_sha256: str | None,
    source_run_id: str | None,
    benchmark: dict | None = None,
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
    if _runtime_benchmark_passed({
        "active_sha256": parent_sha256,
        "parent_sha256": parent_sha256,
        "candidate_sha256": digest,
        "benchmark": benchmark,
    }):
        baseline = benchmark["baseline"]
        candidate = benchmark["candidate"]
        release["benchmark"] = {
            "profile": benchmark["profile"],
            "suite_sha256": benchmark["suite_sha256"],
            "baseline_score": baseline["score"],
            "candidate_score": candidate["score"],
            "score_delta": benchmark["score_delta"],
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
                benchmark = metadata.get("benchmark")
                if not isinstance(benchmark, dict):
                    benchmark = None
                if (
                    benchmark is not None
                    and benchmark.get("profile") == RUNTIME_BENCHMARK_PROFILE
                    and isinstance(benchmark.get("suite_sha256"), str)
                    and _RUNTIME_HASH_RE.fullmatch(benchmark["suite_sha256"])
                    and isinstance(benchmark.get("baseline_score"), (int, float))
                    and not isinstance(benchmark.get("baseline_score"), bool)
                    and 0 <= benchmark["baseline_score"] <= 1
                    and isinstance(benchmark.get("candidate_score"), (int, float))
                    and not isinstance(benchmark.get("candidate_score"), bool)
                    and 0 <= benchmark["candidate_score"] <= 1
                    and isinstance(benchmark.get("score_delta"), (int, float))
                    and not isinstance(benchmark.get("score_delta"), bool)
                    and -1 <= benchmark["score_delta"] <= 1
                ):
                    benchmark = {
                        "profile": benchmark["profile"],
                        "suite_sha256": benchmark["suite_sha256"],
                        "baseline_score": benchmark["baseline_score"],
                        "candidate_score": benchmark["candidate_score"],
                        "score_delta": benchmark["score_delta"],
                    }
                else:
                    benchmark = None
                releases.append({
                    "sha256": digest,
                    "active": digest == active_hash,
                    "created_at": created_at or None,
                    "source_run_id": source_run_id,
                    "parent_sha256": parent_hash,
                    "benchmark": benchmark,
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
        if not _runtime_benchmark_passed(
            runtime, record.get("runtime_benchmark_suite_sha256")
        ):
            raise WorkerRunError("Candidate runtime benchmark must pass before promotion")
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
                benchmark=runtime.get("benchmark"),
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


def _run_worker_task_once(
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
        task_plan = _read_task_plan(run["run_dir"], run["run_id"])
        validation = (
            _replay_task_plan(
                task_plan,
                run["worker_dir"],
                timeout=max(1, min(120, int(timeout / 2))),
            )
            if result.get("ok")
            else {
                "status": "not_run",
                "checks": [],
                "tests_passed": None,
            }
        )
        if result.get("ok") and task_plan is None:
            result.update({
                "ok": False,
                "error": "task_plan_missing",
                "detail": "Worker did not provide a valid host-recorded task plan.",
            })
        elif result.get("ok") and validation.get("error"):
            result.update({
                "ok": False,
                "error": (
                    "validation_unavailable"
                    if validation["error"] in {
                        "docker_unavailable",
                        "docker_error",
                        "worker_network_unavailable",
                        "worker_network_unverified",
                    }
                    else "validation_policy_failed"
                ),
                "detail": (
                    "Independent host validation could not run because Docker was unavailable."
                    if validation["error"] in {
                        "docker_unavailable",
                        "docker_error",
                        "worker_network_unavailable",
                        "worker_network_unverified",
                    }
                    else "The task plan contains an unsafe host acceptance-check path."
                ),
            })
        elif result.get("ok") and validation["status"] == "failed":
            result.update({
                "ok": False,
                "error": "master_validation_failed",
                "detail": "Independent host validation did not pass.",
            })
        changes = compute_file_changes(run["baseline_dir"], run["worker_dir"])
        patch_path = _write_patch(run["run_dir"], changes)
        record["status"] = "completed" if result.get("ok") else "failed"
        record["exit_code"] = result.get("exit_code")
        record["error"] = None if result.get("ok") else result.get("error", "worker_failed")
        record["finished_at"] = _now()
        record["task_plan"] = task_plan
        record["validation"] = validation
        workspace_sync = []
        if result.get("ok") and validation["status"] == "passed":
            workspace_sync = _sync_workspace_changes(
                pathlib.Path(source_root or PROJECT_ROOT),
                run["baseline_dir"],
                run["worker_dir"],
                changes,
            )
        record["workspace_sync"] = {
            "status": "applied" if workspace_sync else (
                "unchanged" if validation["status"] == "passed" else "blocked"
            ),
            "paths": workspace_sync,
        }
        changed_paths = [item["path"] for item in changes]
        runtime_benchmark = None
        if WORKER_RUNTIME_PATH in changed_paths:
            runtime_benchmark = _run_runtime_benchmark(
                run["run_dir"],
                run["baseline_dir"],
                run["worker_dir"],
                record["runtime_benchmark_suite_sha256"],
            )
            record["runtime_benchmark"] = runtime_benchmark
        record["worker_runtime"] = _worker_runtime_candidate(
            run["run_dir"],
            run["baseline_dir"],
            run["worker_dir"],
            task_succeeded=record["status"] == "completed",
            changed_paths=changed_paths,
            master_validation_passed=validation["status"] == "passed",
            benchmark=runtime_benchmark,
        )
        _write_record(run["run_dir"], record)
        lineage_error = None
        if (
            runtime_benchmark is not None
            and isinstance(record["worker_runtime"].get("parent_sha256"), str)
            and isinstance(record["worker_runtime"].get("candidate_sha256"), str)
        ):
            try:
                _append_runtime_lineage(
                    pathlib.Path(runs_root or RUNS_DIR),
                    {
                        "run_id": run["run_id"],
                        "created_at": record["finished_at"],
                        "parent_sha256": record["worker_runtime"].get("parent_sha256"),
                        "candidate_sha256": record["worker_runtime"].get("candidate_sha256"),
                        "candidate_status": record["worker_runtime"].get("candidate_status"),
                        "benchmark": runtime_benchmark,
                    },
                )
            except WorkerRunError as exc:
                lineage_error = str(exc)[:240]
                record["runtime_lineage_error"] = lineage_error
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
            "runtime_benchmark": runtime_benchmark,
            "runtime_lineage_error": lineage_error,
            "task_plan": task_plan,
            "validation": validation,
            "workspace_sync": record["workspace_sync"],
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


def _retry_eligible(result: dict) -> bool:
    if result.get("error") == "master_validation_failed":
        validation = result.get("validation")
        return not isinstance(validation, dict) or not validation.get("error")
    if result.get("error") != "worker_failed":
        return False
    run_id = result.get("run_id")
    if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
        return False
    events_path = pathlib.Path(result.get("run_dir", "")) / "events.jsonl"
    if events_path.is_symlink() or not events_path.is_file():
        return False
    try:
        if events_path.stat().st_size > MAX_EVENT_LOG_BYTES:
            return False
        events = [
            json.loads(line)
            for line in events_path.read_text(encoding="utf-8").splitlines()
        ]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    return any(
        isinstance(event, dict)
        and event.get("run_id") == run_id
        and (
            (
                event.get("type") == "tool_finished"
                and event.get("tool") == "worker_run_tests"
                and event.get("status") == "failure"
            )
            or (
                event.get("type") == "task_finished"
                and event.get("status") == "failure"
            )
        )
        for event in events
    )


def _save_retry_metadata(result: dict, retry: dict) -> None:
    run_dir_value = result.get("run_dir")
    if not isinstance(run_dir_value, str):
        return
    run_dir = pathlib.Path(run_dir_value)
    record_path = run_dir / "run.json"
    if record_path.is_symlink() or not record_path.is_file():
        return
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if isinstance(record, dict) and record.get("run_id") == result.get("run_id"):
        record["retry"] = retry
        _write_record(run_dir, record)


def run_worker_task(
    task: str,
    run_id: str | None = None,
    source_root: pathlib.Path | str | None = None,
    runs_root: pathlib.Path | str | None = None,
    source_paths: list[str] | None = None,
    timeout: float = 900,
) -> dict:
    """Run once and retry eligible code/check failures in a fresh last-known-good copy."""
    if os.environ.get("SUPERVISOR_URL"):
        return _run_supervised_worker_task(task, source_paths, timeout)
    if (
        not isinstance(timeout, (int, float))
        or isinstance(timeout, bool)
        or not 1 <= timeout <= 1800
    ):
        raise ValueError("Worker timeout is outside the configured limit")
    started = time.monotonic()
    first_budget = max(1, int(timeout / 3))
    first = _run_worker_task_once(
        task,
        run_id=run_id,
        source_root=source_root,
        runs_root=runs_root,
        source_paths=source_paths,
        timeout=first_budget,
    )
    if not _retry_eligible(first):
        first["retry"] = {
            "attempted": False,
            "reason": "failure_not_eligible" if not first.get("ok") else "not_needed",
        }
        _save_retry_metadata(first, first["retry"])
        return first
    remaining = timeout - (time.monotonic() - started)
    if remaining < 1:
        first["retry"] = {"attempted": False, "reason": "run_budget_exhausted"}
        _save_retry_metadata(first, first["retry"])
        return first

    second = _run_worker_task_once(
        task,
        source_root=source_root,
        runs_root=runs_root,
        source_paths=source_paths,
        timeout=max(1, int(remaining * 2 / 3)),
    )
    retry_outcome = "passed" if second.get("ok") else "failed"
    first_retry = {
        "attempted": True,
        "fallback_run_id": second.get("run_id"),
        "outcome": retry_outcome,
    }
    second_retry = {
        "attempted": True,
        "first_run_id": first.get("run_id"),
        "outcome": retry_outcome,
    }
    _save_retry_metadata(first, first_retry)
    _save_retry_metadata(second, second_retry)
    second["retry"] = second_retry
    second["first_attempt"] = {
        "run_id": first.get("run_id"),
        "error": first.get("error"),
        "status": first.get("status"),
    }
    return second