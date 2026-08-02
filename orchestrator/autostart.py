"""`aanya-autostart` — run aanya at login, like a real assistant.

Having to open a terminal and start a process is what makes aanya feel like a
script rather than something that's just *there*. This registers a macOS
**LaunchAgent**, so voice mode starts automatically when you log in, restarts if
it crashes, and needs no terminal at all.

A LaunchAgent (not a LaunchDaemon) is the right mechanism: it runs inside your
GUI login session, which is required both for microphone access and for the
floating HUD to draw. Everything here is reversible with `aanya-autostart
uninstall`.

The awkward part of launchd is that it inherits **nothing** from your shell — no
PATH, no environment, no working directory. A job that works perfectly when you
run it by hand will fail under launchd because `cursor-agent` isn't on PATH or
`.env` can't be found. So install captures the environment it needs at install
time, from the shell you're actually using, rather than guessing.
"""

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

LABEL = "com.aanya.voice"

_REPO_ROOT = Path(__file__).resolve().parents[1]
_PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
_LOG_DIR = Path.home() / "Library" / "Logs" / "aanya"

# Tools aanya shells out to. Their locations are resolved at install time so the
# baked-in PATH matches this machine, instead of hardcoding /opt/homebrew and
# hoping. Missing ones are simply skipped — a machine without cursor-agent
# should still get a working autostart.
_NEEDED_BINARIES = (
    "cursor-agent", "claude", "git", "psql", "afplay",
    "screencapture", "osascript", "say", "open",
)

# Always present, and launchd's own default PATH is narrower than this.
_BASE_PATH_DIRS = ("/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")

# macOS guards these with TCC. Your terminal has been granted access, so
# running by hand works — but a launchd agent inherits none of that and gets
# EPERM on the very first read, before Python even finishes starting. This is
# a restriction, not a bug, and it has to be surfaced at install time rather
# than discovered later in a log file.
_TCC_PROTECTED = ("Desktop", "Documents", "Downloads")


def _venv_bin() -> Path:
    """The directory holding the installed `aanya-voice` script.

    Derived from the running interpreter so this works whatever the venv is
    called or wherever it lives."""
    return Path(sys.executable).parent


def _executable() -> Path:
    return _venv_bin() / "aanya-voice"


def _build_path() -> str:
    """PATH for the agent: every directory that actually contains a tool aanya
    uses on THIS machine, plus the venv and the standard locations."""
    dirs: list[str] = [str(_venv_bin())]
    for name in _NEEDED_BINARIES:
        found = shutil.which(name)
        if found:
            parent = str(Path(found).parent)
            if parent not in dirs:
                dirs.append(parent)
    for d in _BASE_PATH_DIRS:
        if d not in dirs:
            dirs.append(d)
    return ":".join(dirs)


def _plist() -> dict:
    return {
        "Label": LABEL,
        "ProgramArguments": [str(_executable())],
        # So python-dotenv finds .env, and relative paths behave as they do
        # when you run it by hand.
        "WorkingDirectory": str(_REPO_ROOT),
        "EnvironmentVariables": {"PATH": _build_path(), "HOME": str(Path.home())},
        "RunAtLoad": True,
        # Restart if it crashes, but NOT if it exited cleanly — otherwise
        # stopping it deliberately would be impossible.
        "KeepAlive": {"SuccessfulExit": False},
        # Interactive keeps launchd from throttling it like a batch job, and
        # Aqua ties it to the GUI login session (needed for mic + the HUD).
        "ProcessType": "Interactive",
        "LimitLoadToSessionType": "Aqua",
        # If it can't start (e.g. blocked by TCC), retry slowly rather than
        # spinning and filling the log.
        "ThrottleInterval": 30,
        "StandardOutPath": str(_LOG_DIR / "voice.log"),
        "StandardErrorPath": str(_LOG_DIR / "voice.log"),
    }


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _launchctl(*args, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["launchctl", *args], capture_output=True, text=True, check=check
    )


def _agent_pid() -> str | None:
    """The pid launchd currently has for our job, if it is running."""
    result = _launchctl("print", f"{_domain()}/{LABEL}")
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("pid = "):
            return stripped.split("=", 1)[1].strip()
    return None


def _already_running_elsewhere() -> bool:
    """A copy started BY HAND would fight this one for the microphone.

    Excludes the launchd job's own process — otherwise every re-install
    would warn about the previous agent it is in the middle of replacing,
    which is both wrong and alarming."""
    result = subprocess.run(
        ["pgrep", "-f", "aanya-voice"], capture_output=True, text=True
    )
    ours = {str(os.getpid()), _agent_pid() or ""}
    return any(pid for pid in result.stdout.split() if pid and pid not in ours)


def protected_location() -> str | None:
    """The TCC-protected folder this project sits in, if any."""
    home = Path.home()
    try:
        relative = _REPO_ROOT.relative_to(home)
    except ValueError:
        return None
    first = relative.parts[0] if relative.parts else ""
    return first if first in _TCC_PROTECTED else None


def install() -> int:
    exe = _executable()
    if not exe.exists():
        print(f"error: {exe} not found — run `pip install -e .` first.", file=sys.stderr)
        return 1

    # Sample this BEFORE bootstrapping: RunAtLoad starts the agent
    # immediately, and checking afterwards just finds that new process.
    conflicting = _already_running_elsewhere()

    _LOG_DIR.mkdir(parents=True, exist_ok=True)
    _PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _PLIST_PATH.open("wb") as fh:
        plistlib.dump(_plist(), fh)

    # Replace any previous registration rather than erroring on a re-install.
    _launchctl("bootout", f"{_domain()}/{LABEL}")
    result = _launchctl("bootstrap", _domain(), str(_PLIST_PATH))
    if result.returncode != 0:
        # Older launchctl, or an odd session: fall back to the legacy verb.
        result = _launchctl("load", "-w", str(_PLIST_PATH))
    if result.returncode != 0:
        print(f"error: launchctl refused the job: {result.stderr.strip()}", file=sys.stderr)
        return 1

    # Verify rather than assume. Whether this works depends on TCC permissions
    # that the installing process (running under your terminal, with its own
    # grants) cannot see — so the only honest check is to start it and look.
    started, detail = _wait_until_running()
    if started:
        print(f"aanya now starts automatically at login  (pid {detail}).")
        print(f"logs: {_LOG_DIR / 'voice.log'}")
        print("say \u201caanya\u201d to try it \u2014 no terminal needed.")
        if conflicting:
            print(
                "\nnote: another aanya-voice was already running (probably one you\n"
                "started in a terminal). Two copies fight over the microphone \u2014 quit it."
            )
        print("\nstop it with:  aanya-autostart uninstall")
        return 0

    print(f"installed, but it did not stay running: {detail}", file=sys.stderr)
    folder = protected_location()
    if folder:
        print(
            f"\nMost likely cause: this project lives in ~/{folder}, which macOS\n"
            f"protects. A launchd agent has no access there and dies before Python\n"
            f"finishes starting (PermissionError on .venv/pyvenv.cfg). Either:\n"
            f"  1. Grant Full Disk Access to:\n"
            f"       {Path(sys.executable).resolve()}\n"
            f"     System Settings > Privacy & Security > Full Disk Access > +\n"
            f"     (Cmd+Shift+G in the picker to paste that path), then re-run install.\n"
            f"  2. Or move the project somewhere unprotected (e.g. ~/aanya).",
            file=sys.stderr,
        )
    print(f"\nfull log: {_LOG_DIR / 'voice.log'}", file=sys.stderr)
    return 1


def _wait_until_running(timeout: float = 10.0) -> tuple[bool, str]:
    """Poll launchctl until the job reports a live pid, or give up.

    RunAtLoad means bootstrap returns before the process has actually got
    anywhere, so checking immediately would call a job that crashes half a
    second later a success."""
    import time

    deadline = time.time() + timeout
    last = "no response from launchctl"
    while time.time() < deadline:
        result = _launchctl("print", f"{_domain()}/{LABEL}")
        if result.returncode == 0:
            fields = {}
            for line in result.stdout.splitlines():
                stripped = line.strip()
                for key in ("pid = ", "last exit code = "):
                    if stripped.startswith(key):
                        fields[key.strip(" =")] = stripped.split("=", 1)[1].strip()
            if "pid" in fields:
                return True, fields["pid"]
            exit_code = fields.get("last exit code")
            if exit_code and exit_code not in ("0", "(never exited)"):
                last = f"exited with code {exit_code}"
        time.sleep(0.5)
    return False, last


    return 0


def link(target_dir: Path | None = None) -> int:
    """Symlink the aanya commands into a directory already on PATH.

    Everything lives in a project-local venv, so `aanya-autostart` (and
    `aanya`, `aanya-chat`, ...) only resolve with the venv activated or via its
    full path — which is exactly the "this is a script, not a program" friction
    the autostart is meant to remove. Symlinks keep a single source of truth:
    they point INTO the venv, so upgrading the project needs no relinking.
    """
    if target_dir is None:
        for candidate in (Path.home() / ".local" / "bin", Path("/usr/local/bin")):
            on_path = str(candidate) in os.environ.get("PATH", "").split(":")
            if candidate.is_dir() and on_path:
                target_dir = candidate
                break
    if target_dir is None:
        print(
            "error: found no directory on your PATH to link into.\n"
            "       create ~/.local/bin and add it to PATH, then re-run.",
            file=sys.stderr,
        )
        return 1

    target_dir.mkdir(parents=True, exist_ok=True)
    linked, skipped = [], []
    for source in sorted(_venv_bin().glob("aanya*")):
        destination = target_dir / source.name
        if destination.exists() and not destination.is_symlink():
            # Never clobber a real file someone else put there.
            skipped.append(f"{destination} (a real file, not a symlink)")
            continue
        if destination.is_symlink():
            destination.unlink()
        destination.symlink_to(source)
        linked.append(destination.name)

    if linked:
        print(f"linked into {target_dir}: {', '.join(linked)}")
        print("they now work from any directory, no venv activation needed.")
    for item in skipped:
        print(f"skipped {item}", file=sys.stderr)
    return 0


def uninstall() -> int:
    _launchctl("bootout", f"{_domain()}/{LABEL}")
    _launchctl("unload", str(_PLIST_PATH))  # legacy path, harmless if unused
    if _PLIST_PATH.exists():
        _PLIST_PATH.unlink()
        print(f"removed {_PLIST_PATH} — aanya will no longer start at login.")
    else:
        print("autostart was not installed.")
    return 0


def status() -> int:
    if not _PLIST_PATH.exists():
        print("autostart: not installed  (enable with `aanya-autostart install`)")
        return 1
    result = _launchctl("print", f"{_domain()}/{LABEL}")
    if result.returncode != 0:
        print(f"autostart: installed at {_PLIST_PATH}, but not currently loaded.")
        return 1

    state = pid = last_exit = "?"
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("state = "):
            state = stripped.split("=", 1)[1].strip()
        elif stripped.startswith("pid = "):
            pid = stripped.split("=", 1)[1].strip()
        elif stripped.startswith("last exit code = "):
            last_exit = stripped.split("=", 1)[1].strip()
    print(f"autostart: loaded  state={state}  pid={pid}  last exit={last_exit}")
    print(f"logs: {_LOG_DIR / 'voice.log'}")
    return 0


def main() -> None:
    actions = {"install": install, "uninstall": uninstall, "status": status, "link": link}
    action = sys.argv[1] if len(sys.argv) > 1 else "status"
    if action not in actions:
        print(f"usage: aanya-autostart [{'|'.join(actions)}]", file=sys.stderr)
        raise SystemExit(2)
    if sys.platform != "darwin":
        print("error: autostart uses macOS launchd and only works on macOS.", file=sys.stderr)
        raise SystemExit(1)
    raise SystemExit(actions[action]())


if __name__ == "__main__":
    main()
