import shutil
import sys
import textwrap

from dotenv import load_dotenv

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
