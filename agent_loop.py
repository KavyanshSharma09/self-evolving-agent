import json
import sys
import time
from response import ask, DEFAULT_MODEL_REQUEST_TIMEOUT_SECONDS
from protocol import parser, build_system_prompt, build_worker_system_prompt
from harness import execute, list_available_tools, load_registry, save_registry, _migrate_flat_tools
from worker_gateway import emit_worker_event, worker_mode

STEPS_PER_BATCH = 10
MAX_MODEL_STEPS = 50
MAX_AGENT_RUNTIME_SECONDS = 900


def _continue_after_step_batch() -> bool:
    """Ask before another batch when interactive; otherwise avoid blocking the run."""
    if not getattr(sys.stdin, "isatty", lambda: False)():
        print("Continuing automatically because this run has no interactive input.", flush=True)
        return True
    try:
        answer = input(f"Continue for another {STEPS_PER_BATCH} model steps? [Y/n] ")
    except EOFError:
        print("Continuing automatically because interactive input is unavailable.", flush=True)
        return True
    return answer.strip().lower() not in {"n", "no"}


def _ensure_migrated():
    """Run one-time migration of flat tools to versioned layout."""
    registry = load_registry()
    registry = _migrate_flat_tools(registry)
    save_registry(registry)


def run_agent(task: str, *, allowed_tools: set[str] | None = None) -> str:
    restricted = allowed_tools is not None
    allowed_tools = frozenset(allowed_tools) if restricted else None
    is_worker = worker_mode() and not restricted
    if not restricted:
        _ensure_migrated()
    if is_worker:
        emit_worker_event("run_started", "Worker task started.", status="running")
    history = [{"role": "user", "content": task}]
    searched_capabilities = False
    steps_in_batch = 0
    total_steps = 0
    started_at = time.monotonic()

    while True:
        remaining_runtime = MAX_AGENT_RUNTIME_SECONDS - (
            time.monotonic() - started_at
        )
        if remaining_runtime <= 0:
            message = f"Agent stopped after reaching its {MAX_AGENT_RUNTIME_SECONDS}-second runtime limit"
            if is_worker:
                emit_worker_event("error", message, status="failure")
            raise RuntimeError(message)
        # Refresh available tools on every turn so registry changes are visible
        available = list_available_tools()
        if allowed_tools is not None:
            available = [tool for tool in available if tool.get("name") in allowed_tools]
        system = (
            build_worker_system_prompt(available)
            if is_worker
            else build_system_prompt(available)
        )
        if restricted:
            system += """

RESTRICTED MASTER FALLBACK
This run may only use the listed workspace-scoped tools. Do not attempt to edit or
read the live project, harness, registry, or installed capabilities. If the task
requires those changes, explain that the isolated worker is unavailable. Do not
claim to have changed files outside the workspace.
"""
        request_timeout = min(
            DEFAULT_MODEL_REQUEST_TIMEOUT_SECONDS, remaining_runtime
        )
        print(
            f"Thinking... waiting for model response (up to {request_timeout:g}s).",
            flush=True,
        )
        try:
            reply = ask(history, system=system, timeout=request_timeout)
        except Exception as exc:
            if is_worker:
                emit_worker_event(
                    "error",
                    f"Model request failed ({type(exc).__name__}).",
                    status="failure",
                )
            raise RuntimeError(
                f"Model request failed ({type(exc).__name__})"
            ) from exc
        steps_in_batch += 1
        total_steps += 1
        history.append({"role": "assistant", "content": reply})

        try:
            action = parser(reply)
        except ValueError as e:
            if is_worker:
                emit_worker_event("error", "The model returned an invalid response.", status="failure")
            if total_steps >= MAX_MODEL_STEPS:
                message = f"Agent stopped after reaching its {MAX_MODEL_STEPS}-step limit"
                if is_worker:
                    emit_worker_event("error", message, status="failure")
                raise RuntimeError(message)
            history.append({"role": "user", "content": f"invalid reply: {e}. Reply with exactly one JSON object."})
            if steps_in_batch >= STEPS_PER_BATCH:
                if not _continue_after_step_batch():
                    return f"stopped after {total_steps} model steps at user request"
                steps_in_batch = 0
            continue

        if action.get("progress"):
            print(f"Progress: {action['progress']}", flush=True)
            if is_worker:
                emit_worker_event("progress", action["progress"])

        if "final" in action:
            if is_worker:
                emit_worker_event("task_finished", "Worker task completed.", status="success")
            return action["final"]

        if total_steps >= MAX_MODEL_STEPS:
            message = f"Agent stopped after reaching its {MAX_MODEL_STEPS}-step limit"
            if is_worker:
                emit_worker_event("error", message, status="failure")
            raise RuntimeError(message)

        name, args = action["tool"], action["args"]
        print("Working...", flush=True)
        if is_worker:
            emit_worker_event("tool_started", f"Invoking {name}.", tool=name, status="running")
        if allowed_tools is not None and (
            not isinstance(name, str) or name not in allowed_tools
        ):
            result = {
                "error": "tool_not_allowed",
                "detail": "This restricted fallback only permits its listed workspace tools.",
            }
        elif name != "search_capabilities" and not searched_capabilities:
            result = {
                "error": "search_first",
                "detail": "Search installed capabilities before using tools or creating a capability.",
            }
        else:
            result = execute(name, args)
            if name == "search_capabilities" and "error" not in result:
                searched_capabilities = True
        if is_worker:
            failed = "error" in result or result.get("ok") is False
            emit_worker_event(
                "tool_finished",
                f"Tool {name} {'failed' if failed else 'completed'}.",
                tool=name,
                status="failure" if failed else "success",
            )
            if name == "submit_tool":
                accepted = result.get("status") == "pending_review" or result.get("ok") is True
                emit_worker_event(
                    "validation",
                    "Capability submission passed validation." if accepted else "Capability submission was rejected.",
                    tool=name,
                    status="pending_review" if accepted else "failure",
                )
        result_str = json.dumps(result)
        history.append({"role": "user", "content": f"tool result: {result_str}"})
        if steps_in_batch >= STEPS_PER_BATCH:
            if not _continue_after_step_batch():
                return f"stopped after {total_steps} model steps at user request"
            steps_in_batch = 0


if __name__ == "__main__":
    print("FINAL:", run_agent("What is 2 + 3? Then multiply that result by 4."))
