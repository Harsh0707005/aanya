"""Keep the watcher daemon running while there is something to watch.

The daemon used to start only when aanya was asked to create or change a
watcher, so after the Mac restarted, every watcher marked "running" stayed
stopped until someone touched one. The brain now checks at startup and every
minute: watchers marked running and no daemon answering means it starts the
daemon, which resumes them itself (daemon startup -> manager.resume_all()).

No watchers, no daemon: nothing is started for an empty list.
AANYA_WATCHER_KEEPER=0 turns this off.
"""

from __future__ import annotations

import os
import sys
import threading
import time

CHECK_EVERY = 60.0


def _enabled() -> bool:
    return os.environ.get("AANYA_WATCHER_KEEPER", "").strip().lower() not in {"0", "false", "no", "off"}


def check_once() -> str:
    """One pass: 'idle' (nothing to watch), 'alive', 'started', or an error string."""
    from ..tools import watchers as watcher_tool
    from . import store

    if not store.list_running():
        return "idle"
    if watcher_tool._daemon_alive():
        return "alive"
    problem = watcher_tool._start_daemon()
    if problem:
        print(f"[watchers] keeper could not start the daemon: {problem}", file=sys.stderr, flush=True)
        return problem
    print("[watchers] keeper started the watcher daemon (watchers were marked running)", file=sys.stderr, flush=True)
    return "started"


def _loop() -> None:
    while True:
        try:
            check_once()
        except Exception as exc:  # never let the keeper take the server down
            print(f"[watchers] keeper check failed: {exc}", file=sys.stderr, flush=True)
        time.sleep(CHECK_EVERY)


def start_background() -> None:
    if not _enabled():
        return
    threading.Thread(target=_loop, daemon=True, name="aanya-watcher-keeper").start()
