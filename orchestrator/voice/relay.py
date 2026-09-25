"""Unix-socket fan-out of the voice event bus for multi-surface attach mode.

Owner process calls ``serve()`` once; attach surfaces call ``attach(cb)`` and
re-publish remote events onto their local bus so renderers have one code path.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from pathlib import Path
from typing import Callable

from . import events

_SOCK_PATH = Path.home() / ".aanya" / "voice_events.sock"

StatusFn = Callable[[str], None]
EventFn = Callable[[str, dict], None]

_serve_lock = threading.Lock()
_serving = False


def sock_path() -> Path:
    return _SOCK_PATH


def serve() -> None:
    """Bind the event socket and forward every local bus event to clients.

    Idempotent. Zero cost while no client is connected (subscribe still fires,
    but the fan-out list is empty). Never raises into callers.
    """
    global _serving
    with _serve_lock:
        if _serving:
            return
        _serving = True

    clients: list[socket.socket] = []
    clients_lock = threading.Lock()

    def _broadcast(kind: str, data: dict) -> None:
        line = (json.dumps({"kind": kind, "data": data}, default=str) + "\n").encode("utf-8")
        dead: list[socket.socket] = []
        with clients_lock:
            snapshot = list(clients)
        for c in snapshot:
            try:
                c.sendall(line)
            except Exception:
                dead.append(c)
        if dead:
            with clients_lock:
                for c in dead:
                    try:
                        clients.remove(c)
                    except ValueError:
                        pass
                    try:
                        c.close()
                    except Exception:
                        pass

    try:
        events.subscribe(_broadcast)
    except Exception:
        with _serve_lock:
            _serving = False
        return

    def _accept_loop() -> None:
        try:
            _SOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
            if _SOCK_PATH.exists():
                try:
                    _SOCK_PATH.unlink()
                except Exception:
                    pass
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(str(_SOCK_PATH))
            try:
                os.chmod(str(_SOCK_PATH), 0o600)
            except Exception:
                pass
            srv.listen(8)
            srv.settimeout(1.0)
        except Exception:
            with _serve_lock:
                global _serving
                _serving = False
            return

        while True:
            try:
                conn, _addr = srv.accept()
            except socket.timeout:
                continue
            except Exception:
                time.sleep(0.2)
                continue
            try:
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            except Exception:
                pass
            with clients_lock:
                clients.append(conn)

    threading.Thread(target=_accept_loop, name="voice-relay-serve", daemon=True).start()


def attach(cb: EventFn, on_status: StatusFn | None = None) -> None:
    """Connect as a client; blocking reads, reconnect with backoff.

    ``cb(kind, data)`` is called for every remote event. This function blocks
    the calling thread forever (or until the process exits).
    """
    path = str(_SOCK_PATH)
    backoff = 0.25
    while True:
        sock = None
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.connect(path)
            if on_status:
                try:
                    on_status(f"connected to {path}")
                except Exception:
                    pass
            backoff = 0.25
            buf = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line.decode("utf-8"))
                    except Exception:
                        continue
                    kind = msg.get("kind")
                    data = msg.get("data") or {}
                    if not isinstance(kind, str):
                        continue
                    if not isinstance(data, dict):
                        data = {}
                    try:
                        cb(kind, data)
                    except Exception:
                        pass
        except Exception as exc:
            if on_status:
                try:
                    on_status(f"relay disconnected ({exc}); retrying")
                except Exception:
                    pass
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
        time.sleep(backoff)
        backoff = min(backoff * 1.5, 5.0)


def attach_and_republish(on_status: StatusFn | None = None) -> None:
    """Attach and re-publish every remote event onto the LOCAL bus."""

    def _cb(kind: str, data: dict) -> None:
        try:
            events.publish(kind, **data)
        except Exception:
            pass

    attach(_cb, on_status=on_status)
