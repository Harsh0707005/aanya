import shutil
import sys
import textwrap

from dotenv import load_dotenv

from . import remote_client
from .core import run

_BOLD_GREEN = "\033[1;32m"
_GREEN = "\033[32m"
_BOLD_WHITE = "\033[1;97m"
_RESET = "\033[0m"

_RULE_WIDTH = 12
_BAR_WIDTH = 3  # visible width of "┃  " (bar + two spaces of indent)


def _print_answer(answer: str) -> None:
    if not sys.stdout.isatty():
        print()
        print(answer)
        return

    top = f"{_BOLD_GREEN}┏━ ANSWER {'━' * _RULE_WIDTH}{_RESET}"
    bottom = f"{_BOLD_GREEN}┗{'━' * (_RULE_WIDTH + 10)}{_RESET}"

    # Manually wrap to the terminal width so the terminal never soft-wraps a
    # line on its own — a terminal-wrapped continuation line has no way to
    # know about our "┃  " prefix, so it lands at column 0 with no indent.
    term_width = shutil.get_terminal_size(fallback=(80, 24)).columns
    wrap_width = max(20, term_width - _BAR_WIDTH)

    print(f"\n{top}")
    print(f"{_GREEN}┃{_RESET}")
    for line in answer.splitlines() or [""]:
        for sub in textwrap.wrap(line, width=wrap_width) or [""]:
            print(f"{_GREEN}┃{_RESET}  {_BOLD_WHITE}{sub}{_RESET}")
    print(f"{_GREEN}┃{_RESET}")
    print(f"{bottom}\n")


def _forget_everything(skip_confirm: bool) -> None:
    from .memory.store import clear_all, counts

    preview = counts()
    if preview is None:
        print("error: could not connect to the database (check DATABASE_URL).", file=sys.stderr)
        sys.exit(1)
    exchange_count, memory_count = preview

    if exchange_count == 0 and memory_count == 0:
        print("Nothing to delete — no saved chat history or memories.")
        return

    if not skip_confirm:
        prompt = (
            f"This will permanently delete {exchange_count} exchange(s) and "
            f"{memory_count} memor{'y' if memory_count == 1 else 'ies'}. Type 'yes' to confirm: "
        )
        try:
            answer = input(prompt)
        except EOFError:
            answer = ""
        if answer.strip().lower() != "yes":
            print("Cancelled — nothing was deleted.")
            return

    result = clear_all()
    if result is None:
        print("error: could not connect to the database (check DATABASE_URL).", file=sys.stderr)
        sys.exit(1)
    deleted_exchanges, deleted_memories = result
    print(
        f"Deleted {deleted_exchanges} exchange(s) and {deleted_memories} "
        f"memor{'y' if deleted_memories == 1 else 'ies'}."
    )


def main() -> None:
    load_dotenv()

    if len(sys.argv) >= 2 and sys.argv[1] == "webhook-register":
        from .webhook_register import main as _wr

        _wr(sys.argv[2:])
        return

    if len(sys.argv) >= 2 and sys.argv[1] == "sync":
        from .state_sync import main as _sync

        _sync(sys.argv[2:])
        return

    if len(sys.argv) >= 2 and sys.argv[1] in ("--forget-everything", "--forget"):
        skip_confirm = any(a in ("-y", "--yes") for a in sys.argv[2:])
        _forget_everything(skip_confirm)
        return

    if len(sys.argv) < 2:
        print('usage: aanya "<query>"', file=sys.stderr)
        print('       aanya sync [--pull|--push|--full]  (sync long-term state with aanya-server)', file=sys.stderr)
        print('       aanya webhook-register [--url ...]  (register/update GitHub auto-deploy webhook)', file=sys.stderr)
        print('       aanya --forget-everything [-y]   (delete all saved chat history and memories)', file=sys.stderr)
        sys.exit(1)

    query = " ".join(sys.argv[1:])

    # Local mode: best-effort pull at session start so this brain sees what the
    # server learned while we were in server mode. Never raises / never blocks
    # the answer on failure (AANYA_SYNC=0 disables).
    if not remote_client.is_server_mode():
        try:
            from .state_sync import maybe_sync

            maybe_sync("pull")
        except Exception:
            pass

    try:
        answer = remote_client.ask(query) if remote_client.is_server_mode() else run(query)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)

    _print_answer(answer)

    # Local mode: best-effort push after the answer so the server picks up what
    # just happened here. Background / silent on failure.
    if not remote_client.is_server_mode():
        try:
            from .state_sync import maybe_sync_background

            maybe_sync_background("push")
        except Exception:
            pass


if __name__ == "__main__":
    main()
