"""Keep track of the processes aanya's work starts, and clean up what's left.

A coding agent or a shell command often starts things of its own (a dev
server, a watcher, a build, `nohup … &`) that outlive the step that started
them. Once their parent exits they are reparented to launchd/init and keep
using CPU and memory with nobody looking after them.

How:
* Every process started while a tool runs is tagged through its environment
  (AANYA_RUN=<run id>, AANYA_OWNER=<this process>). Children inherit it, so a
  process stays identifiable after its parent is gone. (macOS hides the
  environment of system binaries like `sleep`; those are also tracked by
  following parent links while they still exist.)
* A background scan (every 20 s) records what it sees in a small ledger
  (~/.aanya/proc_ledger.json, pid + start time, so a reused pid never matches).
* A process whose run has ended — that run finished, or the aanya process that
  started it is gone (a restart) — is stopped: SIGTERM, then SIGKILL. Zombie
  children of this process are reaped.
* Kept on purpose: anything the person or aanya marked keep (`processes`
  tool), anything started under `service()` (aanya's own background services:
  the watcher daemon, a meeting recorder, …), anything started outside a tool
  (apps opened with `open`, launchd, the browser).

`AANYA_PROC_GUARD=0` turns the cleanup off (tracking still lists processes).
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

LEDGER = Path.home() / ".aanya" / "proc_ledger.json"
SCAN_SECONDS = 20.0
TERM_GRACE_SECONDS = 3.0
MAX_LEDGER = 2000
_TAG_RE = re.compile(r"(?:^|\s)AANYA_RUN=([A-Za-z0-9_-]+)")
_OWNER_RE = re.compile(r"(?:^|\s)AANYA_OWNER=(\d+)")

_run: contextvars.ContextVar[str | None] = contextvars.ContextVar("aanya_proc_run", default=None)
_tagging: contextvars.ContextVar[bool] = contextvars.ContextVar("aanya_proc_tagging", default=False)

_lock = threading.RLock()
_active: dict[str, str] = {}          # run id → label
_ended: dict[str, float] = {}         # run id → when it ended
_ledger: dict[str, dict] = {}         # "pid:start" → {pid, start, run, owner, cmd, keep, first}
_loaded = False
_installed = False
_thread: threading.Thread | None = None
reaped: list[dict] = []               # recent cleanups, newest last (for the tool)


def enabled() -> bool:
    return os.environ.get("AANYA_PROC_GUARD", "1").strip().lower() not in ("0", "off", "false", "no")


# ── runs ────────────────────────────────────────────────────────────────────

def begin_run(label: str = "") -> tuple[str, contextvars.Token]:
    rid = uuid.uuid4().hex[:12]
    with _lock:
        _active[rid] = (label or "")[:120]
    _ensure_started()
    return rid, _run.set(rid)


def end_run(rid: str, token=None) -> None:
    if token is not None:
        try:
            _run.reset(token)
        except Exception:
            pass
    with _lock:
        _active.pop(rid, None)
        _ended[rid] = time.time()
    # Give things that are exiting on their own a moment, then clean up.
    if enabled():
        t = threading.Timer(2.0, lambda: _safe_scan())
        t.daemon = True
        t.start()


def current_run() -> str | None:
    return _run.get()


@contextlib.contextmanager
def tool_scope():
    """Processes started inside this block belong to the current run."""
    token = _tagging.set(True)
    try:
        yield
    finally:
        _tagging.reset(token)


@contextlib.contextmanager
def service():
    """Processes started inside this block are meant to keep running."""
    token = _tagging.set(False)
    try:
        yield
    finally:
        _tagging.reset(token)


def _tag_for_spawn() -> str | None:
    if not _tagging.get():
        return None
    return _run.get()


# ── Popen hook ──────────────────────────────────────────────────────────────

def install() -> None:
    """Tag processes started during a tool call. Idempotent."""
    global _installed
    if _installed:
        return
    import inspect

    orig_init = subprocess.Popen.__init__
    params = list(inspect.signature(getattr(orig_init, "__wrapped__", orig_init)).parameters)
    env_pos = params.index("env") - 1 if "env" in params else None

    def _popen_init(self, *args, **kwargs):
        rid = _tag_for_spawn()
        if rid is not None and _own_detached_helper(args, kwargs):
            rid = None  # aanya's own background helper (watcher daemon, …)
        if rid is not None:
            args = list(args)
            positional = env_pos is not None and len(args) > env_pos and "env" not in kwargs
            given = args[env_pos] if positional else kwargs.get("env")
            if given is None:
                given = _base_env()
            env = dict(given)
            env["AANYA_RUN"] = rid
            env["AANYA_OWNER"] = str(os.getpid())
            if positional:
                args[env_pos] = env
            else:
                kwargs["env"] = env
        return orig_init(self, *args, **kwargs)

    _popen_init.__wrapped__ = orig_init  # type: ignore[attr-defined]
    subprocess.Popen.__init__ = _popen_init  # type: ignore[method-assign]
    _installed = True


def _own_detached_helper(args, kwargs) -> bool:
    """`python -m orchestrator…` started detached: one of aanya's own
    background services, meant to outlive the step that started it."""
    if not kwargs.get("start_new_session"):
        return False
    argv = args[0] if args else kwargs.get("args")
    if not isinstance(argv, (list, tuple)) or len(argv) < 3:
        return False
    return str(argv[0]) == sys.executable and argv[1] == "-m" and str(argv[2]).startswith("orchestrator.")


def _base_env() -> dict:
    # Under per-user isolation a child gets the caller's view of the
    # environment (credentials.py); keep that, only add the tag.
    try:
        from . import credentials

        if credentials.isolation_active():
            child = credentials._child_env_for_current()  # noqa: SLF001
            if child is not None:
                return dict(child)
    except Exception:
        pass
    return dict(os.environ)


# ── scanning ────────────────────────────────────────────────────────────────

def _ps() -> list[dict]:
    """Every process: pid, ppid, stat, start time, command (+ env when visible)."""
    try:
        if sys.platform == "darwin":
            out = subprocess.run(
                ["ps", "-axE", "-ww", "-o", "pid=,ppid=,stat=,lstart=,%cpu=,command="],
                capture_output=True, text=True, timeout=10,
            ).stdout
        else:
            out = subprocess.run(
                ["ps", "-ax", "-ww", "-o", "pid=,ppid=,stat=,lstart=,%cpu=,args="],
                capture_output=True, text=True, timeout=10,
            ).stdout
    except Exception:
        return []
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 9)
        if len(parts) < 10 or not parts[0].isdigit():
            continue
        pid, ppid, stat = int(parts[0]), int(parts[1]), parts[2]
        start = " ".join(parts[3:8])
        try:
            cpu = float(parts[8])
        except ValueError:
            cpu = 0.0
        rest = parts[9]
        env = rest
        if sys.platform != "darwin":
            try:
                env = Path(f"/proc/{pid}/environ").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
            except Exception:
                env = ""
        rows.append({"pid": pid, "ppid": ppid, "stat": stat, "start": start, "cpu": cpu,
                     "cmd": rest[:300], "env": env})
    return rows


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _load() -> None:
    global _loaded
    if _loaded:
        return
    _loaded = True
    try:
        data = json.loads(LEDGER.read_text())
        if isinstance(data, dict):
            _ledger.update({k: v for k, v in data.items() if isinstance(v, dict)})
    except Exception:
        pass


def _save() -> None:
    try:
        LEDGER.parent.mkdir(parents=True, exist_ok=True)
        items = sorted(_ledger.items(), key=lambda kv: kv[1].get("first", 0))[-MAX_LEDGER:]
        tmp = LEDGER.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(items)))
        tmp.replace(LEDGER)
    except Exception:
        pass


def _run_over(entry: dict) -> bool:
    """Whether the run that started this process is finished."""
    owner = int(entry.get("owner") or 0)
    rid = entry.get("run")
    if owner and owner != os.getpid():
        return not _alive(owner)  # another aanya's work: only once it is gone
    with _lock:
        return rid not in _active


def scan() -> list[dict]:
    """Record tagged processes, reap zombies, stop leftovers of ended runs.
    Returns what was stopped this time."""
    rows = _ps()
    if not rows:
        return []
    me = os.getpid()
    by_pid = {r["pid"]: r for r in rows}
    children: dict[int, list[int]] = {}
    for r in rows:
        children.setdefault(r["ppid"], []).append(r["pid"])

    stopped: list[dict] = []
    with _lock:
        _load()
        seen_keys = set()
        # 1. Tagged processes (env visible), and untagged descendants of them.
        for r in rows:
            m = _TAG_RE.search(r["env"])
            o = _OWNER_RE.search(r["env"])
            if not m or not o:
                continue
            _record(r, m.group(1), int(o.group(1)), seen_keys)
            stack = list(children.get(r["pid"], []))
            while stack:
                c = by_pid.get(stack.pop())
                if not c:
                    continue
                if not _TAG_RE.search(c["env"]):
                    _record(c, m.group(1), int(o.group(1)), seen_keys)
                stack.extend(children.get(c["pid"], []))
        # 2. Zombie children of this process: collect them.
        for r in rows:
            if r["ppid"] == me and "Z" in r["stat"]:
                try:
                    os.waitpid(r["pid"], os.WNOHANG)
                except Exception:
                    pass
        # 3. Forget ledger entries whose process is gone (pid + start time).
        for key in list(_ledger):
            e = _ledger[key]
            row = by_pid.get(int(e["pid"]))
            if row is None or row["start"] != e["start"]:
                _ledger.pop(key, None)
        # 4. Leftovers of runs that are over.
        if enabled():
            for key, e in list(_ledger.items()):
                if e.get("keep") or not _run_over(e):
                    continue
                pid = int(e["pid"])
                if pid in (me, 1) or pid == os.getppid():
                    continue
                if _is_app(e.get("cmd", "")):
                    continue  # never close someone's app, whatever it inherited
                if _stop(pid, e["start"], by_pid):
                    info = {"pid": pid, "cmd": e.get("cmd", ""), "run": e.get("run"),
                            "label": e.get("label", ""), "at": time.time()}
                    stopped.append(info)
                    reaped.append(info)
                    _ledger.pop(key, None)
            del reaped[:-50]
        # Ended runs are remembered a while for bookkeeping only.
        cutoff = time.time() - 3600
        for rid in [k for k, t in _ended.items() if t < cutoff]:
            _ended.pop(rid, None)
        _save()
    if stopped:
        _report(stopped)
    return stopped


def _record(row: dict, rid: str, owner: int, seen: set) -> None:
    key = f"{row['pid']}:{row['start']}"
    seen.add(key)
    e = _ledger.get(key)
    if e is None:
        _ledger[key] = {
            "pid": row["pid"], "start": row["start"], "run": rid, "owner": owner,
            "cmd": row["cmd"][:200], "keep": False, "first": time.time(),
            "label": _active.get(rid, ""),
        }
    else:
        e["cpu"] = row["cpu"]


_APP_RE = re.compile(r"\.app/Contents/(MacOS|Frameworks)/")


def _is_app(cmd: str) -> bool:
    """A regular Mac app (or one of its helpers). Electron-based CLIs a task
    runs (a dev Electron) are still apps here: closing an app is never ours to do."""
    cmd = cmd or ""
    if not _APP_RE.search(cmd):
        return False
    # Interpreters packaged as bundles (python.org Python) and a project's own
    # dev Electron build are programs a task ran, not apps.
    exe = cmd.split(" --", 1)[0]
    if "/Python.app/" in exe or "/node_modules/" in exe:
        return False
    return True


def _stop(pid: int, start: str, by_pid: dict) -> bool:
    row = by_pid.get(pid)
    if row is None or row["start"] != start:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except Exception:
        return False
    deadline = time.time() + TERM_GRACE_SECONDS
    while time.time() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except Exception:
        pass
    return True


def _report(stopped: list[dict]) -> None:
    names = ", ".join(sorted({(s["cmd"].split() or ["?"])[0].rsplit("/", 1)[-1] for s in stopped}))
    line = f"→ cleaned up {len(stopped)} leftover process{'es' if len(stopped) != 1 else ''} from finished work ({names})"
    try:
        from . import ui

        ui.write_line(line)
    except Exception:
        print(line, file=sys.stderr, flush=True)


def _safe_scan() -> None:
    try:
        scan()
    except Exception as exc:
        print(f"[proc_guard] scan failed: {exc}", file=sys.stderr, flush=True)


def _loop() -> None:
    while True:
        _safe_scan()
        time.sleep(SCAN_SECONDS)


def _ensure_started() -> None:
    global _thread
    if _thread is not None:
        return
    with _lock:
        if _thread is not None:
            return
        _thread = threading.Thread(target=_loop, name="aanya-proc-guard", daemon=True)
        _thread.start()


# ── for the processes tool ─────────────────────────────────────────────────

def listing() -> list[dict]:
    scan_rows = {r["pid"]: r for r in _ps()}
    out = []
    with _lock:
        _load()
        for e in sorted(_ledger.values(), key=lambda x: x.get("first", 0)):
            row = scan_rows.get(int(e["pid"]))
            if row is None or row["start"] != e["start"]:
                continue
            out.append({
                "pid": e["pid"], "command": e.get("cmd", ""), "cpu": row["cpu"],
                "keep": bool(e.get("keep")), "work": e.get("label") or e.get("run"),
                "finished": _run_over(e),
                "orphaned": row["ppid"] == 1,
            })
    return out


def keep(pid: int, on: bool = True) -> bool:
    with _lock:
        _load()
        hit = False
        for e in _ledger.values():
            if int(e["pid"]) == int(pid):
                e["keep"] = bool(on)
                hit = True
        if hit:
            _save()
        return hit


def stop(pid: int) -> bool:
    rows = {r["pid"]: r for r in _ps()}
    with _lock:
        _load()
        for key, e in list(_ledger.items()):
            if int(e["pid"]) == int(pid):
                ok = _stop(int(pid), e["start"], rows)
                if ok:
                    _ledger.pop(key, None)
                    _save()
                return ok
    return False
