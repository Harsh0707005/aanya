import sys

from dotenv import load_dotenv

from .core import run


def main() -> None:
    load_dotenv()

    if len(sys.argv) < 2:
        print('usage: orchestrator "<query>"', file=sys.stderr)
        sys.exit(1)

    query = " ".join(sys.argv[1:])

    try:
        print(run(query))
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
