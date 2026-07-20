import sys

from dotenv import load_dotenv

from .core import run

_BOLD_GREEN = "\033[1;32m"
_GREEN = "\033[32m"
_BOLD_WHITE = "\033[1;97m"
_RESET = "\033[0m"

_RULE_WIDTH = 12


def _print_answer(answer: str) -> None:
    if not sys.stdout.isatty():
        print()
        print(answer)
        return

    top = f"{_BOLD_GREEN}┏━ ANSWER {'━' * _RULE_WIDTH}{_RESET}"
    bottom = f"{_BOLD_GREEN}┗{'━' * (_RULE_WIDTH + 10)}{_RESET}"

    print(f"\n{top}")
    print(f"{_GREEN}┃{_RESET}")
    for line in answer.splitlines() or [""]:
        print(f"{_GREEN}┃{_RESET}  {_BOLD_WHITE}{line}{_RESET}")
    print(f"{_GREEN}┃{_RESET}")
    print(f"{bottom}\n")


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
