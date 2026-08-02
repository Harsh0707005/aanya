"""`aanya-autostart` — start aanya at login, so it's just there.

Having to open a terminal and start a process is what makes aanya feel like a
script rather than something that's always on. This sets up a login item so
voice mode comes up automatically.

WHY A LOGIN ITEM AND NOT A launchd AGENT
----------------------------------------
A LaunchAgent is the obvious choice and it *runs* perfectly — but it is deaf.
macOS gates the microphone behind TCC, and a background launchd job has no
identity TCC will prompt for, so the OS silently hands it **digital silence**
instead of audio. Measured directly, with the same probe in both contexts:

    from Terminal :  max RMS 639.7   (real audio)
    from launchd  :  max RMS 0.0     (every block exactly zero)

There is no way to fix that from this side, and all the obvious routes were
tried and measured: the Microphone pane has no "+" button, so a bare binary
cannot be added by hand; an ad-hoc signed .app bundle never triggered a prompt
either; and driving Terminal via osascript from launchd is blocked by Automation
permission, which likewise refuses to prompt from a background job.

What DOES work is being hosted by an app that already holds the microphone
grant — Terminal. A login item is launched as the user, through Terminal, so it
inherits that grant and hears normally (verified: max RMS 310).

The cost is one manual step (adding the login item once) and a Terminal window
that belongs to aanya. In exchange it actually hears you, which the fully
automatic version does not.
"""

import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_COMMAND_PATH = Path.home() / "Applications" / "Aanya.command"
_LOG_PATH = Path.home() / "Library" / "Logs" / "aanya" / "voice.log"

# Deep link straight to the Login Items pane, so the one manual step is one click.
_LOGIN_ITEMS_PANE = "x-apple.systempreferences:com.apple.LoginItems-Settings.extension"

# Tools aanya shells out to. Their locations are resolved when the launcher is
# written, so it works regardless of what a login shell happens to set up.
_NEEDED_BINARIES = (
    "cursor-agent", "claude", "git", "psql", "afplay",
    "screencapture", "osascript", "say", "open",
)
_BASE_PATH_DIRS = ("/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")


def _venv_bin() -> Path:
    """Directory holding the installed console scripts, derived from the running
    interpreter so it works whatever the venv is called."""
    return Path(sys.executable).parent


def _build_path() -> str:
    import shutil

    dirs = [str(_venv_bin())]
    for name in _NEEDED_BINARIES:
        found = shutil.which(name)
        if found and str(Path(found).parent) not in dirs:
            dirs.append(str(Path(found).parent))
    for d in _BASE_PATH_DIRS:
        if d not in dirs:
            dirs.append(d)
    return ":".join(dirs)


def _launcher_script() -> str:
    return f"""#!/bin/bash
# Written by `aanya-autostart install` — change that, not this file.
export PATH="{_build_path()}"
cd "{_REPO_ROOT}" || exit 1
mkdir -p "{_LOG_PATH.parent}"

# Refuse to start a second copy: two of them fight over the microphone.
# Match the FULL executable path, not the bare name — `pgrep -f` matches any
# process whose command line merely mentions the string, so a shell that just
# ran `pkill -f aanya-voice` would otherwise look like a running instance and
# block startup. (Observed exactly that.)
if /usr/bin/pgrep -f "{_venv_bin() / 'aanya-voice'}" >/dev/null 2>&1; then
  echo "aanya is already running." >&2
  exit 0
fi

exec "{_venv_bin() / 'aanya-voice'}" 2>&1 | /usr/bin/tee -a "{_LOG_PATH}"
"""


def _running() -> bool:
    result = subprocess.run(
        ["pgrep", "-f", str(_venv_bin() / "aanya-voice")], capture_output=True, text=True
    )
    return bool([p for p in result.stdout.split() if p and int(p) != os.getpid()])


def install() -> int:
    launcher = _venv_bin() / "aanya-voice"
    if not launcher.exists():
        print(f"error: {launcher} not found — run `pip install -e .` first.", file=sys.stderr)
        return 1

    _COMMAND_PATH.parent.mkdir(parents=True, exist_ok=True)
    _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    _COMMAND_PATH.write_text(_launcher_script())
    _COMMAND_PATH.chmod(0o755)

    print(f"created {_COMMAND_PATH}")
    print(
        "\nOne manual step — add it as a login item:\n"
        "  System Settings > General > Login Items & Extensions\n"
        '  under "Open at Login": click +, press Cmd+Shift+G, and paste:\n'
        f"      {_COMMAND_PATH}\n"
    )
    print(
        "Why this instead of a fully automatic background agent: macOS only grants\n"
        "microphone access to something it can prompt for. A background launchd job\n"
        "gets silence rather than audio (measured: max RMS 0.0) and cannot be added\n"
        "to the Microphone list by hand. Launched as a login item it runs under\n"
        "Terminal, which already holds the grant, and hears normally."
    )
    subprocess.run(["open", _LOGIN_ITEMS_PANE], capture_output=True)
    print("\n(opened the Login Items pane for you)")
    print(f"\nstart it now, without waiting for a reboot:\n  open {_COMMAND_PATH}")
    return 0


def uninstall() -> int:
    if _COMMAND_PATH.exists():
        _COMMAND_PATH.unlink()
        print(f"removed {_COMMAND_PATH}")
    else:
        print("autostart launcher was not installed.")
    print(
        "\nAlso remove it from System Settings > General > Login Items &\n"
        'Extensions (select "Aanya" under Open at Login, then click -).'
    )
    return 0


def status() -> int:
    installed = _COMMAND_PATH.exists()
    running = _running()
    print(f"launcher : {'installed at ' + str(_COMMAND_PATH) if installed else 'not installed'}")
    print(f"running  : {'yes' if running else 'no'}")
    print(f"logs     : {_LOG_PATH}")
    if installed and not running:
        print(f"\nstart it with:  open {_COMMAND_PATH}")
    return 0 if (installed and running) else 1


def link(target_dir: Path | None = None) -> int:
    """Symlink the aanya commands into a directory already on PATH.

    Everything lives in a project-local venv, so the commands otherwise only
    resolve with the venv activated — the same "this is a script" friction.
    Symlinks point INTO the venv, so upgrading needs no relinking.
    """
    if target_dir is None:
        for candidate in (Path.home() / ".local" / "bin", Path("/usr/local/bin")):
            if candidate.is_dir() and str(candidate) in os.environ.get("PATH", "").split(":"):
                target_dir = candidate
                break
    if target_dir is None:
        print(
            "error: found no directory on your PATH to link into.\n"
            "       create ~/.local/bin, add it to PATH, then re-run.",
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


def main() -> None:
    actions = {"install": install, "uninstall": uninstall, "status": status, "link": link}
    action = sys.argv[1] if len(sys.argv) > 1 else "status"
    if action not in actions:
        print(f"usage: aanya-autostart [{'|'.join(actions)}]", file=sys.stderr)
        raise SystemExit(2)
    if sys.platform != "darwin":
        print("error: autostart is macOS-only.", file=sys.stderr)
        raise SystemExit(1)
    raise SystemExit(actions[action]())


if __name__ == "__main__":
    main()
