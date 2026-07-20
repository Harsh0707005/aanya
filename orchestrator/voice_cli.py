from dotenv import load_dotenv

from .voice.loop import run_forever


def main() -> None:
    load_dotenv()
    run_forever()


if __name__ == "__main__":
    main()
