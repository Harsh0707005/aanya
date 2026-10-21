"""`aanya-admin` — maintenance commands only. There is no chat here: talking
to aanya happens in the desktop app (or WhatsApp / voice).

    aanya-admin sync [--pull|--push|--full]   sync long-term state with aanya-server
    aanya-admin webhook-register [--url ...]  register/update the GitHub auto-deploy webhook
    aanya-admin forget-everything [-y]        delete all saved chat history and memories
"""

import sys

from dotenv import load_dotenv

_USAGE = __doc__.split("\n\n", 1)[1].rstrip()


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
    cmd, args = (sys.argv[1], sys.argv[2:]) if len(sys.argv) >= 2 else ("", [])

    if cmd == "sync":
        from .state_sync import main as _sync

        _sync(args)
    elif cmd == "webhook-register":
        from .webhook_register import main as _wr

        _wr(args)
    elif cmd in ("forget-everything", "--forget-everything", "--forget"):
        _forget_everything(any(a in ("-y", "--yes") for a in args))
    else:
        print(f"usage:\n{_USAGE}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
