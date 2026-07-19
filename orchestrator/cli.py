import sys

from dotenv import load_dotenv

from .core import run

_BOLD_GREEN = "\033[1;32m"
_RESET = "\033[0m"


def _print_answer(answer: str) -> None:
    if sys.stdout.isatty():
        print(f"\n{_BOLD_GREEN}── answer ──{_RESET}")
    else:
        print()
    print(answer)


def main() -> None:
    load_dotenv()

    if len(sys.argv) < 2:
        print('usage: aanya "<query>"', file=sys.stderr)
        sys.exit(1)

    query = " ".join(sys.argv[1:])

    try:
        answer = run(query)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)

    _print_answer(answer)


if __name__ == "__main__":
    main()
