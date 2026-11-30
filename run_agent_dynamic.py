import sys
from agent_loop import run_agent


def read_task() -> str:
    """Read a multi-line task from stdin. Blank line sends, 'exit' quits."""
    print("Task (blank line to send, 'exit' to quit):")
    lines = []
    while True:
        try:
            line = input("> ")
        except (EOFError, KeyboardInterrupt):
            print("\nExiting.")
            raise SystemExit
        if line.strip().lower() == "exit":
            raise SystemExit
        if not line.strip():
            break
        lines.append(line)
    return " ".join(lines)


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if args:
        task = " ".join(args).strip()
        if task:
            print(f"Running agent on: {task}\n")
            result = run_agent(task)
            print("\nFINAL:", result)
            return

    # Preserve learned tools across runs so the agent can reuse & evolve them
    print("Enter a task description (or type 'exit' / 'quit' to stop).")
    while True:
        try:
            task = read_task().strip()
        except SystemExit:
            break
        if not task:
            continue
        if task.lower() in {"exit", "quit"}:
            print("Goodbye!")
            break
        print(f"\nRunning agent on: {task}\n")
        result = run_agent(task)
        print("\nFINAL:", result)


if __name__ == "__main__":
    main()
