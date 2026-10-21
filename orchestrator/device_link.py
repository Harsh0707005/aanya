"""App-native outbound WebSocket device link ("device link").

Normal users' Macs dial OUT to ``WS /device/ws`` (bearer session token) and
keep the socket open. The server pushes tool calls down that connection and
awaits a result frame — no reverse-SSH tunnel, no hand-enrolled key, no
Remote Login. The desktop app's legacy SSH bridge (``desktop/lib/device-bridge.js``,
opt-in) remains for advanced / already-enrolled setups; this module is the
default path.

**Per-user isolation (fail closed).** Links are keyed by ``(user_id,
device_id)`` exactly like ``DeviceRegistry``. A call for ``(user_a, dev)``
must never reach ``user_b``'s connection even when the device_id strings
collide. Every public method takes ``user_id`` FIRST for that reason.

**Sync call from a worker thread.** Tool handlers run in a threadpool, so
``LinkHub.call`` is synchronous: it parks a ``concurrent.futures.Future``,
schedules the call frame onto the link's asyncio loop via
``call_soon_threadsafe``, and blocks on ``future.result(timeout=…)``. A
timeout or disconnect fails the future cleanly (no hang, no pending-dict
leak).

Protocol (must match the Electron half):

Client → server:
  ``{"type":"hello","device_id":…,"name":…,"platform":…,"capabilities":[…],"version":…}``
  ``{"type":"heartbeat"}``
  ``{"type":"result","id":…,"ok":true,"payload":{…}}``
  ``{"type":"result","id":…,"ok":false,"error":…}``

Server → client:
  ``{"type":"hello_ack","device_id":…}``
  ``{"type":"call","id":…,"tool":…,"args":{…},"timeout_s":…}``
  ``{"type":"ping"}``
  ``{"type":"error","error":…}`` (then close)
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import time
import uuid
from typing import Any

from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect, WebSocketState

# Server-side keepalive: ping periodically; drop if nothing arrives for
# this long. Matches DeviceRegistry's 60s expiry so a half-open socket
# can't leave a phantom "live" device.
_SILENCE_TIMEOUT_S = 60.0
_PING_INTERVAL_S = 20.0
# Extra headroom on future.result beyond the call's own timeout_s so a
# device that answers at the last moment still wins over our wait.
_CALL_WAIT_HEADROOM_S = 5.0


class DeviceLink:
    """One authenticated outbound device connection."""

    def __init__(
        self,
        user_id: str,
        device_id: str,
        ws: WebSocket,
        loop: asyncio.AbstractEventLoop,
        *,
        silence_timeout_s: float | None = None,
        ping_interval_s: float | None = None,
    ) -> None:
        self.user_id = user_id
        self.device_id = device_id
        self.ws = ws
        self.loop = loop
        # Resolved at init (not as a default-arg binding) so tests can
        # monkeypatch the module constants and have new links pick them up.
        self.silence_timeout_s = (
            float(silence_timeout_s)
            if silence_timeout_s is not None
            else _SILENCE_TIMEOUT_S
        )
        self.ping_interval_s = (
            float(ping_interval_s)
            if ping_interval_s is not None
            else _PING_INTERVAL_S
        )
        self.out_q: asyncio.Queue = asyncio.Queue()
        self._pending: dict[str, concurrent.futures.Future] = {}
        self._lock = threading.Lock()
        self.last_recv = time.monotonic()
        self._closed = False

    # ------------------------------------------------------------------ send

    def _enqueue_out(self, frame: dict) -> None:
        """Thread-safe: put a frame on the writer queue."""

        def _put() -> None:
            if self._closed:
                return
            try:
                self.out_q.put_nowait(frame)
            except Exception:
                pass

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            _put()
            return
        try:
            self.loop.call_soon_threadsafe(_put)
        except RuntimeError:
            pass

    def send_call(
        self,
        call_id: str,
        tool: str,
        args: dict,
        timeout_s: float,
        future: concurrent.futures.Future,
    ) -> None:
        """Register a pending future and push a call frame. If the link is
        already closed, fail the future immediately."""
        with self._lock:
            if self._closed:
                if not future.done():
                    future.set_result(
                        {
                            "ok": False,
                            "error": (
                                f"device '{self.device_id}' disconnected before "
                                "the call could be sent"
                            ),
                        }
                    )
                return
            self._pending[call_id] = future
        self._enqueue_out(
            {
                "type": "call",
                "id": call_id,
                "tool": tool,
                "args": dict(args or {}),
                "timeout_s": float(timeout_s),
            }
        )

    # ------------------------------------------------------------------ recv

    def touch(self) -> None:
        """Any inbound frame refreshes liveness."""
        self.last_recv = time.monotonic()
        try:
            from .device_registry import registry

            registry.heartbeat(self.user_id, self.device_id)
        except Exception:
            pass

    def resolve_result(self, frame: dict) -> None:
        call_id = str(frame.get("id") or "").strip()
        if not call_id:
            return
        with self._lock:
            fut = self._pending.pop(call_id, None)
        if fut is None or fut.done():
            return
        ok = bool(frame.get("ok"))
        if ok:
            payload = frame.get("payload")
            if not isinstance(payload, dict):
                payload = {}
            fut.set_result({"ok": True, "payload": payload})
        else:
            err = str(frame.get("error") or "device reported failure").strip()
            fut.set_result({"ok": False, "error": err})

    def fail_all_pending(self, error: str) -> None:
        with self._lock:
            pending = list(self._pending.items())
            self._pending.clear()
            self._closed = True
        for _, fut in pending:
            if not fut.done():
                fut.set_result({"ok": False, "error": error})

    def drop_pending(self, call_id: str) -> None:
        with self._lock:
            self._pending.pop(call_id, None)

    # ------------------------------------------------------------------ serve

    async def serve(self) -> None:
        """Read frames, write queued outbound, ping, and drop on silence.

        Cancelled in a ``finally`` so nothing outlives the process / the
        websocket endpoint's lifetime.
        """
        stop = asyncio.Event()

        async def reader() -> None:
            try:
                while not stop.is_set():
                    try:
                        raw = await self.ws.receive_json()
                    except WebSocketDisconnect:
                        break
                    except Exception:
                        break
                    self.touch()
                    if not isinstance(raw, dict):
                        continue
                    kind = (raw.get("type") or "").strip()
                    if kind == "result":
                        self.resolve_result(raw)
                    elif kind in {"heartbeat", "pong", "hello"}:
                        # hello after the handshake is just another liveness
                        # refresh; ignore duplicates.
                        pass
                    # Unknown types: ignore (forward-compatible).
            finally:
                stop.set()
                try:
                    self.out_q.put_nowait(None)
                except Exception:
                    pass

        async def writer() -> None:
            try:
                while True:
                    frame = await self.out_q.get()
                    if frame is None or stop.is_set():
                        break
                    if self.ws.client_state != WebSocketState.CONNECTED:
                        break
                    try:
                        await self.ws.send_json(frame)
                    except (WebSocketDisconnect, Exception):
                        break
            finally:
                stop.set()

        async def keepalive() -> None:
            try:
                while not stop.is_set():
                    try:
                        await asyncio.wait_for(
                            stop.wait(), timeout=self.ping_interval_s
                        )
                        break
                    except asyncio.TimeoutError:
                        pass
                    if stop.is_set():
                        break
                    silent_for = time.monotonic() - self.last_recv
                    if silent_for > self.silence_timeout_s:
                        # Half-open / dead client — close so the endpoint
                        # finally block unregisters the phantom device.
                        try:
                            await self.ws.close(code=1001)
                        except Exception:
                            pass
                        stop.set()
                        try:
                            self.out_q.put_nowait(None)
                        except Exception:
                            pass
                        break
                    self._enqueue_out({"type": "ping"})
            finally:
                stop.set()

        try:
            await asyncio.gather(reader(), writer(), keepalive())
        finally:
            self.fail_all_pending(
                f"device '{self.device_id}' disconnected while a call was pending"
            )


class LinkHub:
    """Process-wide registry of live device links, keyed by (user_id, device_id)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._links: dict[tuple[str, str], DeviceLink] = {}

    def register(self, user_id: str, device_id: str, link: DeviceLink) -> None:
        user_id = (user_id or "").strip()
        device_id = (device_id or "").strip()
        if not user_id or not device_id:
            raise ValueError("user_id and device_id are required")
        key = (user_id, device_id)
        with self._lock:
            old = self._links.get(key)
            self._links[key] = link
        if old is not None and old is not link:
            old.fail_all_pending(
                f"device '{device_id}' replaced by a newer connection"
            )

    def unregister(
        self, user_id: str, device_id: str, link: "DeviceLink | None" = None
    ) -> bool:
        """Drop the live link for (user, device). With ``link`` given, only
        drop it if it is STILL that link: when a Mac reconnects, the new
        socket registers before the old socket's cleanup runs, and an
        unconditional pop there would remove the fresh connection. Returns
        True only when something was actually removed."""
        user_id = (user_id or "").strip()
        device_id = (device_id or "").strip()
        if not user_id or not device_id:
            return False
        key = (user_id, device_id)
        with self._lock:
            current = self._links.get(key)
            if current is None or (link is not None and current is not link):
                return False
            link = self._links.pop(key)
        if link is None:
            return False
        link.fail_all_pending(
            f"device '{device_id}' unregistered while a call was pending"
        )
        return True

    def get(self, user_id: str, device_id: str) -> DeviceLink | None:
        user_id = (user_id or "").strip()
        device_id = (device_id or "").strip()
        if not user_id or not device_id:
            return None
        with self._lock:
            return self._links.get((user_id, device_id))

    def call(
        self,
        user_id: str,
        device_id: str,
        tool: str,
        args: dict | None = None,
        timeout_s: float = 60.0,
    ) -> dict[str, Any]:
        """Push a tool call to the device and wait for its result frame.

        Safe to call from a NON-async worker thread. Returns
        ``{"ok": True, "payload": {...}}`` or ``{"ok": False, "error": "..."}``.
        Never raises for a missing/disconnected device or a timeout — those
        are returned as ``ok: False`` so the routing layer can surface them
        as ordinary tool errors.
        """
        user_id = (user_id or "").strip()
        device_id = (device_id or "").strip()
        tool = (tool or "").strip()
        if not user_id or not device_id:
            return {"ok": False, "error": "user_id and device_id are required"}
        if not tool:
            return {"ok": False, "error": "tool is required"}
        try:
            timeout_f = float(timeout_s) if timeout_s is not None else 60.0
        except (TypeError, ValueError):
            timeout_f = 60.0
        if timeout_f < 1.0:
            timeout_f = 1.0

        link = self.get(user_id, device_id)
        if link is None:
            return {
                "ok": False,
                "error": (
                    f"device '{device_id}' is not connected via the app link"
                ),
            }

        call_id = str(uuid.uuid4())
        future: concurrent.futures.Future = concurrent.futures.Future()
        link.send_call(call_id, tool, dict(args or {}), timeout_f, future)
        wait_for = timeout_f + _CALL_WAIT_HEADROOM_S
        try:
            result = future.result(timeout=wait_for)
        except concurrent.futures.TimeoutError:
            link.drop_pending(call_id)
            return {
                "ok": False,
                "error": (
                    f"timed out waiting for device '{device_id}' after "
                    f"{int(timeout_f)}s"
                ),
            }
        except Exception as exc:
            link.drop_pending(call_id)
            return {"ok": False, "error": f"device link call failed: {exc}"}
        if not isinstance(result, dict):
            return {"ok": False, "error": f"unexpected link result: {result!r}"}
        return result

    def clear(self) -> None:
        """Test helper — wipe every link and fail any pending futures."""
        with self._lock:
            links = list(self._links.values())
            self._links.clear()
        for link in links:
            link.fail_all_pending("link hub cleared")


# Process-wide singleton used by /device/ws and the routing / device_remote
# call paths.
hub = LinkHub()
