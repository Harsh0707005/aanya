"""`aanya-chat` — a long-running INTERACTIVE text session in manager mode.

This is the text twin of the voice loop: you type requests, aanya dispatches
the heavy ones as background tasks and stays responsive, and completed/failed
task announcements print as they happen. Because the manager + task logic is
identical to voice, this is where it gets tested — if it works here it works
in voice.

The original one-shot `aanya "<query>"` CLI is untouched and separate.
"""

import sys

from dotenv import load_dotenv

from .core import run
from .manager import format_announcement
from .tasks import runner


def _announce(kind, task) -> None:
    text = format_announcement(kind, task)
    if text:
        # \r clears the current prompt line so the announcement is readable,
        # then we let the user keep typing.
        print(f"\n🔔 {text}", flush=True)


def main() -> None:
    load_dotenv()
    runner.set_event_sink(_announce)
    print("aanya — interactive manager mode. Type a request; 'exit' or Ctrl-C to quit.")
    while True:
        try:
            line = input("\nyou> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if line.lower() in ("exit", "quit"):
            break
        try:
            answer = run(line, manager=True)
        except Exception as exc:
            print(f"error: {exc}", file=sys.stderr)
            continue
        print(f"aanya> {answer}")


if __name__ == "__main__":
    main()
