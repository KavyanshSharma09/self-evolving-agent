"""
Main CLI entry point for the Self-Evolving Capability-Based AI Agent.

Usage:
    python main.py                  # Interactive REPL
    python main.py "Your task..."   # Single-task mode
    python main.py --worker "..."   # Force an isolated worker run
    python main.py --worker --files=a.py,b.py "..."  # Stage selected source files
    python main.py --worker-files=a.py "..."  # Select files and force worker routing
    python main.py --observer       # Start the local run observer
    python main.py worker_runtime   # Show active worker runtime and releases
    python main.py promote_worker_runtime RUN_ID
    python main.py rollback_worker_runtime SHA256
"""

import json
import re
import shutil
import sys

from agent_loop import run_agent
from harness import (
    WORKSPACE_DIR,
    TOOLS_DIR,
    approve_tool,
    execute,
    list_available_tools,
    list_pending_tools,
)
from sandbox import is_docker_enabled, is_docker_available
import observer_server
import worker_runner
from worker_gateway import worker_mode


_WORKER_TARGET = re.compile(
    r"\b(?:agent\s+harness|harness(?:\.py)?|agent[_ -]loop(?:\.py)?|"
    r"protocol\.py|sandbox\.py|worker(?:[_ -](?:runtime|runner|gateway|search|harness))?(?:\.py)?|"
    r"observer(?:_server\.py)?|Dockerfile\.(?:worker|gateway)|"
    r"capability\s+registry|main\.py|codebase|repository|repo|"
    r"source\s+code|project\s+(?:source|code|files))\b",
    re.IGNORECASE,
)
_SOURCE_PATH = re.compile(
    r"(?<![A-Za-z0-9_.\\/:~-])"
    r"(?:[A-Za-z0-9_.-]+[\\/])*[A-Za-z0-9_.-]+"
    r"\.(?:py|toml|cfg|ini|json|ya?ml|md|txt)"
    r"(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
_WORKER_RUNTIME_TASK = re.compile(
    r"\b(?:isolated[_ -]worker|worker[_ -](?:runtime|harness))\b",
    re.IGNORECASE,
)
_WORKER_ACTION = re.compile(
    r"\b(?:add|alter|audit|change|check|create|edit|evolve|examine|fix|"
    r"implement|inspect|modify|refactor|review|test|update)\b",
    re.IGNORECASE,
)


def _print_banner() -> None:
    docker_on = is_docker_enabled()
    if docker_on:
        avail = is_docker_available()
        mode = "Docker (isolated)" if avail else "Docker (ENABLED, but daemon NOT reachable!)"
    else:
        mode = "Subprocess (workspace-confined; set USE_DOCKER=true in .env for Docker)"

    tools = list_available_tools()
    print("=" * 60)
    print(" Self-Evolving Capability-Based AI Agent")
    print(f" Sandbox : {mode}")
    print(f" Tools   : {len(tools)} learned tool(s)")
    print(f" Workspace: {WORKSPACE_DIR.resolve()}")
    print("=" * 60)
    print(
        "Commands: 'tools' | 'workspace' | 'review_tools' | 'reset_tools' | "
        "'worker <task>' | 'worker_runtime' | 'promote_worker_runtime <run-id>' | "
        "'rollback_worker_runtime <sha256>' | 'observer' | 'exit' / 'quit'"
    )
    print()


def _cmd_tools() -> None:
    tools = list_available_tools()
    if not tools:
        print("No learned tools yet. Give the agent a task to create its first tool!\n")
        return
    print(f"Learned tools ({len(tools)}):")
    for t in tools:
        print(f"  - {t['name']} (v{t.get('version', '?')}): {t.get('description', '')}")
    print()


def _cmd_workspace() -> None:
    res = execute("ws_list", {"path": ""})
    if "error" in res:
        print(f"Workspace error: {res}\n")
        return
    entries = res.get("result", [])
    if not entries:
        print("Workspace is empty.\n")
        return
    print("Workspace files:")
    for e in entries:
        print(f"  - {e}")
    print()


def _cmd_reset_tools() -> None:
    confirm = input("Delete ALL learned tools and registry? (y/N): ").strip().lower()
    if confirm != "y":
        print("Cancelled.\n")
        return
    if TOOLS_DIR.is_dir():
        for item in TOOLS_DIR.iterdir():
            if item.is_dir():
                shutil.rmtree(item)
            elif item.is_file():
                item.unlink()
    print("All learned tools cleared.\n")


def _cmd_review_tools() -> None:
    pending = list_pending_tools()
    if not pending:
        print("No capabilities are waiting for review.\n")
        return

    for candidate in pending:
        manifest = candidate["manifest"]
        name = _safe_review_text(manifest.get("name", ""))
        version = _safe_review_text(manifest.get("version", ""))
        approval = f"approve {name}@{version}"
        print(f"\nPending capability: {name} v{version}")
        print("Manifest:")
        print(json.dumps(manifest, indent=2))
        if candidate["code"]:
            print("Source code:")
            print(_safe_review_text(candidate["code"]))
        confirmation = input(
            f"Review the content above. Type '{approval}' to install, or press Enter to skip: "
        ).strip()
        if confirmation != approval:
            print("Left pending.\n")
            continue
        result = approve_tool(name, version)
        print(f"Review result: {result}\n")


def _cmd_worker_runtime() -> None:
    result = worker_runner.list_worker_runtime_releases()
    if result.get("ok") is not True:
        print(f"Worker runtime status unavailable: {result.get('detail', 'unknown error')}")
        return
    print(f"Active worker runtime SHA-256: {result['active_sha256']}")
    releases = result["releases"]
    if releases:
        print("Archived releases (use the full SHA-256 for rollback):")
        for release in releases:
            active = " (active)" if release["active"] else ""
            print(f"  {release['sha256']}{active}")
            if release.get("created_at"):
                print(f"    Created: {_safe_review_text(release['created_at'])}")
            if release.get("parent_sha256"):
                print(f"    Parent: {release['parent_sha256']}")
            if release.get("source_run_id"):
                print(f"    Source run: {_safe_review_text(release['source_run_id'])}")
            benchmark = release.get("benchmark")
            if isinstance(benchmark, dict):
                print(
                    "    Contract benchmark: "
                    f"{benchmark['candidate_score']:.0%} "
                    f"(change {benchmark['score_delta']:+.0%})"
                )
    else:
        print("No approved runtime releases have been archived.")

    lineage = worker_runner.list_worker_runtime_lineage(limit=10)
    if lineage.get("ok") is not True:
        print(f"Candidate lineage unavailable: {_safe_review_text(lineage.get('detail', 'unknown error'))}")
    elif lineage["entries"]:
        print("Recent runtime candidate lineage:")
        for entry in reversed(lineage["entries"]):
            benchmark = entry["benchmark"]
            baseline_score = benchmark.get("baseline", {}).get("score")
            candidate_score = benchmark.get("candidate", {}).get("score")
            scores = (
                f"{baseline_score:.0%} -> {candidate_score:.0%}"
                if isinstance(baseline_score, (int, float))
                and isinstance(candidate_score, (int, float))
                else benchmark.get("status", "unscored")
            )
            print(
                f"  {entry['run_id']}: {entry['candidate_status']} "
                f"({scores}); {entry['parent_sha256'][:12]} -> "
                f"{entry['candidate_sha256'][:12]}"
            )


def _cmd_promote_worker_runtime(run_id: str) -> None:
    candidate = worker_runner.inspect_worker_runtime_candidate(run_id)
    if candidate.get("ok") is not True:
        detail = candidate.get("detail", candidate.get("error", "unknown error"))
        print(f"Runtime candidate is unavailable: {_safe_review_text(detail)}")
        return
    runtime = candidate["worker_runtime"]
    print(f"Run: {_safe_review_text(run_id)}")
    print(f"Current runtime SHA-256: {runtime['active_sha256']}")
    print(f"Candidate SHA-256: {runtime['candidate_sha256']}")
    print(f"Worker tests passed: {runtime['tests_passed']}")
    print(f"Parent runtime SHA-256: {runtime['parent_sha256']}")
    benchmark = runtime["benchmark"]
    print(
        "Trusted contract benchmark: "
        f"{benchmark['candidate']['score']:.0%} "
        f"(change {benchmark['score_delta']:+.0%})"
    )
    print(f"Review the run patch in the observer: {_safe_review_text(candidate['patch_path'])}")
    approval = f"promote worker runtime {run_id}"
    confirmation = input(
        f"After reviewing the patch, type '{approval}' to activate this runtime: "
    ).strip()
    result = worker_runner.promote_worker_runtime(run_id, confirmation)
    if result.get("ok") is True:
        print(f"Runtime promoted. Active SHA-256: {result['active_sha256']}")
    else:
        print(f"Runtime was not promoted: {_safe_review_text(result.get('detail', result.get('error', 'unknown error')))}")


def _cmd_rollback_worker_runtime(version_sha256: str) -> None:
    versions = worker_runner.list_worker_runtime_releases()
    if versions.get("ok") is not True:
        print(f"Worker runtime releases unavailable: {_safe_review_text(versions.get('detail', 'unknown error'))}")
        return
    if not any(item["sha256"] == version_sha256 for item in versions["releases"]):
        print("That SHA-256 is not an available archived runtime release.")
        return
    approval = f"rollback worker runtime {version_sha256}"
    confirmation = input(
        f"Type '{approval}' to activate this archived runtime: "
    ).strip()
    result = worker_runner.rollback_worker_runtime(version_sha256, confirmation)
    if result.get("ok") is True:
        print(f"Runtime rolled back. Active SHA-256: {result['active_sha256']}")
    else:
        print(f"Runtime rollback failed: {_safe_review_text(result.get('detail', result.get('error', 'unknown error')))}")


def _safe_review_text(value) -> str:
    """Escape terminal controls and Unicode formatting characters in untrusted text."""
    safe = []
    for character in str(value):
        if character in ("\n", "\t") or character.isprintable():
            safe.append(character)
        else:
            safe.append(f"\\u{ord(character):04x}")
    return "".join(safe)


def _should_route_to_worker(task: str) -> bool:
    """Route explicit harness/tooling changes away from the trusted master."""
    return bool(_WORKER_TARGET.search(task) and _WORKER_ACTION.search(task))


def _master_fallback_tools() -> set[str]:
    """Return tools safe for the master to use if an isolated worker fails."""
    tools = {"ws_list", "ws_write", "search_capabilities"}
    if is_docker_enabled() and is_docker_available():
        tools.add("run_code")
    return tools


def _run_master_fallback(task: str) -> None:
    tools = _master_fallback_tools()
    print(
        "Using the trusted master fallback with workspace-only tools. "
        "It cannot edit the live harness or run worker code locally."
    )
    try:
        result = run_agent(task, allowed_tools=tools)
    except Exception as exc:
        print(f"Restricted master fallback failed ({type(exc).__name__}).")
        return
    print("\nMASTER FALLBACK FINAL:", result)


def _infer_worker_source_paths(task: str) -> list[str]:
    """Stage only existing, safe project files named in a worker task."""
    selected = []
    seen = set()
    candidates = [match.group(0) for match in _SOURCE_PATH.finditer(task)]
    if _WORKER_RUNTIME_TASK.search(task):
        candidates.extend(
            [
                worker_runner.WORKER_RUNTIME_PATH,
                "tests/test_worker_runtime.py",
            ]
        )
    for candidate in candidates:
        try:
            _, normalized = worker_runner._validate_source_file(
                worker_runner.PROJECT_ROOT, candidate
            )
        except ValueError:
            continue
        if normalized not in seen:
            selected.append(normalized)
            seen.add(normalized)
    return selected


def _run_worker_task(task: str, source_paths: list[str] | None = None) -> None:
    if worker_mode():
        print("Executing the task in the current isolated worker copy.")
        result = run_agent(task)
        print("\nFINAL:", result)
        return
    if not source_paths:
        source_paths = _infer_worker_source_paths(task)
    print("Running this harness-evolution task in an isolated worker copy.")
    if source_paths:
        print("Selected source files: " + ", ".join(_safe_review_text(path) for path in source_paths))
    else:
        print("No master source files selected; the worker receives only its minimal harness and task workspace.")
    try:
        result = worker_runner.run_worker_task(task, source_paths=source_paths)
    except Exception as exc:
        print(
            f"Worker could not start ({type(exc).__name__}); "
            "the worker will not be executed locally."
        )
        _run_master_fallback(task)
        return

    if not isinstance(result, dict):
        print("Worker returned an invalid result; no worker code was run locally.")
        _run_master_fallback(task)
        return

    status = result.get("status", "failed")
    print(f"Worker run status: {_safe_review_text(status)}")
    run_id = result.get("run_id")
    if isinstance(run_id, str):
        print(f"Run ID: {_safe_review_text(run_id)}")
    lineage_error = result.get("runtime_lineage_error")
    if isinstance(lineage_error, str):
        print(f"Runtime lineage warning: {_safe_review_text(lineage_error)}")
    runtime = result.get("worker_runtime")
    if isinstance(runtime, dict):
        candidate_status = runtime.get("candidate_status")
        if candidate_status == "pending_review":
            print(
                "A tested worker runtime candidate is awaiting manual review; "
                f"it is not active. Use: python main.py promote_worker_runtime {run_id}"
            )
        elif runtime.get("candidate_sha256"):
            print(
                "A worker runtime change was not eligible for promotion: "
                f"{_safe_review_text(runtime.get('reason', 'tests or task did not pass'))}"
            )
    error = result.get("error")
    if isinstance(error, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", error):
        print(f"Worker error: {error}")

    changes = result.get("file_changes", [])
    if isinstance(changes, list) and changes:
        print("Changed files:")
        for change in changes:
            if not isinstance(change, dict):
                continue
            path = change.get("path")
            change_status = change.get("status")
            if isinstance(path, str) and change_status in {"added", "modified", "deleted"}:
                print(f"  {change_status}: {_safe_review_text(path)}")

    patch_path = result.get("patch_path")
    if isinstance(patch_path, str):
        print(f"Review patch: {_safe_review_text(patch_path)}")
    print("No changes were applied to the master. Review finished runs with: python main.py --observer")
    if result.get("ok") is not True:
        print("Worker failed; retrying the task through the restricted master fallback.")
        _run_master_fallback(task)


def _run_task(
    task: str,
    force_worker: bool = False,
    source_paths: list[str] | None = None,
) -> None:
    print(f"Running agent on: {task}\n")
    if worker_mode():
        try:
            result = run_agent(task)
        except Exception as exc:
            print(f"Agent stopped ({type(exc).__name__}).")
            return
        print("\nFINAL:", result)
        return
    if force_worker or _should_route_to_worker(task):
        _run_worker_task(task, source_paths=source_paths)
        return
    result = run_agent(task)
    print("\nFINAL:", result)


def _parse_worker_request(args: list[str]) -> tuple[str, list[str]]:
    args = list(args)
    source_paths = []
    if args and args[0].startswith("--files="):
        raw_paths = args.pop(0).partition("=")[2]
        source_paths = [path.strip() for path in raw_paths.split(",") if path.strip()]
    return " ".join(args).strip(), source_paths


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "--managed":
        import supervisor

        raise SystemExit(supervisor.main(["run", *args[1:]]))
    if args == ["review_tools"]:
        _cmd_review_tools()
        return
    if args and args[0] == "worker_runtime":
        if len(args) == 1:
            _cmd_worker_runtime()
        else:
            print("Usage: python main.py worker_runtime")
        return
    if args and args[0] == "promote_worker_runtime":
        if len(args) == 2:
            _cmd_promote_worker_runtime(args[1])
        else:
            print("Usage: python main.py promote_worker_runtime RUN_ID")
        return
    if args and args[0] == "rollback_worker_runtime":
        if len(args) == 2:
            _cmd_rollback_worker_runtime(args[1])
        else:
            print("Usage: python main.py rollback_worker_runtime SHA256")
        return

    if args == ["--observer"] or args == ["observer"]:
        try:
            observer_server.serve()
        except OSError as exc:
            print(f"Observer could not start ({type(exc).__name__}).")
        return

    if args and args[0] in ("--worker", "worker"):
        task, source_paths = _parse_worker_request(args[1:])
        if not task:
            print("Provide a task after --worker and optional --files=path1,path2.")
            return
        _run_worker_task(task, source_paths=source_paths)
        return

    if args and args[0].startswith("--worker-files="):
        worker_args = ["--files=" + args[0].partition("=")[2], *args[1:]]
        task, source_paths = _parse_worker_request(worker_args)
        if not task:
            print("Provide a task after --worker-files=path1,path2.")
            return
        _run_task(task, force_worker=True, source_paths=source_paths)
        return

    # Single-task CLI mode
    if args:
        task = " ".join(args).strip()
        if task:
            _run_task(task)
            return

    # Interactive REPL mode
    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    _print_banner()

    while True:
        try:
            task = input("Task> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nGoodbye!")
            break

        if not task:
            continue

        cmd = task.lower()
        if cmd in ("exit", "quit"):
            print("Goodbye!")
            break
        elif cmd == "tools":
            _cmd_tools()
            continue
        elif cmd == "workspace":
            _cmd_workspace()
            continue
        elif cmd == "review_tools":
            _cmd_review_tools()
            continue
        elif cmd == "worker_runtime":
            _cmd_worker_runtime()
            continue
        elif cmd == "promote_worker_runtime":
            print("Usage: promote_worker_runtime <run-id>")
            continue
        elif cmd == "rollback_worker_runtime":
            print("Usage: rollback_worker_runtime <sha256>")
            continue
        elif cmd == "reset_tools":
            _cmd_reset_tools()
            continue
        elif cmd == "observer":
            try:
                observer_server.serve()
            except OSError as exc:
                print(f"Observer could not start ({type(exc).__name__}).")
            continue
        elif cmd.startswith("worker "):
            worker_args = task[len("worker "):].strip().split(maxsplit=1)
            worker_task, source_paths = _parse_worker_request(worker_args)
            if worker_task:
                _run_worker_task(worker_task, source_paths=source_paths)
            else:
                print("Provide a task after worker and optional --files=path1,path2.")
            continue
        elif cmd.startswith("promote_worker_runtime "):
            command = cmd.split(maxsplit=1)
            _cmd_promote_worker_runtime(command[1])
            continue
        elif cmd.startswith("rollback_worker_runtime "):
            command = cmd.split(maxsplit=1)
            _cmd_rollback_worker_runtime(command[1])
            continue

        _run_task(task)
        print()


if __name__ == "__main__":
    main()
