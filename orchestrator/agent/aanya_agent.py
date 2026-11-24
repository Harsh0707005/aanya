#!/usr/bin/env python3
"""aanya agent: the part of aanya that runs ON a machine she works on.

One file, Python 3.8+, standard library only. It dials OUT to aanya's server
over a WebSocket and waits for work, so the machine needs no open ports and
no SSH keys. What it can do when asked:

  run a command, or keep one shell open across commands (bash / PowerShell)
  read and write files in pieces
  on a Windows desktop session: screenshots, and clicks and typing through
  the helper script that ships next to this file

Usage:
  aanya_agent.py join --server https://api.example.com --code AJ-XXXX-XXXX [--name web-1]
  aanya_agent.py run

`join` swaps a one-time code for this machine's own key and writes it to the
config file; `run` connects and stays connected (it reconnects on its own).
The frame protocol is docs/device_link.md; the server side is
orchestrator/device_enroll.py.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import platform
import re
import secrets
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

VERSION = "1"
IS_WIN = os.name == "nt"
HEARTBEAT_S = 20.0
DEAD_AFTER_S = 75.0
INLINE_MAX = 4 * 1024 * 1024
CHUNK_MAX = 4 * 1024 * 1024
OUTPUT_MAX = 200_000


def log(*a) -> None:
    print(time.strftime("%H:%M:%S"), "[aanya-agent]", *a, file=sys.stderr, flush=True)


# ------------------------------------------------------------------ config

def config_dir() -> str:
    override = os.environ.get("AANYA_AGENT_DIR")
    if override:
        return override
    if IS_WIN:
        return os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "aanya-agent")
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return "/etc/aanya-agent"
    return os.path.join(os.path.expanduser("~"), ".aanya-agent")


def config_path() -> str:
    return os.path.join(config_dir(), "config.json")


def load_config() -> dict:
    try:
        with open(config_path()) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    os.makedirs(config_dir(), exist_ok=True)
    tmp = config_path() + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(cfg, fh)
    os.replace(tmp, config_path())


def host_id() -> str:
    """Something that differs between a machine and a copy restored from its
    snapshot: the cloud instance id when there is one, else the OS machine id."""
    for url, headers in (
        ("http://169.254.169.254/latest/meta-data/instance-id", {}),
        ("http://169.254.169.254/metadata/instance/compute/vmId?api-version=2021-02-01&format=text", {"Metadata": "true"}),
        ("http://169.254.169.254/computeMetadata/v1/instance/id", {"Metadata-Flavor": "Google"}),
    ):
        try:
            req = urllib.request.Request(url, headers=headers)
            if "latest/meta-data" in url:  # AWS IMDSv2 needs a token first
                try:
                    tok = urllib.request.urlopen(urllib.request.Request(
                        "http://169.254.169.254/latest/api/token", method="PUT",
                        headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"}), timeout=1.5).read().decode()
                    req.add_header("X-aws-ec2-metadata-token", tok)
                except Exception:
                    pass
            got = urllib.request.urlopen(req, timeout=1.5).read().decode().strip()
            if got and len(got) < 100 and "<" not in got:
                return got
        except Exception:
            continue
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            with open(path) as fh:
                return fh.read().strip()
        except OSError:
            pass
    if IS_WIN:
        try:
            out = subprocess.run(["reg", "query", r"HKLM\SOFTWARE\Microsoft\Cryptography", "/v", "MachineGuid"],
                                 capture_output=True, text=True, timeout=10).stdout
            got = re.search(r"MachineGuid\s+REG_SZ\s+(\S+)", out)
            if got:
                return got.group(1)
        except Exception:
            pass
    return hashlib.sha256(socket.gethostname().encode()).hexdigest()[:32]


def plat() -> str:
    return "win32" if IS_WIN else ("darwin" if sys.platform == "darwin" else "linux")


def interactive_session() -> bool:
    """Windows only: are we in a logged-in desktop session (not session 0)?"""
    if not IS_WIN:
        return False
    try:
        import ctypes

        sid = ctypes.c_ulong(0)
        ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid))
        return sid.value != 0
    except Exception:
        return False


# ------------------------------------------------------------------ websocket (RFC 6455 client)

class WsClosed(Exception):
    pass


class WebSocket:
    def __init__(self, url: str, headers: dict):
        u = urllib.parse.urlparse(url)
        secure = u.scheme == "wss"
        port = u.port or (443 if secure else 80)
        raw = socket.create_connection((u.hostname, port), timeout=30)
        if secure:
            raw = ssl.create_default_context().wrap_socket(raw, server_hostname=u.hostname)
        self.sock = raw
        self.sock.settimeout(DEAD_AFTER_S)
        self._send_lock = threading.Lock()
        self._rbuf = b""
        key = base64.b64encode(os.urandom(16)).decode()
        path = (u.path or "/") + (("?" + u.query) if u.query else "")
        lines = [f"GET {path} HTTP/1.1", f"Host: {u.netloc}", "Upgrade: websocket", "Connection: Upgrade",
                 f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13"]
        lines += [f"{k}: {v}" for k, v in headers.items()]
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            got = self.sock.recv(4096)
            if not got:
                raise WsClosed("server closed during the handshake")
            head += got
        head, _, self._rbuf = head.partition(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0].decode(errors="replace")
        if " 101 " not in status + " ":
            raise WsClosed(f"handshake refused: {status}")

    def _read(self, n: int) -> bytes:
        while len(self._rbuf) < n:
            got = self.sock.recv(max(65536, n - len(self._rbuf)))
            if not got:
                raise WsClosed("connection closed")
            self._rbuf += got
        out, self._rbuf = self._rbuf[:n], self._rbuf[n:]
        return out

    def _frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack("!H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack("!Q", n)
        # XOR in one go: int math is far faster than a per-byte loop.
        full = (mask * (n // 4 + 1))[:n]
        masked = (int.from_bytes(payload, "big") ^ int.from_bytes(full, "big")).to_bytes(n, "big") if n else b""
        with self._send_lock:
            self.sock.sendall(head + mask + masked)

    def send_json(self, obj: dict) -> None:
        self._frame(0x1, json.dumps(obj).encode())

    def recv_json(self):
        """Next JSON message, or raise WsClosed."""
        parts: list[bytes] = []
        while True:
            b1, b2 = self._read(2)
            fin, opcode = b1 & 0x80, b1 & 0x0F
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._read(8))[0]
            mask = self._read(4) if b2 & 0x80 else None
            data = self._read(n)
            if mask:
                data = bytes(c ^ mask[i % 4] for i, c in enumerate(data))
            if opcode == 0x8:
                raise WsClosed("closed by server" + (f" ({struct.unpack('!H', data[:2])[0]})" if len(data) >= 2 else ""))
            if opcode == 0x9:
                self._frame(0xA, data)
                continue
            if opcode == 0xA:
                continue
            parts.append(data)
            if fin:
                try:
                    return json.loads(b"".join(parts).decode())
                except ValueError:
                    parts = []
                    continue

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass


# ------------------------------------------------------------------ commands

def _shell_argv(command: str) -> list:
    if IS_WIN:
        return ["powershell", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command]
    if os.path.exists("/bin/bash"):
        return ["/bin/bash", "-lc", command]
    return ["/bin/sh", "-c", command]


def _clip(text: str) -> str:
    if len(text) <= OUTPUT_MAX:
        return text
    return text[: OUTPUT_MAX // 3] + "\n… [output trimmed] …\n" + text[-(OUTPUT_MAX * 2 // 3):]


def run_once(args: dict) -> dict:
    command = str(args.get("command") or "").strip()
    if not command:
        raise ValueError("command is required")
    timeout = float(args.get("timeout") or args.get("timeout_seconds") or 60)
    kwargs: dict = dict(stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
    if not IS_WIN:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(_shell_argv(command), **kwargs)
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        out, err = proc.communicate()
    return {"exit_code": proc.returncode, "timed_out": timed_out,
            "stdout": _clip(out.decode(errors="replace")), "stderr": _clip(err.decode(errors="replace"))}


def _kill_tree(proc) -> None:
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=15)
        else:
            import signal

            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


class ShellSession:
    """One shell kept open; commands are typed into it, so cd and variables stay."""

    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.buf = ""
        self.buf_lock = threading.Lock()
        self.pending = None
        self.fresh = True

    def _start(self) -> None:
        if IS_WIN:
            argv = ["powershell", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "-"]
        elif os.path.exists("/bin/bash"):
            argv = ["/bin/bash", "-l"]
        else:
            argv = ["/bin/sh"]
        kwargs: dict = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if not IS_WIN:
            kwargs["start_new_session"] = True
        self.proc = subprocess.Popen(argv, **kwargs)
        self.buf, self.pending, self.fresh = "", None, True
        proc = self.proc

        def pump():
            while True:
                data = proc.stdout.read1(65536) if hasattr(proc.stdout, "read1") else proc.stdout.read(4096)
                if not data:
                    return
                with self.buf_lock:
                    self.buf += data.decode(errors="replace")

        threading.Thread(target=pump, daemon=True).start()

    def _alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _wrap(self, command: str, nonce: str) -> str:
        b64 = base64.b64encode(command.encode()).decode()
        if IS_WIN:
            return (
                f"$__c=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{b64}')); "
                "$global:LASTEXITCODE=0; try { Invoke-Expression $__c; $__ok=$? } "
                "catch { $_ | Out-String | Write-Output; $__ok=$false }; "
                "$__rc = if ($LASTEXITCODE) { $LASTEXITCODE } elseif ($__ok) { 0 } else { 1 }; "
                f"Write-Output \"`n__AANYA_{nonce}_${{__rc}}__\"\n\n"
            )
        return (f"eval \"$(printf %s '{b64}' | base64 -d)\" </dev/null; "
                f"printf '\\n__AANYA_{nonce}_%s__\\n' \"$?\"\n")

    def _collect(self, timeout: float) -> dict:
        pattern = re.compile(rf"\r?\n?__AANYA_{self.pending}_(-?\d+)__\r?\n?")
        deadline = time.monotonic() + max(1.0, timeout)
        while True:
            with self.buf_lock:
                got = pattern.search(self.buf)
                if got:
                    out, self.buf = self.buf[: got.start()], self.buf[got.end():]
                    self.pending = None
                    return {"output": _clip(out), "exit_code": int(got.group(1))}
            if not self._alive():
                with self.buf_lock:
                    out, self.buf = self.buf, ""
                self.pending = None
                return {"output": _clip(out), "exit_code": None, "shell_closed": True}
            if time.monotonic() >= deadline:
                with self.buf_lock:
                    out, self.buf = self.buf, ""
                return {"output": _clip(out), "exit_code": None, "still_running": True}
            time.sleep(0.05)

    def call(self, args: dict) -> dict:
        action = str(args.get("action") or "run").lower()
        timeout = float(args.get("timeout") or 60)
        with self.lock:
            if action == "interrupt" or action == "close":
                if self.proc is not None:
                    _kill_tree(self.proc)
                self.proc, self.pending = None, None
                return {"output": "", "closed": True}
            if action == "read":
                if not self.pending:
                    return {"idle": True}
                return self._collect(timeout)
            command = str(args.get("command") or "")
            if not command.strip():
                raise ValueError("command is required")
            if self.pending and self._alive():
                return {"busy": True}
            if not self._alive():
                self._start()
            fresh, self.fresh = self.fresh, False
            self.pending = secrets.token_hex(6)
            self.proc.stdin.write(self._wrap(command, self.pending).encode())
            self.proc.stdin.flush()
            out = self._collect(timeout)
            out["fresh_shell"] = fresh
            return out


# ------------------------------------------------------------------ files

def _expand(path: str) -> str:
    return os.path.abspath(os.path.expandvars(os.path.expanduser(str(path or ""))))


def fetch_file(args: dict) -> dict:
    path = _expand(args.get("path"))
    if not os.path.isfile(path):
        raise ValueError(f"no such file: {path}")
    size = os.path.getsize(path)
    max_bytes = int(args.get("max_bytes") or 0)
    if max_bytes and size > max_bytes:
        raise ValueError(f"{os.path.basename(path)} is {size // (1024 * 1024)} MB, over the limit")
    inline = min(int(args.get("inline_limit") or INLINE_MAX), INLINE_MAX)
    if size <= inline:
        with open(path, "rb") as fh:
            return {"name": os.path.basename(path), "size": size, "b64": base64.b64encode(fh.read()).decode()}
    return {"name": os.path.basename(path), "size": size, "chunked": True, "path": path}


def read_chunk(args: dict) -> dict:
    path = _expand(args.get("path"))
    offset = int(args.get("offset") or 0)
    length = min(int(args.get("length") or CHUNK_MAX), CHUNK_MAX)
    with open(path, "rb") as fh:
        fh.seek(offset)
        data = fh.read(length)
        eof = fh.tell() >= os.path.getsize(path)
    return {"b64": base64.b64encode(data).decode(), "eof": eof, "read": len(data)}


def _unique(folder: str, name: str) -> str:
    base, ext = os.path.splitext(name)
    candidate, i = os.path.join(folder, name), 1
    while os.path.exists(candidate):
        candidate = os.path.join(folder, f"{base} ({i}){ext}")
        i += 1
    return candidate


def save_begin(args: dict) -> dict:
    filename = os.path.basename(str(args.get("filename") or "file"))
    dest = str(args.get("destination") or "").strip()
    if dest:
        dest = _expand(dest)
        if os.path.isdir(dest) or not os.path.splitext(dest)[1]:
            os.makedirs(dest, exist_ok=True)
            target = _unique(dest, filename)
        else:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            target = _unique(os.path.dirname(dest), os.path.basename(dest))
    else:
        target = _unique(os.path.expanduser("~"), filename)
    open(target + ".part", "wb").close()
    return {"path": target}


def write_chunk(args: dict) -> dict:
    path = _expand(args.get("path"))
    with open(path + ".part", "ab") as fh:
        fh.write(base64.b64decode(str(args.get("b64") or "")))
    return {"ok": True}


def save_end(args: dict) -> dict:
    path = _expand(args.get("path"))
    os.replace(path + ".part", path)
    return {"saved_path": path, "size": os.path.getsize(path)}


# ------------------------------------------------------------------ Windows desktop (screen, clicks)

class WinHelper:
    """The same helper script the Windows desktop app uses: one PowerShell
    process speaking JSON lines ({id, op, args} -> {id, ok, ...})."""

    def __init__(self, script: str):
        self.script = script
        self.proc = None
        self.lock = threading.Lock()
        self.n = 0

    def available(self) -> bool:
        return IS_WIN and os.path.isfile(self.script) and interactive_session()

    def call(self, op: str, args: dict | None = None, timeout: float = 60) -> dict:
        with self.lock:
            if self.proc is None or self.proc.poll() is not None:
                self.proc = subprocess.Popen(
                    ["powershell", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", self.script],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self.n += 1
            rid = str(self.n)
            clean = {k: v for k, v in (args or {}).items() if v is not None}
            self.proc.stdin.write((json.dumps({"id": rid, "op": op, "args": clean}) + "\n").encode())
            self.proc.stdin.flush()
            box: dict = {}

            def read():
                while True:
                    line = self.proc.stdout.readline()
                    if not line:
                        return
                    try:
                        obj = json.loads(line.decode(errors="replace"))
                    except ValueError:
                        continue
                    if str(obj.get("id")) == rid:
                        box["r"] = obj
                        return

            t = threading.Thread(target=read, daemon=True)
            t.start()
            t.join(timeout)
            if "r" not in box:
                try:
                    self.proc.kill()
                except Exception:
                    pass
                self.proc = None
                return {"ok": False, "error": f"error: the desktop helper did not answer within {int(timeout)}s"}
            return box["r"]


_DANGEROUS = {"alt+f4", "win+l", "ctrl+alt+delete", "ctrl+shift+escape", "win+d", "alt+tab+f4"}
_PASS_THROUGH = {
    # desktop_control action -> (helper op, argument names it takes)
    "list_apps": ("list_apps", ()),
    "list_windows": ("list_windows", ("app_name",)),
    "get_frontmost_app": ("frontmost", ()),
    "activate_app": ("activate", ("app_name", "window_title")),
    "launch_app": ("launch", ("app_name",)),
    "read_ui_tree": ("ui_tree", ("app_name", "window_title", "max_depth", "max_items")),
    "find_element": ("find", ("app_name", "window_title", "role", "title", "description", "element_id", "index")),
    "click_element": ("click_element", ("app_name", "window_title", "role", "title", "description", "element_id",
                                        "index", "button", "clicks", "silent", "activate")),
    "type_into_element": ("type_into", ("app_name", "window_title", "role", "title", "description", "element_id",
                                        "index", "text", "silent", "activate")),
    "key_combo": ("key_combo", ("keys", "app_name")),
    "press_keyboard_shortcut": ("key_combo", ("keys", "app_name")),
    "move_mouse": ("move_mouse", ("x", "y")),
    "click_at": ("click_at", ("x", "y", "button", "clicks")),
    "type_text": ("type_text", ("text",)),
    "scroll": ("scroll", ("x", "y", "delta_y", "clicks")),
}


def _text(t, is_error=False) -> dict:
    return {"text": str(t), "is_error": bool(is_error)}


def _shot(helper: WinHelper) -> dict:
    r = helper.call("screen_capture", {"max_edge": 1568}, 60)
    if not r.get("ok"):
        raise ValueError(r.get("error") or "screen capture failed")
    return r


def _image(r: dict) -> dict:
    return {"mime": "image/png", "data": r.get("png_b64"), "label": "full-screen",
            "width": r.get("width"), "height": r.get("height")}


def _front(helper: WinHelper) -> str:
    r = helper.call("frontmost", {}, 5)
    app = r.get("app") if r.get("ok") else None
    if not app:
        return ""
    return f"Frontmost app: {app.get('name')}" + (f" — window \"{app.get('title')}\"" if app.get("title") else "")


def screen_capture(helper: WinHelper, args: dict) -> dict:
    r = _shot(helper)
    return {"text": "Screenshot of the full screen.", "images": [_image(r)],
            "meta": {"context": _front(helper), "platform": "win32", "host": socket.gethostname()}}


def desktop_control(helper: WinHelper, args: dict) -> dict:
    action = str(args.get("action") or "").strip().lower()
    dry = args.get("dry_run") is True
    if action == "permission_status":
        return _text(json.dumps({"platform": "win32", "accessibility": "granted", "screen_recording": "granted"}))
    if action in ("look_at_screen", "look_at_region", "click_where_vision_says"):
        r = _shot(helper)
        payload = {"text": "", "is_error": False, "images": [_image(r)],
                   "meta": {"context": _front(helper), "platform": "win32", "question": args.get("question") or "",
                            "screen": r.get("screen"), "captured": r.get("captured")}}
        if action == "click_where_vision_says":
            if not args.get("description"):
                return _text("error: description is required.", True)
            payload["vision_request"] = {"kind": "click", "description": str(args["description"]),
                                         "dry_run": dry, "button": "left", "clicks": 1}
        return payload
    if action not in _PASS_THROUGH:
        return _text(f"error: action '{action}' is not available on this machine. Available: "
                     + ", ".join(sorted(list(_PASS_THROUGH) + ["look_at_screen", "click_where_vision_says"])), True)
    if action in ("key_combo", "press_keyboard_shortcut"):
        combo = "+".join({"cmd": "ctrl", "command": "ctrl", "control": "ctrl", "option": "alt", "opt": "alt",
                          "super": "win", "meta": "win"}.get(k.strip(), k.strip())
                         for k in str(args.get("keys") or "").lower().split("+") if k.strip())
        if combo in _DANGEROUS and args.get("confirm") is not True:
            return _text(f"refused: '{args.get('keys')}' can close, lock or kill something; pass confirm=true "
                         "if the person asked for it.", True)
    if dry:
        return _text(f"dry run: would do {action}; nothing was done.")
    op, names = _PASS_THROUGH[action]
    r = helper.call(op, {n: args.get(n) for n in names}, 90)
    if not r.get("ok"):
        err = str(r.get("error") or "the desktop helper failed")
        return _text(err if err.startswith(("error", "unsupported")) else f"error: {err}", True)
    r.pop("id", None)
    return _text(json.dumps(r))


# ------------------------------------------------------------------ the agent

class Agent:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.ws = None
        self.shells: dict = {}
        self.shells_lock = threading.Lock()
        self.helper = WinHelper(os.path.join(os.path.dirname(os.path.abspath(__file__)), "aanya-win-helper.ps1"))

    def capabilities(self) -> list:
        caps = ["run_shell", "terminal", "shell_session", "fetch_file", "read_chunk",
                "save_begin", "write_chunk", "save_end", "save_file"]
        if self.helper.available():
            caps += ["screen_capture", "desktop_control"]
        return caps

    def hello(self) -> dict:
        return {
            "type": "hello", "device_id": self.cfg.get("device_id") or "", "name": self.cfg.get("name") or socket.gethostname(),
            "platform": plat(), "kind": "server", "capabilities": self.capabilities(), "version": f"agent-{VERSION}",
            "os": f"{platform.system()} {platform.release()}", "arch": platform.machine(),
            "host_id": host_id(), "interactive": interactive_session(),
        }

    def shell(self, name: str) -> ShellSession:
        with self.shells_lock:
            if name not in self.shells:
                self.shells[name] = ShellSession()
            return self.shells[name]

    def handle(self, tool: str, args: dict) -> dict:
        if tool == "run_shell":
            return run_once(args)
        if tool == "terminal":
            if str(args.get("action") or "run").lower() != "run":
                raise ValueError("only terminal(action='run') is available here; use remote_shell for a kept-open shell")
            return run_once(args)
        if tool == "shell_session":
            return self.shell(str(args.get("session") or "main")).call(args)
        if tool == "fetch_file":
            return fetch_file(args)
        if tool == "read_chunk":
            return read_chunk(args)
        if tool == "save_begin":
            return save_begin(args)
        if tool == "write_chunk":
            return write_chunk(args)
        if tool == "save_end":
            return save_end(args)
        if tool == "screen_capture":
            return screen_capture(self.helper, args)
        if tool == "local_tool":
            if str(args.get("name") or "") != "desktop_control":
                raise ValueError(f"local tool '{args.get('name')}' is not available on this machine")
            return desktop_control(self.helper, args.get("arguments") or {})
        raise ValueError(f"'{tool}' is not available on this machine")

    def _work(self, ws: WebSocket, frame: dict) -> None:
        call_id = frame.get("id")
        try:
            payload = self.handle(str(frame.get("tool") or ""), frame.get("args") or {})
            out = {"type": "result", "id": call_id, "ok": True, "payload": payload}
        except Exception as exc:  # reported to the caller, never fatal
            out = {"type": "result", "id": call_id, "ok": False, "error": f"{exc}"}
        try:
            ws.send_json(out)
        except Exception:
            pass

    def serve_once(self) -> str:
        """Connect and serve until the link drops. Returns why it ended."""
        base = self.cfg["server"].rstrip("/")
        url = ("wss://" if base.startswith("https") else "ws://") + base.split("://", 1)[1] + "/device/ws"
        ws = WebSocket(url, {"Authorization": f"Bearer {self.cfg['token']}"})
        self.ws = ws
        ws.send_json(self.hello())
        stop = threading.Event()

        def beat():
            while not stop.wait(HEARTBEAT_S):
                try:
                    ws.send_json({"type": "heartbeat"})
                except Exception:
                    return

        threading.Thread(target=beat, daemon=True).start()
        try:
            while True:
                frame = ws.recv_json()
                kind = frame.get("type")
                if kind == "call":
                    threading.Thread(target=self._work, args=(ws, frame), daemon=True).start()
                elif kind == "hello_ack":
                    log("connected as", frame.get("device_id"), "to", base)
                elif kind == "error":
                    return str(frame.get("error") or "refused")
        except WsClosed as exc:
            return str(exc)
        except (OSError, ssl.SSLError) as exc:
            return f"{type(exc).__name__}: {exc}"
        finally:
            stop.set()
            ws.close()

    def run_forever(self) -> int:
        delay = 2.0
        while True:
            started = time.monotonic()
            try:
                why = self.serve_once()
            except WsClosed as exc:
                why = str(exc)
            except Exception as exc:
                why = f"{type(exc).__name__}: {exc}"
            if "revoked" in why or "not recognised" in why or " 401" in why or "4401" in why:
                log("this machine's key is no longer accepted; stopping:", why)
                return 2
            if time.monotonic() - started > 60:
                delay = 2.0
            log("disconnected:", why, f"- retrying in {int(delay)}s")
            time.sleep(delay)
            delay = min(delay * 2, 60.0)


# ------------------------------------------------------------------ join

def join(server: str, code: str, name: str | None) -> int:
    server = server.rstrip("/")
    body = json.dumps({"code": code.strip(), "name": name or socket.gethostname(), "platform": plat(),
                       "host_id": host_id()}).encode()
    req = urllib.request.Request(server + "/device/enroll", data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            got = json.loads(res.read().decode())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        log(f"join refused ({exc.code}): {detail}")
        return 1
    except Exception as exc:
        log(f"could not reach {server}: {exc}")
        return 1
    save_config({"server": server, "token": got["token"], "device_id": got["device_id"], "name": got.get("name") or name})
    log("joined as", got.get("name"), "- config written to", config_path())
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="aanya_agent")
    sub = ap.add_subparsers(dest="cmd", required=True)
    j = sub.add_parser("join")
    j.add_argument("--server", required=True)
    j.add_argument("--code", required=True)
    j.add_argument("--name")
    sub.add_parser("run")
    ns = ap.parse_args(argv)
    if ns.cmd == "join":
        return join(ns.server, ns.code, ns.name)
    cfg = load_config()
    if not cfg.get("token") or not cfg.get("server"):
        log("not joined yet: run `aanya_agent.py join --server ... --code ...` first")
        return 1
    return Agent(cfg).run_forever()


if __name__ == "__main__":
    sys.exit(main())
