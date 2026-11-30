"""Start a simple interactive chat with the configured model."""

from response import ask


def main() -> None:
    messages = []
    print("Chat started. Type 'exit' or 'quit' to stop.")

    while True:
        try:
            text = input("You: ").strip()
        except EOFError:
            print()
            break

        if text.lower() in {"exit", "quit"}:
            break
        if not text:
            continue

        messages.append({"role": "user", "content": text})
        try:
            reply = ask(messages)
        except Exception as exc:
            messages.pop()
            print(f"Request failed: {exc}")
            continue

        messages.append({"role": "assistant", "content": reply})
        print(f"Assistant: {reply}")


if __name__ == "__main__":
    main()