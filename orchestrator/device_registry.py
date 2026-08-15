"""In-memory registry of devices currently reachable via the device bridge.

Lives only in the aanya-server process. Devices register + heartbeat while a
local thin client is running; entries expire after a short quiet window so a
client that crashed (or exited without unregistering) stops looking "live"
within about a minute. No persistence — a server restart means no devices
until a client reconnects, which is the intended security property.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

# A client heartbeats every ~20s; 60s of silence means it's gone.
_EXPIRE_AFTER_SECONDS = 60.0


@dataclass
class DeviceInfo:
    device_id: str
    bridge_port: int
    name: str
    last_seen: float  # time.monotonic()


class DeviceRegistry:
    def __init__(self, expire_after: float = _EXPIRE_AFTER_SECONDS) -> None:
        self._expire_after = expire_after
        self._lock = threading.Lock()
        self._devices: dict[str, DeviceInfo] = {}

    def register(self, device_id: str, bridge_port: int, name: str = "") -> DeviceInfo:
        device_id = (device_id or "").strip()
        if not device_id:
            raise ValueError("device_id is required")
        try:
            port = int(bridge_port)
        except (TypeError, ValueError) as exc:
            raise ValueError("bridge_port must be an integer") from exc
        if not (1 <= port <= 65535):
            raise ValueError("bridge_port must be between 1 and 65535")
        name = (name or device_id).strip() or device_id
        info = DeviceInfo(
            device_id=device_id,
            bridge_port=port,
            name=name,
            last_seen=time.monotonic(),
        )
        with self._lock:
            self._devices[device_id] = info
        return info

    def heartbeat(
        self,
        device_id: str,
        bridge_port: int | None = None,
        name: str | None = None,
    ) -> DeviceInfo | None:
        """Refresh last_seen. Returns None if the device was never registered
        (or already expired and swept)."""
        device_id = (device_id or "").strip()
        if not device_id:
            raise ValueError("device_id is required")
        with self._lock:
            self._expire_locked()
            info = self._devices.get(device_id)
            if info is None:
                return None
            info.last_seen = time.monotonic()
            if bridge_port is not None:
                info.bridge_port = int(bridge_port)
            if name is not None and name.strip():
                info.name = name.strip()
            return info

    def list_live(self) -> list[DeviceInfo]:
        with self._lock:
            self._expire_locked()
            return list(self._devices.values())

    def get(self, device_id: str) -> DeviceInfo | None:
        device_id = (device_id or "").strip()
        with self._lock:
            self._expire_locked()
            return self._devices.get(device_id)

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
            did
            for did, info in self._devices.items()
            if now - info.last_seen > self._expire_after
        ]
        for did in stale:
            del self._devices[did]


# Process-wide singleton used by aanya-server endpoints and the device_remote tool.
registry = DeviceRegistry()
