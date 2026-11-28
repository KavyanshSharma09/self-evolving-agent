import json
from response import ask
from protocol import parser, build_system_prompt
from harness import execute, list_available_tools, load_registry, save_registry, _migrate_flat_tools

max_step = 7


def _ensure_migrated():
    """Run one-time migration of flat tools to versioned layout."""
    registry = load_registry()
    registry = _migrate_flat_tools(registry)
    save_registry(registry)


def run_agent(task: str) -> str:
    _ensure_migrated()
    history = [{"role": "user", "content": task}]
    searched_capabilities = False

    for s in range(max_step):
        # Refresh available tools on every turn so registry changes are visible
        available = list_available_tools()
        system = build_system_prompt(available)
        print("Thinking...", flush=True)
        reply = ask(history, system=system)
        history.append({"role": "assistant", "content": reply})

        try:
            action = parser(reply)
        except ValueError as e:
            history.append({"role": "user", "content": f"invalid reply: {e}. Reply with exactly one JSON object."})
            continue

        if action.get("progress"):
            print(f"Progress: {action['progress']}", flush=True)

        if "final" in action:
            return action["final"]

        name, args = action["tool"], action["args"]
        print("Working...", flush=True)
        if name != "search_capabilities" and not searched_capabilities:
            result = {
                "error": "search_first",
                "detail": "Search installed capabilities before using tools or creating a capability.",
            }
        else:
            result = execute(name, args)
            if name == "search_capabilities" and "error" not in result:
                searched_capabilities = True
        result_str = json.dumps(result)
        history.append({"role": "user", "content": f"tool result: {result_str}"})

    return "stopped: reached max steps"


if __name__ == "__main__":
    print("FINAL:", run_agent("What is 2 + 3? Then multiply that result by 4."))
