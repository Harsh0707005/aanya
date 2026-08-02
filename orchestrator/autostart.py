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


def _already_running_elsewhere() -> bool:
    """A copy started by hand would fight this one for the microphone."""
    result = subprocess.run(
        ["pgrep", "-f", "aanya-voice"], capture_output=True, text=True
    )
    pids = [p for p in result.stdout.split() if p and int(p) != os.getpid()]
    return bool(pids)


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

    print(f"aanya will now start automatically at login ({_PLIST_PATH}).")
    print(f"logs: {_LOG_DIR / 'voice.log'}")

    folder = protected_location()
    if folder:
        print(
            f"\nIMPORTANT — this project lives in ~/{folder}, which macOS protects.\n"
            f"A launchd agent has no access there and will fail to start at all\n"
            f"(PermissionError on .venv/pyvenv.cfg in the log). Two ways to fix it:\n"
            f"  1. Grant Full Disk Access to:\n"
            f"       {Path(sys.executable).resolve()}\n"
            f"     System Settings > Privacy & Security > Full Disk Access > +\n"
            f"     (press Cmd+Shift+G in the picker to paste that path), then:\n"
            f"       aanya-autostart install\n"
            f"  2. Or move the project somewhere unprotected (e.g. ~/aanya) and\n"
            f"     reinstall — no permission needed at all."
        )
    if conflicting:
        print(
            "\nnote: another aanya-voice was already running (probably one you started\n"
            "in a terminal). Two copies fight over the microphone — quit that one.",
        )
    print(
        "\nmacOS will ask for Microphone permission the first time it runs this way:\n"
        "  launchd starts it as the Python binary, not as Terminal, so the existing\n"
        "  grant to Terminal does NOT carry over. Approve the prompt, or add it under\n"
        "  System Settings > Privacy & Security > Microphone.\n"
        "\nstop it with:  aanya-autostart uninstall"
    )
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
    actions = {"install": install, "uninstall": uninstall, "status": status}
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
