"""
Main CLI entry point for the Self-Evolving Capability-Based AI Agent.

Usage:
    python main.py                  # Interactive REPL
    python main.py "Your task..."   # Single-task mode
    python main.py --worker "..."   # Force an isolated worker run
    python main.py --worker --files=a.py,b.py "..."  # Stage selected source files
    python main.py --worker-files=a.py "..."  # Select files and force worker routing
    python main.py --observer       # Start the local run observer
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
    r"protocol\.py|sandbox\.py|worker[_ -](?:runtime|runner|gateway)(?:\.py)?|"
    r"observer(?:_server\.py)?|Dockerfile\.(?:worker|gateway)|"
    r"capability\s+registry|main\.py|codebase|repository|repo|"
    r"source\s+code|project\s+(?:source|code|files))\b",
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
    print("Commands: 'tools' | 'workspace' | 'review_tools' | 'reset_tools' | 'worker <task>' | 'observer' | 'exit' / 'quit'")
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


def _run_worker_task(task: str, source_paths: list[str] | None = None) -> None:
    if worker_mode():
        print("Executing the task in the current isolated worker copy.")
        result = run_agent(task)
        print("\nFINAL:", result)
        return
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
        result = run_agent(task)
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
    if args == ["review_tools"]:
        _cmd_review_tools()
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

        _run_task(task)
        print()


if __name__ == "__main__":
    main()
