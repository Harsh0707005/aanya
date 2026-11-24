"""In-memory registry of devices currently reachable from aanya-server.

Lives only in the aanya-server process. Devices register while a local thin
client / desktop app is connected — either via the legacy reverse-SSH bridge
(``transport="ssh"``) or the app-native outbound WebSocket link
(``transport="ws"``; see ``device_link.py``). Entries expire after a short
quiet window so a client that crashed (or exited without unregistering)
stops looking "live" within about a minute. No persistence — a server
restart means no devices until a client reconnects, which is the intended
security property.

**Per-user ownership (fail closed).** Devices are keyed by
``(user_id, device_id)`` — never by device_id alone. Two users may register
the same device_id string without colliding, and NO method may ever return
or mutate another user's device. This is the same class of bug that was
found (and fixed) for /sync, /schedules and /conversations: an earlier
version of this registry was a single global pool, so any authenticated
caller could have listed or run shell commands on another user's Mac.
Every public method takes ``user_id`` as its FIRST positional argument
precisely so that cannot happen again by accident.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

# A client heartbeats every ~20s; 60s of silence means it's gone.
_EXPIRE_AFTER_SECONDS = 60.0


@dataclass
class DeviceInfo:
    device_id: str
    bridge_port: int
    name: str
    user_id: str
    bridge_secret: str = ""
    platform: str = ""
    # "ssh" = legacy reverse-tunnel HTTP bridge; "ws" = app-native link.
    transport: str = "ssh"
    # Tool names this device can carry over its transport. Empty for legacy
    # ssh devices (they fall back to Tool.bridgeable). Non-empty for ws
    # devices that advertise capabilities in their hello frame.
    capabilities: tuple[str, ...] = field(default_factory=tuple)
    # What the app said about itself in its hello frame (ws devices only):
    # the desktop app's version, the OS release and the CPU architecture.
    # Shown to admins; never used for routing.
    version: str = ""
    os_version: str = ""
    arch: str = ""
    # "computer" = a person's own machine running the desktop app;
    # "server" = a machine running aanya's agent (device_enroll.py). A server
    # is only ever used when it is named, never as the default device.
    kind: str = "computer"
    registered_at: float = 0.0  # time.monotonic()
    last_seen: float = 0.0  # time.monotonic()


class DeviceRegistry:
    def __init__(self, expire_after: float = _EXPIRE_AFTER_SECONDS) -> None:
        self._expire_after = expire_after
        self._lock = threading.Lock()
        # Keyed by (user_id, device_id) — see module docstring.
        self._devices: dict[tuple[str, str], DeviceInfo] = {}

    def register(
        self,
        user_id: str,
        device_id: str,
        bridge_port: int = 0,
        name: str = "",
        bridge_secret: str = "",
        platform: str = "",
        *,
        transport: str = "ssh",
        capabilities: tuple[str, ...] | list[str] = (),
        version: str = "",
        os_version: str = "",
        arch: str = "",
        kind: str = "computer",
    ) -> DeviceInfo:
        """Register (or replace) a live device for this user.

        Positional signature is unchanged for existing callers/tests:
        ``register(user_id, device_id, bridge_port, name=…, platform=…)``.
        ``transport`` / ``capabilities`` are keyword-only so a positional
        ``bridge_secret`` can't be misread as a transport string.

        For ``transport="ws"`` the bridge port is unused (stored as 0).
        For ``transport="ssh"`` the port must be in 1..65535 (same
        ValueError behaviour as before).
        """
        user_id = (user_id or "").strip()
        if not user_id:
            raise ValueError("user_id is required")
        device_id = (device_id or "").strip()
        if not device_id:
            raise ValueError("device_id is required")
        transport = (transport or "ssh").strip().lower() or "ssh"
        if transport not in {"ssh", "ws"}:
            raise ValueError("transport must be 'ssh' or 'ws'")
        try:
            port = int(bridge_port) if bridge_port is not None else 0
        except (TypeError, ValueError) as exc:
            raise ValueError("bridge_port must be an integer") from exc
        if transport == "ws":
            # App link — no reverse-forward port. Always store 0 so
            # port_conflicts() can ignore these cleanly.
            port = 0
        else:
            if not (1 <= port <= 65535):
                raise ValueError("bridge_port must be between 1 and 65535")
        name = (name or device_id).strip() or device_id
        caps: tuple[str, ...] = tuple(
            str(c).strip()
            for c in (capabilities or ())
            if str(c).strip()
        )
        now = time.monotonic()
        info = DeviceInfo(
            device_id=device_id,
            bridge_port=port,
            name=name,
            user_id=user_id,
            bridge_secret=(bridge_secret or "").strip(),
            platform=(platform or "").strip(),
            transport=transport,
            capabilities=caps,
            version=(version or "").strip()[:40],
            os_version=(os_version or "").strip()[:80],
            arch=(arch or "").strip()[:20],
            kind="server" if (kind or "").strip().lower() == "server" else "computer",
            registered_at=now,
            last_seen=now,
        )
        with self._lock:
            self._devices[(user_id, device_id)] = info
        return info

    def heartbeat(
        self,
        user_id: str,
        device_id: str,
        bridge_port: int | None = None,
        name: str | None = None,
    ) -> DeviceInfo | None:
        """Refresh last_seen. Returns None if the device was never registered
        for this user (or already expired and swept). Never touches another
        user's device of the same device_id."""
        user_id = (user_id or "").strip()
        if not user_id:
            raise ValueError("user_id is required")
        device_id = (device_id or "").strip()
        if not device_id:
            raise ValueError("device_id is required")
        with self._lock:
            self._expire_locked()
            info = self._devices.get((user_id, device_id))
            if info is None:
                return None
            info.last_seen = time.monotonic()
            if bridge_port is not None and info.transport == "ssh":
                info.bridge_port = int(bridge_port)
            if name is not None and name.strip():
                info.name = name.strip()
            return info

    def get(self, user_id: str, device_id: str) -> DeviceInfo | None:
        user_id = (user_id or "").strip()
        device_id = (device_id or "").strip()
        if not user_id or not device_id:
            return None
        with self._lock:
            self._expire_locked()
            return self._devices.get((user_id, device_id))

    def list_live(self, user_id: str) -> list[DeviceInfo]:
        """ONLY this user's live devices. Expiry applied. Never returns
        another user's devices."""
        user_id = (user_id or "").strip()
        with self._lock:
            self._expire_locked()
            return [info for (uid, _), info in self._devices.items() if uid == user_id]

    def list_all_live(self) -> list[DeviceInfo]:
        """Every user's live devices. ADMIN USE ONLY (the admin panel's
        presence view) — never hand this to a per-user code path; everything
        a user can reach goes through ``list_live(user_id)``."""
        with self._lock:
            self._expire_locked()
            return list(self._devices.values())

    def unregister(self, user_id: str, device_id: str) -> bool:
        """Remove this user's device. Returns True if it was present.
        Never removes another user's device of the same device_id."""
        user_id = (user_id or "").strip()
        device_id = (device_id or "").strip()
        if not user_id or not device_id:
            return False
        with self._lock:
            key = (user_id, device_id)
            if key not in self._devices:
                return False
            del self._devices[key]
            return True

    def port_conflicts(self) -> list[tuple[int, list[DeviceInfo]]]:
        """Bridge ports held by more than one live *ssh* device, across users.

        Used to surface a clear warning when two tunnels claim the same
        server-side reverse-forward port — only one can actually hold it,
        so commands to the other device would silently miss. Non-ssh (ws)
        devices use port 0 and are ignored — those collisions are not real.
        """
        with self._lock:
            self._expire_locked()
            by_port: dict[int, list[DeviceInfo]] = {}
            for info in self._devices.values():
                if (info.transport or "ssh") != "ssh":
                    continue
                if info.bridge_port <= 0:
                    continue
                by_port.setdefault(info.bridge_port, []).append(info)
            return [
                (port, devices)
                for port, devices in sorted(by_port.items())
                if len(devices) > 1
            ]

    def expire(self) -> int:
        """Drop stale entries. Returns how many were removed."""
        with self._lock:
            before = len(self._devices)
            self._expire_locked()
            return before - len(self._devices)

    def clear(self) -> None:
        """Test helper — wipe everything."""
        with self._lock:
            self._devices.clear()

    def _expire_locked(self) -> None:
        now = time.monotonic()
        stale = [
            key
            for key, info in self._devices.items()
            if now - info.last_seen > self._expire_after
        ]
        for key in stale:
            del self._devices[key]


# Process-wide singleton used by aanya-server endpoints and the device_remote tool.
registry = DeviceRegistry()
