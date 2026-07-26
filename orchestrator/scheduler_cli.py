"""`aanya-scheduler` — the standalone scheduler daemon.

Run this (e.g. at login via launchd, or just in a spare terminal) so scheduled
tasks fire even when aanya-voice / aanya-chat aren't open. It's safe to run
alongside them — the store's SKIP LOCKED claim guarantees a job fires once.
"""

from dotenv import load_dotenv

from .schedules import runner


def main() -> None:
    load_dotenv()
    runner.run_forever()


if __name__ == "__main__":
    main()
