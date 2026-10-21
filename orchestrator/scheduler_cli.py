"""`aanya-scheduler` — the standalone scheduler daemon.

Run this (e.g. at login via launchd, or just in a spare terminal) so scheduled
tasks fire even when the desktop app and aanya-voice aren't open. It's safe to run
alongside them — the store's SKIP LOCKED claim guarantees a job fires once.
"""

from dotenv import load_dotenv

from .schedules import runner
from .tasks import runner as task_runner


def main() -> None:
    load_dotenv()
    # Scheduled jobs run as background workers; in this standalone daemon (no
    # voice/chat UI listening) surface their results as macOS notifications.
    task_runner.set_event_sink(runner.notification_sink)
    runner.run_forever()


if __name__ == "__main__":
    main()
