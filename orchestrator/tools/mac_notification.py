"""mac_notification — deliver a real native macOS notification banner.

Posts a title + message (optional subtitle/sound) as a genuine Notification
Center banner on this Mac — distinct from just replying in chat. Prefer
terminal-notifier when available; fall back to osascript with the same
argv-safe delivery. Agent-chosen text is NEVER shell-interpolated.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from .base import Tool
from .registry import register

_TITLE_MAX = 1000
_MESSAGE_MAX = 4000
_SUBTITLE_MAX = 500
_TIMEOUT_S = 10

_TERMINAL_NOTIFIER_FALLBACKS = (
    "/opt/homebrew/bin/terminal-notifier",
    "/usr/local/bin/terminal-notifier",
)

_PERMISSION_RE = re.compile(
    r"not\s+authorized|permission|denied|notifications?\s+(are\s+)?"
    r"(disabled|not\s+allowed|turned\s+off)",
    re.IGNORECASE,
)


def _normalise_text(text: str) -> str:
    """Keep newlines/tabs; replace other C0 control chars with spaces."""
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if ch in ("\n", "\t") or code >= 32 or ch == "\r":
            # Collapse CR to nothing (banner doesn't need bare CR); keep LF.
            if ch == "\r":
                continue
            out.append(ch)
        else:
            out.append(" ")
    return "".join(out)


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    if limit <= 1:
        return "…", True
    return text[: limit - 1] + "…", True


def _prepare_fields(
    title: str,
    message: str,
    subtitle: str,
) -> tuple[str, str, str, list[str]] | str:
    """Validate + normalise + truncate. Returns fields or an error string."""
    if not (title or "").strip() or not (message or "").strip():
        return "error: 'title' and 'message' are both required (non-empty)."

    title_n = _normalise_text(title)
    message_n = _normalise_text(message)
    subtitle_n = _normalise_text(subtitle) if subtitle else ""

    notes: list[str] = []
    title_n, t_trunc = _truncate(title_n, _TITLE_MAX)
    message_n, m_trunc = _truncate(message_n, _MESSAGE_MAX)
    subtitle_n, s_trunc = _truncate(subtitle_n, _SUBTITLE_MAX) if subtitle_n else ("", False)
    if t_trunc:
        notes.append("title truncated")
    if m_trunc:
        notes.append("message truncated")
    if s_trunc:
        notes.append("subtitle truncated")

    # Re-check after normalise (all-control title would become whitespace).
    if not title_n.strip() or not message_n.strip():
        return "error: 'title' and 'message' are both required (non-empty)."

    return title_n, message_n, subtitle_n, notes


def _find_terminal_notifier() -> str | None:
    override = (os.environ.get("AANYA_TERMINAL_NOTIFIER") or "").strip()
    if override:
        p = Path(override)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        return None

    found = shutil.which("terminal-notifier")
    if found and os.access(found, os.X_OK):
        return found

    for candidate in _TERMINAL_NOTIFIER_FALLBACKS:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _find_osascript() -> str | None:
    found = shutil.which("osascript")
    if found and os.access(found, os.X_OK):
        return found
    if os.path.isfile("/usr/bin/osascript") and os.access("/usr/bin/osascript", os.X_OK):
        return "/usr/bin/osascript"
    return None


def _resolve_backend() -> tuple[str, str] | str:
    """Return (backend_name, binary_path) or an error string."""
    forced = (os.environ.get("AANYA_NOTIFY_BACKEND") or "").strip().lower()
    tn = _find_terminal_notifier()
    osa = _find_osascript()

    if forced in ("terminal-notifier", "terminal_notifier", "tn"):
        if not tn:
            return (
                "error: AANYA_NOTIFY_BACKEND=terminal-notifier but "
                "terminal-notifier was not found on PATH "
                "(or AANYA_TERMINAL_NOTIFIER)."
            )
        return "terminal-notifier", tn
    if forced in ("osascript", "osa"):
        if not osa:
            return "error: AANYA_NOTIFY_BACKEND=osascript but osascript was not found."
        return "osascript", osa

    if tn:
        return "terminal-notifier", tn
    if osa:
        return "osascript", osa
    return (
        "error: no notification backend available — "
        "neither terminal-notifier nor osascript was found on this Mac."
    )


def _looks_like_permission_failure(stderr: str, stdout: str) -> bool:
    blob = f"{stderr}\n{stdout}"
    return bool(_PERMISSION_RE.search(blob))


def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=_TIMEOUT_S,
        shell=False,
        check=False,
    )


def _deliver_terminal_notifier(
    binary: str,
    title: str,
    message: str,
    subtitle: str,
    sound: str,
    group: str,
) -> tuple[bool, str]:
    argv = [binary, "-title", title, "-message", message]
    if subtitle:
        argv.extend(["-subtitle", subtitle])
    if sound:
        argv.extend(["-sound", sound])
    if group:
        argv.extend(["-group", group])
    try:
        result = _run(argv)
    except subprocess.TimeoutExpired:
        return False, f"error: terminal-notifier timed out after {_TIMEOUT_S}s."
    except FileNotFoundError:
        return False, "error: terminal-notifier binary disappeared before it could run."
    except Exception as exc:  # noqa: BLE001 — never raise out of the handler
        return False, f"error: terminal-notifier failed: {exc}"

    if result.returncode != 0:
        combined = f"{(result.stderr or '').strip()} {(result.stdout or '').strip()}".strip()
        if _looks_like_permission_failure(result.stderr or "", result.stdout or ""):
            return False, (
                "couldn't post the notification — macOS notifications may be "
                "turned off for this app (check System Settings > Notifications), "
                "or permission was denied."
            )
        detail = combined or f"exit code {result.returncode}"
        return False, f"error: terminal-notifier failed — {detail}"
    return True, "terminal-notifier"


def _deliver_osascript(
    binary: str,
    title: str,
    message: str,
    subtitle: str,
    sound: str,
) -> tuple[bool, str]:
    # Fixed -e program; values ONLY after `--` as separate argv elements.
    argv = [
        binary,
        "-e",
        "on run argv",
        "-e",
        (
            "set theTitle to item 1 of argv\n"
            "set theMessage to item 2 of argv\n"
            "set theSubtitle to item 3 of argv\n"
            "set theSound to item 4 of argv\n"
            'if theSubtitle is not "" and theSound is not "" then\n'
            "display notification theMessage with title theTitle "
            "subtitle theSubtitle sound name theSound\n"
            'else if theSubtitle is not "" then\n'
            "display notification theMessage with title theTitle "
            "subtitle theSubtitle\n"
            'else if theSound is not "" then\n'
            "display notification theMessage with title theTitle "
            "sound name theSound\n"
            "else\n"
            "display notification theMessage with title theTitle\n"
            "end if"
        ),
        "-e",
        "end run",
        "--",
        title,
        message,
        subtitle or "",
        sound or "",
    ]
    try:
        result = _run(argv)
    except subprocess.TimeoutExpired:
        return False, f"error: osascript timed out after {_TIMEOUT_S}s."
    except FileNotFoundError:
        return False, "error: osascript binary disappeared before it could run."
    except Exception as exc:  # noqa: BLE001
        return False, f"error: osascript failed: {exc}"

    if result.returncode != 0:
        combined = f"{(result.stderr or '').strip()} {(result.stdout or '').strip()}".strip()
        if _looks_like_permission_failure(result.stderr or "", result.stdout or ""):
            return False, (
                "couldn't post the notification — macOS notifications may be "
                "turned off for this app (check System Settings > Notifications), "
                "or permission was denied."
            )
        detail = combined or f"exit code {result.returncode}"
        return False, f"error: osascript failed — {detail}"
    return True, "osascript"


def _mac_notification(
    title: str,
    message: str,
    subtitle: str = "",
    sound: str | None = None,
    group: str = "",
) -> str:
    """Post a native macOS notification. Always returns a string; never raises."""
    try:
        prepared = _prepare_fields(title, message, subtitle or "")
        if isinstance(prepared, str):
            return prepared
        title_n, message_n, subtitle_n, notes = prepared

        # sound=None → default "default"; explicit "" → no sound.
        if sound is None:
            sound_n = "default"
        else:
            sound_n = _normalise_text(sound).strip()

        resolved = _resolve_backend()
        if isinstance(resolved, str):
            return resolved
        backend, binary = resolved

        if backend == "terminal-notifier":
            ok, info = _deliver_terminal_notifier(
                binary, title_n, message_n, subtitle_n, sound_n, (group or "").strip()
            )
        else:
            ok, info = _deliver_osascript(binary, title_n, message_n, subtitle_n, sound_n)

        if not ok:
            return info

        # Success — mention backend + any truncation.
        preview = title_n if len(title_n) <= 60 else title_n[:59] + "…"
        extra = f" ({', '.join(notes)})" if notes else ""
        return f'Notification delivered: "{preview}" — via {info}.{extra}'
    except Exception as exc:  # noqa: BLE001 — handler must never raise
        return f"error: mac_notification failed unexpectedly: {exc}"


register(
    Tool(
        name="mac_notification",
        description=(
            "Deliver a REAL native macOS notification banner (Notification Center) "
            "on this Mac with a title and message you choose. Use this to proactively "
            "notify the user about something they should see NOW — a finished long job, "
            "an important incoming email, a reminder, a status change — distinct from "
            "just replying in chat. Posts a genuine system banner; does not speak or "
            "open a window. Prefer for push-style awareness, not for every reply."
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "Notification title (required, non-empty).",
                },
                "message": {
                    "type": "string",
                    "description": "Notification body text (required, non-empty). Newlines are preserved.",
                },
                "subtitle": {
                    "type": "string",
                    "description": "Optional subtitle shown under the title.",
                },
                "sound": {
                    "type": "string",
                    "description": (
                        "Optional sound name (e.g. 'default', 'Glass', 'Ping', 'Basso'). "
                        "Defaults to 'default'; pass empty string for silent."
                    ),
                },
                "group": {
                    "type": "string",
                    "description": (
                        "Optional coalescing group id (terminal-notifier only) — "
                        "notifications with the same group replace each other."
                    ),
                },
            },
            "required": ["title", "message"],
        },
        handler=_mac_notification,
        parallel_safe=True,
        # Native macOS Notification Center banner — Mac-only. Refused when
        # the brain is remote and no device is connected.
        runs_on="device",
        bridgeable=False,
    )
)
