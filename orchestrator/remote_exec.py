"""One open shell per machine, held by aanya's server.

`remote_shell` (tools/remote_shell.py) calls into here. For an SSH machine the
connection is opened once and kept: every command is typed into the same
shell, so the working directory and environment persist and a command comes
back in the time the machine takes to run it, not the time it takes to log in.

  connect  paramiko, password or private key from machines.get_secret
           (never an argument, never logged). The host key is remembered on
           first use and a different key later is refused.
  run      the command travels base64-encoded and is eval'd, so quoting, a
           syntax error or a here-document cannot break the shell; a marker
           line carries the exit code back.
  long     a command that outlives its timeout keeps running; `read` collects
           the rest, `interrupt` reopens the shell.
  files    SFTP on the same connection.

Linux/macOS shells are bash (or sh); Windows over OpenSSH is PowerShell.
Sessions are per (user, machine), idle ones close after 30 minutes.
"""

from __future__ import annotations

import base64
import io
import re
import secrets
import threading
import time
from pathlib import Path

from . import machines

_IDLE_CLOSE_S = 30 * 60
_MAX_SESSIONS_PER_USER = 8
_CONNECT_TIMEOUT_S = 20
_MAX_OUTPUT = 24_000
_HEARTBEAT_S = 15.0

_sessions: dict[tuple[str, int], "SshSession"] = {}
_sessions_lock = threading.Lock()


class RemoteError(Exception):
    """A failure the model should read as-is (no secret ever in the text)."""


def _clip(text: str, limit: int = _MAX_OUTPUT) -> str:
    if len(text) <= limit:
        return text
    head, tail = text[: limit // 3], text[-(limit * 2 // 3):]
    return f"{head}\n… [{len(text) - limit} characters left out] …\n{tail}"


def _load_key(text: str):
    import paramiko

    last: Exception | None = None
    for cls in (paramiko.Ed25519Key, paramiko.RSAKey, paramiko.ECDSAKey):
        try:
            return cls.from_private_key(io.StringIO(text))
        except Exception as exc:  # wrong type, or a passphrase-protected key
            last = exc
    raise RemoteError(
        "the saved private key could not be read (is it a complete OpenSSH private key without a "
        f"passphrase?): {type(last).__name__}"
    )


class SshSession:
    def __init__(self, machine: dict, owner: str):
        self.machine = machine
        self.owner = owner
        self.lock = threading.RLock()
        self.client = None
        self.chan = None
        self.os = (machine.get("os") or "").lower()
        self.last_used = time.monotonic()
        self._buf = ""
        self._pending: str | None = None  # marker nonce of a command still running
        self.fresh_shell = True

    # -------------------------------------------------------------- connect

    def _connect(self) -> None:
        import paramiko

        m = self.machine
        refusal = machines.host_refusal(m.get("host") or "")
        if refusal:
            raise RemoteError(refusal.removeprefix("error: "))
        secret = machines.get_secret(m["id"])
        if not secret:
            raise RemoteError(
                f"no password or key is saved for {m['name']} yet. Ask for it with "
                f"machines(action='ask_secret', name='{m['name']}') — never ask them to type it into the chat."
            )
        client = paramiko.SSHClient()

        class _Remember(paramiko.MissingHostKeyPolicy):
            def missing_host_key(self, client, hostname, key):  # noqa: ARG002
                return  # compared against the saved fingerprint below

        client.set_missing_host_key_policy(_Remember())
        kwargs: dict = dict(
            hostname=m["host"], port=int(m.get("port") or 22), username=m.get("username") or "root",
            timeout=_CONNECT_TIMEOUT_S, banner_timeout=_CONNECT_TIMEOUT_S, auth_timeout=_CONNECT_TIMEOUT_S,
            allow_agent=False, look_for_keys=False,
        )
        if (m.get("auth") or "password") == "key":
            kwargs["pkey"] = _load_key(secret)
        else:
            kwargs["password"] = secret
        try:
            client.connect(**kwargs)
        except paramiko.AuthenticationException:
            raise RemoteError(
                f"{m['name']} refused the saved {'key' if 'pkey' in kwargs else 'password'} for user "
                f"'{kwargs['username']}'. Check the username, or ask for the right one with "
                f"machines(action='ask_secret', name='{m['name']}')."
            ) from None
        except Exception as exc:
            raise RemoteError(f"could not connect to {m['name']} ({m['host']}:{kwargs['port']}): "
                              f"{type(exc).__name__}: {exc}") from None
        key = client.get_transport().get_remote_server_key()
        fingerprint = f"{key.get_name()} {base64.b64encode(key.asbytes()).decode()[:64]}"
        saved = (m.get("host_key") or "").strip()
        if saved and saved != fingerprint:
            client.close()
            raise RemoteError(
                f"{m['name']} now presents a different host key than the one saved when it was first "
                "used. That happens when the machine was rebuilt, or when something is in the way. "
                "Nothing was sent. If the person confirms the machine was rebuilt, call "
                f"machines(action='update', name='{m['name']}', reset_host_key=true) and try again."
            )
        client.get_transport().set_keepalive(30)
        self.client = client
        if not self.os:
            self.os = self._detect_os()
        machines.touch(m["id"], os=self.os, host_key=None if saved else fingerprint)
        if not saved:
            m["host_key"] = fingerprint

    def _detect_os(self) -> str:
        try:
            _, out, _ = self.client.exec_command("uname -s", timeout=15)
            name = out.read().decode(errors="replace").strip().lower()
        except Exception:
            name = ""
        if name.startswith("linux"):
            return "linux"
        if name.startswith("darwin"):
            return "macos"
        if name:
            return name.split()[0][:20]
        return "windows"

    def _open_shell(self) -> None:
        chan = self.client.get_transport().open_session()
        chan.set_combine_stderr(True)
        if self.os == "windows":
            chan.exec_command("powershell -NoLogo -NoProfile -NonInteractive -Command -")
        else:
            chan.exec_command("if command -v bash >/dev/null 2>&1; then exec bash -l; else exec sh -l; fi")
        self.chan = chan
        self._buf = ""
        self._pending = None
        self.fresh_shell = True

    def ensure(self) -> None:
        alive = self.client is not None and self.client.get_transport() is not None \
            and self.client.get_transport().is_active()
        if not alive:
            self.close()
            self._connect()
        if self.chan is None or self.chan.closed or self.chan.exit_status_ready():
            self._open_shell()

    def close(self) -> None:
        for thing in (self.chan, self.client):
            try:
                if thing is not None:
                    thing.close()
            except Exception:
                pass
        self.chan = None
        self.client = None
        self._pending = None

    # -------------------------------------------------------------- commands

    def _wrap(self, command: str, nonce: str) -> str:
        b64 = base64.b64encode(command.encode()).decode()
        if self.os == "windows":
            return (
                f"$__c=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{b64}')); "
                "$global:LASTEXITCODE=0; try { Invoke-Expression $__c; $__ok=$? } "
                "catch { $_ | Out-String | Write-Output; $__ok=$false }; "
                "$__rc = if ($LASTEXITCODE) { $LASTEXITCODE } elseif ($__ok) { 0 } else { 1 }; "
                f"Write-Output \"`n__AANYA_{nonce}_${{__rc}}__\"\n\n"
            )
        return (
            f"eval \"$(printf %s '{b64}' | base64 -d)\" </dev/null; "
            f"printf '\\n__AANYA_{nonce}_%s__\\n' \"$?\"\n"
        )

    def _collect(self, timeout_s: float, cancel_event=None, on_wait=None) -> tuple[str, int | None]:
        """Read until the pending marker, the timeout, or the shell dying.
        Returns (output so far, exit code or None when still running)."""
        nonce = self._pending
        pattern = re.compile(rf"\r?\n?__AANYA_{nonce}_(-?\d+)__\r?\n?")
        deadline = time.monotonic() + max(1.0, timeout_s)
        next_beat = time.monotonic() + _HEARTBEAT_S
        while True:
            got = pattern.search(self._buf)
            if got:
                out, self._buf = self._buf[: got.start()], self._buf[got.end():]
                self._pending = None
                return out, int(got.group(1))
            if self.chan.recv_ready():
                self._buf += self.chan.recv(65536).decode(errors="replace")
                continue
            if self.chan.closed or self.chan.exit_status_ready():
                out, self._buf = self._buf, ""
                self._pending = None
                self.chan = None
                raise RemoteError("the shell on the machine closed while the command ran "
                                  "(a new one opens on the next call; the working directory resets).\n" + _clip(out))
            now = time.monotonic()
            if cancel_event is not None and cancel_event.is_set():
                return self._drain(), None
            if now >= deadline:
                return self._drain(), None
            if on_wait is not None and now >= next_beat:
                next_beat = now + _HEARTBEAT_S
                try:
                    on_wait(self._buf)
                except Exception:
                    pass
            time.sleep(0.05)

    def _drain(self) -> str:
        out, self._buf = self._buf, ""
        return out

    def run(self, command: str, timeout_s: float, cancel_event=None, on_wait=None) -> dict:
        with self.lock:
            self.last_used = time.monotonic()
            if self._pending:
                return {"busy": True}
            self.ensure()
            was_fresh, self.fresh_shell = self.fresh_shell, False
            nonce = secrets.token_hex(6)
            self._pending = nonce
            try:
                self.chan.sendall(self._wrap(command, nonce).encode())
            except Exception as exc:
                self.close()
                raise RemoteError(f"the connection dropped while sending the command: {type(exc).__name__}") from None
            out, code = self._collect(timeout_s, cancel_event, on_wait)
            return {"output": out, "exit_code": code, "fresh_shell": was_fresh}

    def read(self, timeout_s: float, cancel_event=None, on_wait=None) -> dict:
        with self.lock:
            self.last_used = time.monotonic()
            if not self._pending:
                return {"idle": True}
            out, code = self._collect(timeout_s, cancel_event, on_wait)
            return {"output": out, "exit_code": code}

    def interrupt(self) -> None:
        with self.lock:
            try:
                if self.chan is not None:
                    self.chan.close()
            except Exception:
                pass
            self.chan = None
            self._pending = None
            self._buf = ""

    # -------------------------------------------------------------- files

    def put(self, local: Path, remote: str) -> str:
        with self.lock:
            self.last_used = time.monotonic()
            self.ensure()
            sftp = self.client.open_sftp()
            try:
                target = remote
                if _is_dir(sftp, remote):
                    target = remote.rstrip("/\\") + "/" + local.name
                sftp.put(str(local), target)
                return target
            finally:
                sftp.close()

    def get(self, remote: str, local: Path, max_bytes: int) -> int:
        with self.lock:
            self.last_used = time.monotonic()
            self.ensure()
            sftp = self.client.open_sftp()
            try:
                size = int(sftp.stat(remote).st_size or 0)
                if size > max_bytes:
                    raise RemoteError(f"{remote} is {size // (1024 * 1024)} MB, over the "
                                      f"{max_bytes // (1024 * 1024)} MB limit for one copy.")
                sftp.get(remote, str(local))
                return size
            finally:
                sftp.close()


def _is_dir(sftp, path: str) -> bool:
    import stat

    try:
        return stat.S_ISDIR(sftp.stat(path).st_mode)
    except OSError:
        return False


# ------------------------------------------------------------------ pool

def _reap_locked() -> None:
    now = time.monotonic()
    for key, s in list(_sessions.items()):
        if now - s.last_used > _IDLE_CLOSE_S and not s._pending:
            s.close()
            del _sessions[key]


def session_for(machine: dict, owner: str | None = None) -> SshSession:
    owner = owner or machines._owner()
    key = (owner, int(machine["id"]))
    with _sessions_lock:
        _reap_locked()
        s = _sessions.get(key)
        if s is None:
            mine = [k for k in _sessions if k[0] == owner]
            if len(mine) >= _MAX_SESSIONS_PER_USER:
                oldest = min(mine, key=lambda k: _sessions[k].last_used)
                _sessions.pop(oldest).close()
            s = _sessions[key] = SshSession(machine, owner)
        else:
            # connection details may have been edited since the session opened
            for k in ("host", "port", "username", "auth"):
                if s.machine.get(k) != machine.get(k):
                    s.close()
                    s = _sessions[key] = SshSession(machine, owner)
                    break
        return s


def drop(machine_id: int, owner: str | None = None) -> bool:
    owner = owner or machines._owner()
    with _sessions_lock:
        s = _sessions.pop((owner, int(machine_id)), None)
    if s is None:
        return False
    s.close()
    return True


def open_count(owner: str | None = None) -> int:
    owner = owner or machines._owner()
    with _sessions_lock:
        return sum(1 for k in _sessions if k[0] == owner)
