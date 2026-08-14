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

from . import remote_client, ui
from .core import run
from .tasks import runner


def _announce(kind, task, detail: str = "") -> None:
    # Colored, grouped banner (started/done/failed/slow/cancelled) with the
    # result/error, printed inline so you see what each task did — the same
    # rendering the voice terminal uses. 'tool_failed' is already shown inline
    # by core._status_failed as it happens, so skip a redundant banner for it.
    if kind == "tool_failed":
        return
    ui.print_task_event(kind, task, stream=sys.stdout)


def main() -> None:
    load_dotenv()
    runner.set_event_sink(_announce)
    # Fire due scheduled tasks while this session is up (safe alongside the
    # standalone daemon; the store claims each job exactly once).
    from .schedules import runner as sched_runner

    server_mode = remote_client.is_server_mode()
    if not server_mode:
        sched_runner.start_background()
    banner = "aanya — interactive manager mode. Type a request; 'exit' or Ctrl-C to quit."
    if server_mode:
        banner += " (remote)"
    print(banner)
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
            answer = remote_client.ask(line) if server_mode else run(line, manager=True)
        except Exception as exc:
            print(f"error: {exc}", file=sys.stderr)
            continue
        print(f"aanya> {answer}")


if __name__ == "__main__":
    main()
