import json
from response import ask
from protocol import parser, build_system_prompt, build_worker_system_prompt
from harness import execute, list_available_tools, load_registry, save_registry, _migrate_flat_tools
from worker_gateway import emit_worker_event, worker_mode

max_step = 7


def _ensure_migrated():
    """Run one-time migration of flat tools to versioned layout."""
    registry = load_registry()
    registry = _migrate_flat_tools(registry)
    save_registry(registry)


def run_agent(task: str) -> str:
    _ensure_migrated()
    if worker_mode():
        emit_worker_event("run_started", "Worker task started.", status="running")
    history = [{"role": "user", "content": task}]
    searched_capabilities = False

    for s in range(max_step):
        # Refresh available tools on every turn so registry changes are visible
        available = list_available_tools()
        system = (
            build_worker_system_prompt(available)
            if worker_mode()
            else build_system_prompt(available)
        )
        print("Thinking...", flush=True)
        reply = ask(history, system=system)
        history.append({"role": "assistant", "content": reply})

        try:
            action = parser(reply)
        except ValueError as e:
            if worker_mode():
                emit_worker_event("error", "The model returned an invalid response.", status="failure")
            history.append({"role": "user", "content": f"invalid reply: {e}. Reply with exactly one JSON object."})
            continue

        if action.get("progress"):
            print(f"Progress: {action['progress']}", flush=True)
            if worker_mode():
                emit_worker_event("progress", action["progress"])

        if "final" in action:
            if worker_mode():
                emit_worker_event("task_finished", "Worker task completed.", status="success")
            return action["final"]

        name, args = action["tool"], action["args"]
        print("Working...", flush=True)
        if worker_mode():
            emit_worker_event("tool_started", f"Invoking {name}.", tool=name, status="running")
        if name != "search_capabilities" and not searched_capabilities:
            result = {
                "error": "search_first",
                "detail": "Search installed capabilities before using tools or creating a capability.",
            }
        else:
            result = execute(name, args)
            if name == "search_capabilities" and "error" not in result:
                searched_capabilities = True
        if worker_mode():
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

    if worker_mode():
        emit_worker_event("error", "Worker reached the model step limit.", status="failure")
    return "stopped: reached max steps"


if __name__ == "__main__":
    print("FINAL:", run_agent("What is 2 + 3? Then multiply that result by 4."))
