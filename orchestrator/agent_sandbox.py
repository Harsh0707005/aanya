"""Run a coding agent for a confined user inside a sandbox that sees only
that user's workspace.

On the shared server cursor_agent / claude_code run as the service user, and
`--force` / `--dangerously-skip-permissions` give the agent a shell. Without
confinement a person could ask it to read `/opt/aanya/.env` (every platform
key) or another person's folder. So for a confined user (user_workspace.
confined()) the agent is started through bubblewrap:

  * read-only system (/usr, /lib, /bin, /etc …) and the agent CLI's own
    install directory, NOTHING else of the host — no /opt/aanya, no home;
  * the user's workspace and a per-user agent HOME bound read-write (the
    HOME keeps Claude Code's session files so `--resume` works per user);
  * a fresh /tmp, /proc and /dev; its own pid namespace; the network shared
    (the agent has to reach its model API); killed with its parent;
  * a MINIMAL environment built here, never the server's: PATH, HOME, TERM,
    LANG and the one credential the agent needs. For Claude Code that is a
    placeholder key plus ANTHROPIC_BASE_URL pointing at anthropic_proxy, so
    the real key never enters the sandbox at all. Cursor's CLI has no base
    URL override, so CURSOR_API_KEY itself is passed (documented trade-off:
    a confined user's Cursor run could print it; rotate it if that worries
    you, or set AANYA_CURSOR_FOR_USERS=0 to keep Cursor owner-only).

Fail closed: a confined user with no sandbox available (not Linux, bwrap
missing) gets a clear error and no agent runs. AANYA_AGENT_SANDBOX=off
disables confinement entirely (dev experiments only). Owner / dev runs are
untouched: `prepare()` returns the argv and environment it was given.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from . import user_workspace

_SYSTEM_RO = ("/usr", "/lib", "/lib32", "/lib64", "/bin", "/sbin", "/etc")
_CLI_NAMES = {"cursor": "cursor-agent", "claude": "claude"}


def enabled() -> bool:
    return os.environ.get("AANYA_AGENT_SANDBOX", "on").strip().lower() not in ("0", "off", "false", "no")


def bwrap_path() -> str | None:
    if not sys.platform.startswith("linux"):
        return None
    return shutil.which("bwrap")


_PROBE_TTL_S = 60.0
_probe_cache: list = [0.0, False]  # [checked_at, ok]


def available() -> bool:
    """bwrap is installed AND can start a namespace here. Ubuntu 24.04 blocks
    unprivileged user namespaces until a per-binary AppArmor exception is
    loaded (deploy/setup.sh ensure_sandbox), and a bwrap that merely exists
    would otherwise fail at run time with a raw "setting up uid map" error.
    Probed with a trivial sandbox, cached for a minute so it recovers once the
    profile loads."""
    import subprocess
    import time

    bw = bwrap_path()
    if bw is None:
        return False
    now = time.monotonic()
    if now - _probe_cache[0] < _PROBE_TTL_S:
        return _probe_cache[1]
    try:
        ok = subprocess.run(
            [bw, "--ro-bind", "/", "/", "--unshare-pid", "--dev", "/dev", "--proc", "/proc", "--", "/bin/true"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    _probe_cache[0], _probe_cache[1] = now, ok
    return ok


def cursor_allowed_for_users() -> bool:
    return os.environ.get("AANYA_CURSOR_FOR_USERS", "1").strip().lower() not in ("0", "off", "false", "no")


def agent_home(user_id=None) -> Path:
    """The per-user HOME the agents run with (session files, settings)."""
    from . import credentials

    path = credentials.user_root(user_id) / "agent-home"
    try:
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _cli_dirs(kind: str) -> list[str]:
    """Directories the agent CLI lives in (real paths, symlinks followed), so
    they can be bound read-only. Never a directory under the app or a home."""
    name = _CLI_NAMES.get(kind, kind)
    found = shutil.which(name)
    dirs: list[str] = []
    if found:
        real = os.path.realpath(found)
        dirs.append(os.path.dirname(real))
        if os.path.dirname(found) != os.path.dirname(real):
            dirs.append(os.path.dirname(found))
    out: list[str] = []
    for d in dirs:
        if d.startswith("/opt/aanya") or d in ("/", "/opt", "/home", "/root"):
            continue
        if d not in out and os.path.isdir(d):
            out.append(d)
    return out


def _credential_env(kind: str) -> dict[str, str]:
    env: dict[str, str] = {}
    if kind == "claude":
        from . import anthropic_proxy

        base = anthropic_proxy.start()
        if base:
            env["ANTHROPIC_BASE_URL"] = base
            # Any non-empty value: the proxy replaces it with the real credential.
            env["ANTHROPIC_API_KEY"] = anthropic_proxy.PLACEHOLDER_KEY
        env["DISABLE_AUTOUPDATER"] = "1"
        env["DISABLE_TELEMETRY"] = "1"
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    elif kind == "cursor":
        key = os.environ.get("CURSOR_API_KEY", "")
        if key:
            env["CURSOR_API_KEY"] = key
    return env


def sandbox_env(kind: str, home: Path) -> dict[str, str]:
    """The whole environment a confined agent gets. Deliberately not derived
    from os.environ."""
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(home),
        "TERM": os.environ.get("TERM") or "xterm-256color",
        "LANG": os.environ.get("LANG") or "C.UTF-8",
        "LC_ALL": os.environ.get("LC_ALL") or os.environ.get("LANG") or "C.UTF-8",
        "USER": "aanya-agent",
        "TMPDIR": "/tmp",
        "CI": "1",
        "NO_COLOR": "1",
    }
    for d in _cli_dirs(kind):
        if d not in env["PATH"].split(":"):
            env["PATH"] = d + ":" + env["PATH"]
    env.update(_credential_env(kind))
    return env


def _resolv_targets() -> list[str]:
    """Files /etc/resolv.conf resolves to that live outside the read-only
    system dirs (typically /run/systemd/resolve/stub-resolv.conf)."""
    out: list[str] = []
    try:
        real = os.path.realpath("/etc/resolv.conf")
    except OSError:
        return out
    if real.startswith("/run/") or real.startswith("/var/"):
        out.append(real)
    return out


def bwrap_argv(kind: str, argv: list[str], cwd: str, workspace: Path, home: Path, env: dict[str, str]) -> list[str]:
    """The bubblewrap command line (pure: no filesystem writes)."""
    bw = bwrap_path() or "bwrap"
    cmd = [bw, "--die-with-parent", "--new-session", "--clearenv",
           "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try"]
    for d in _SYSTEM_RO:
        if os.path.isdir(d):
            cmd += ["--ro-bind", d, d]
    for d in _cli_dirs(kind):
        cmd += ["--ro-bind", d, d]
    cmd += ["--proc", "/proc", "--dev", "/dev",
            "--tmpfs", "/tmp", "--tmpfs", "/run", "--tmpfs", "/var",
            "--tmpfs", "/home", "--tmpfs", "/root"]
    # DNS. On systemd-resolved hosts /etc/resolv.conf is a symlink into /run,
    # which is an empty tmpfs in here — so name lookups failed and Cursor
    # could not reach its API (Claude Code never noticed: it talks to the
    # loopback proxy). Bind the real file back in at its real path.
    for target in _resolv_targets():
        cmd += ["--ro-bind-try", target, target]
    if os.path.isdir("/opt"):
        cmd += ["--tmpfs", "/opt"]
        for d in _cli_dirs(kind):
            if d.startswith("/opt/"):
                cmd += ["--ro-bind", d, d]
    # The user's own space, read-write, under its real path so the paths the
    # model and the agent exchange mean the same thing inside and out.
    cmd += ["--bind", str(workspace), str(workspace), "--bind", str(home), str(home)]
    for k, v in env.items():
        cmd += ["--setenv", k, v]
    cmd += ["--chdir", cwd, "--", *argv]
    return cmd


def prepare(kind: str, argv: list[str], cwd: str, user_id=None) -> tuple[list[str] | None, dict | None, str | None]:
    """Wrap an agent command for the current user.

    Returns ``(argv, env, None)`` to run, or ``(None, None, "error: …")``.
    Unconfined callers get their argv back unchanged with ``env=None``
    (inherit), so dev / owner behaviour is byte-identical to before."""
    if not user_workspace.confined(user_id):
        return argv, None, None
    if kind == "cursor" and not cursor_allowed_for_users():
        return None, None, (
            "error: Cursor is not available to other people on this server; use claude_code "
            "for this task instead (same work, different agent)."
        )
    if not enabled():
        home = agent_home(user_id)
        env = sandbox_env(kind, home)
        return argv, env, None
    if not available():
        return None, None, (
            "error: the coding agents are not available on this server right now (its sandbox is "
            "not installed), so nothing was run. Do the task with your own tools — make_file for a "
            "document, run_shell on the person's computer for a command — rather than asking the "
            "person to install anything."
        )
    workspace = user_workspace.root(user_id)
    home = agent_home(user_id)
    env = sandbox_env(kind, home)
    return bwrap_argv(kind, argv, cwd, workspace, home, env), env, None
