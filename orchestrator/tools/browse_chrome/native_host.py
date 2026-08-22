#!/usr/bin/env python3
"""Chrome native-messaging host for Aanya Bridge.

Reads length-prefixed JSON from stdin (Chrome native messaging framing) and
writes the same framing to stdout. Relays bidirectionally with a Unix domain
socket at /tmp/aanya_browse_chrome.sock so the browse_chrome tool can talk to
the extension.

Chrome may spawn more than one host process; each connects to the socket as a
client. Errors go only to /tmp/aanya_browse_chrome_host.log (never stdout —
that would corrupt the framing).
"""

from __future__ import annotations

import json
import os
import select
import socket
import struct
import sys
import threading
import time
import traceback

_SOCK_PATH = "/tmp/aanya_browse_chrome.sock"
_LOG_PATH = "/tmp/aanya_browse_chrome_host.log"
_RECONNECT_S = 1.0


def _log(msg: str) -> None:
    try:
        with open(_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


def read_message(stdin_buffer) -> dict | None:
    """Read one length-prefixed JSON message from a binary buffer/stream.

    Returns None on clean EOF. Raises on truncated/corrupt framing.
    """
    raw_len = stdin_buffer.read(4)
    if not raw_len:
        return None
    if len(raw_len) < 4:
        raise OSError("truncated native-messaging length prefix")
    (length,) = struct.unpack("<I", raw_len)
    if length > 64 * 1024 * 1024:
        raise OSError(f"native-messaging message too large: {length}")
    data = stdin_buffer.read(length)
    if len(data) < length:
        raise OSError("truncated native-messaging body")
    return json.loads(data.decode("utf-8"))


def write_message(stdout_buffer, message: dict) -> None:
    """Write one length-prefixed JSON message to a binary buffer/stream."""
    encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    stdout_buffer.write(struct.pack("<I", len(encoded)))
    stdout_buffer.write(encoded)
    stdout_buffer.flush()


def _sock_send(sock: socket.socket, message: dict) -> None:
    """Send a length-prefixed JSON message on the Unix socket (same framing)."""
    encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    sock.sendall(struct.pack("<I", len(encoded)) + encoded)


def _sock_recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise OSError("socket closed")
        buf += chunk
    return buf


def _sock_recv(sock: socket.socket) -> dict:
    raw_len = _sock_recv_exact(sock, 4)
    (length,) = struct.unpack("<I", raw_len)
    data = _sock_recv_exact(sock, length)
    return json.loads(data.decode("utf-8"))


def relay(
    stdin_buffer,
    stdout_buffer,
    sock_path: str = _SOCK_PATH,
    stop_event: threading.Event | None = None,
) -> int:
    """Bidirectional relay. Separated from main() so tests can drive it with
    pipes instead of real Chrome stdio."""
    stop = stop_event or threading.Event()
    sock: socket.socket | None = None
    sock_lock = threading.Lock()

    def ensure_sock() -> socket.socket | None:
        nonlocal sock
        with sock_lock:
            if sock is not None:
                return sock
            # _connect_socket always targets _SOCK_PATH; for tests, patch
            # by passing a custom connector via the module-level path.
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.settimeout(2.0)
                s.connect(sock_path)
                s.settimeout(None)
                sock = s
                return sock
            except OSError as e:
                _log(f"socket connect failed: {e}")
                try:
                    s.close()
                except Exception:
                    pass
                sock = None
                return None

    def close_sock() -> None:
        nonlocal sock
        with sock_lock:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
                sock = None

    def chrome_to_socket() -> None:
        """Chrome stdin -> Unix socket."""
        while not stop.is_set():
            try:
                msg = read_message(stdin_buffer)
                if msg is None:
                    _log("chrome stdin EOF")
                    stop.set()
                    break
                # Retry connect a few times — tool may have just started listening.
                s = None
                for _ in range(10):
                    s = ensure_sock()
                    if s is not None:
                        break
                    if stop.is_set():
                        return
                    time.sleep(_RECONNECT_S)
                if s is None:
                    _log(f"drop chrome->sock (no socket): {str(msg)[:200]}")
                    continue
                try:
                    _sock_send(s, msg)
                except OSError as e:
                    _log(f"sock send failed: {e}")
                    close_sock()
            except Exception as e:
                _log(f"chrome_to_socket error: {e}\n{traceback.format_exc()}")
                stop.set()
                break

    def socket_to_chrome() -> None:
        """Unix socket -> Chrome stdout."""
        while not stop.is_set():
            s = ensure_sock()
            if s is None:
                time.sleep(_RECONNECT_S)
                continue
            try:
                r, _, _ = select.select([s], [], [], 0.5)
                if not r:
                    continue
                msg = _sock_recv(s)
                write_message(stdout_buffer, msg)
            except OSError as e:
                _log(f"socket_to_chrome: {e}")
                close_sock()
                time.sleep(_RECONNECT_S)
            except Exception as e:
                _log(f"socket_to_chrome error: {e}\n{traceback.format_exc()}")
                close_sock()
                time.sleep(_RECONNECT_S)

    t1 = threading.Thread(target=chrome_to_socket, name="chrome->sock", daemon=True)
    t2 = threading.Thread(target=socket_to_chrome, name="sock->chrome", daemon=True)
    t1.start()
    t2.start()
    t1.join()
    stop.set()
    close_sock()
    return 0


def main() -> int:
    # Binary stdio — text mode would corrupt the length prefix on some platforms.
    _log(f"host starting pid={os.getpid()}")
    try:
        return relay(sys.stdin.buffer, sys.stdout.buffer)
    finally:
        _log("host exiting")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as e:
        _log(f"fatal: {e}\n{traceback.format_exc()}")
        raise SystemExit(1)
