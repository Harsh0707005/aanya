"""The Watcher plugin contract + type registry.

Mirrors orchestrator/tools/__init__.py's own auto-discovery pattern on
purpose (same skip rules, same "one bad plugin doesn't take down the
others" isolation) so a brand-new watcher source is added by dropping one
file into orchestrator/watchers/sources/ — nothing here or in the daemon
needs to change. That's the whole point: Gmail and X DMs are the first two
sources, not the only two "watch this website for me" / "tell me when this
element appears" work by writing a new BaseWatcher subclass and registering
it with @register_watcher_type, same as everything else.
"""

from __future__ import annotations

import importlib
import pkgutil
import sys
import threading
from abc import ABC, abstractmethod
from typing import Callable

_TYPES: dict[str, "type[BaseWatcher]"] = {}


def register_watcher_type(name: str):
    """Class decorator — registers a BaseWatcher subclass under `name`."""

    def deco(cls: "type[BaseWatcher]") -> "type[BaseWatcher]":
        cls.type_name = name
        _TYPES[name] = cls
        return cls

    return deco


def get_watcher_type(name: str) -> "type[BaseWatcher] | None":
    return _TYPES.get(name)


def all_watcher_types() -> dict[str, "type[BaseWatcher]"]:
    return dict(_TYPES)


def load_watcher_sources() -> list[str]:
    """Import every plugin module under orchestrator/watchers/sources/ so its
    @register_watcher_type decorator runs. Safe to call more than once (a
    module already imported is a no-op). Same isolation as tools/__init__.py:
    a broken source module is skipped with a stderr warning rather than
    taking the whole daemon down."""
    from . import sources as sources_pkg

    before = set(_TYPES)
    for modinfo in pkgutil.iter_modules(sources_pkg.__path__):
        if modinfo.ispkg:
            continue
        name = modinfo.name
        if name.startswith(("_", "test_")):
            continue
        qualified = f"{sources_pkg.__name__}.{name}"
        if qualified in sys.modules:
            continue
        try:
            importlib.import_module(qualified)
        except Exception as exc:  # noqa: BLE001 — one bad plugin must not break the rest
            print(f"[watchers] warning: failed to load watcher source '{name}': {exc}", file=sys.stderr)
    return sorted(set(_TYPES) - before)


class BaseWatcher(ABC):
    """One running watcher instance. Subclasses implement `_run()` — a loop
    that blocks/waits however is natural for that source (a push connection,
    a browser poll, an HTTP poll) and calls `self.emit(payload)` whenever a
    real event happens, until `self._stop_event` is set.

    `type_name` is set by @register_watcher_type. `config_schema` is a JSON
    Schema fragment ({"type": "object", "properties": {...}, "required":
    [...]}) describing what a config dict for this type needs — used both to
    tell the calling LLM what to pass (surfaced via GET /types) and, via
    `validate_config`, to reject a bad config before ever starting a thread.
    """

    type_name: str = ""
    description: str = ""
    config_schema: dict = {"type": "object", "properties": {}, "required": []}

    def __init__(self, watcher_id: int, name: str, config: dict, instructions: str, emit: Callable[[dict], None]):
        self.watcher_id = watcher_id
        self.name = name
        self.config = dict(config or {})
        self.instructions = instructions or ""
        self._emit_fn = emit
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_error: str | None = None

    # ------------------------------------------------------------ lifecycle

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_safe, name=f"watcher-{self.type_name}-{self.watcher_id}", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def is_alive(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive())

    def _run_safe(self) -> None:
        try:
            self._run()
        except Exception as exc:  # noqa: BLE001 — a crashed watcher must not crash the daemon
            self._last_error = str(exc)
            print(f"[watchers] {self.type_name}#{self.watcher_id} ('{self.name}') crashed: {exc}", file=sys.stderr)

    @abstractmethod
    def _run(self) -> None:
        """Runs on a dedicated thread until self._stop_event is set."""

    def emit(self, payload: dict) -> None:
        self._emit_fn(payload)

    @property
    def last_error(self) -> str | None:
        return self._last_error

    # -------------------------------------------------------------- config

    @classmethod
    def normalize_config(cls, config: dict) -> dict:
        """Optional hook: rewrite/fill in config before validation (e.g. a
        named preset expanding to concrete fields). Identity by default."""
        return dict(config or {})

    @classmethod
    def validate_config(cls, config: dict) -> "str | None":
        """Returns an error message, or None if the config is usable. Default
        implementation just checks the schema's `required` list is present
        and non-empty; a source with more specific rules overrides this."""
        required = cls.config_schema.get("required") or []
        missing = [k for k in required if config.get(k) in (None, "")]
        if missing:
            return f"missing required config field(s): {', '.join(missing)}"
        return None

    @classmethod
    def preflight(cls, config: dict) -> "str | None":
        """Optional hook run once, synchronously, before a watcher is first
        started — for anything that needs an interactive step (e.g. Gmail's
        one-time IMAP-scope sign-in). Returns an error message to abort
        creation, or None to proceed. Default: nothing to do."""
        return None
