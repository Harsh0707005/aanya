"""Apple SpeechAnalyzer as a drop-in speech-to-text engine (macOS 26, on-device).

Opt-in with ``VOICE_STT_ENGINE=apple`` in .env. Unset or ``whisper`` keeps the
OpenAI path exactly as it was. When enabled, audio never leaves the machine for
transcription: ``stt.transcribe_pcm16`` and the server's ``/transcribe`` hand the
audio to a small Swift helper (``apple_stt/``) that stays running between calls
so the speech model is already warm.

``VOICE_STT_FALLBACK=whisper`` additionally lets a failed Apple call retry on
OpenAI. It is off by default so choosing the local engine really means local.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "apple_stt"
_BIN = Path(os.environ.get("AANYA_APPLE_STT_BIN", "")) if os.environ.get("AANYA_APPLE_STT_BIN") else (
    Path.home() / ".aanya" / "bin" / "apple_stt")
_STAMP = _BIN.with_name("apple_stt.src")
_REQUEST_TIMEOUT_S = 30.0
_BUILD_TIMEOUT_S = 240.0

_build_lock = threading.Lock()
_build_error: str | None = None
_proc: subprocess.Popen | None = None
_proc_lock = threading.Lock()
_started_logged = False


def enabled() -> bool:
    return (os.environ.get("VOICE_STT_ENGINE") or "").strip().lower() == "apple"


def fallback_to_whisper() -> bool:
    return (os.environ.get("VOICE_STT_FALLBACK") or "").strip().lower() == "whisper"


def supported() -> bool:
    return sys.platform == "darwin" and platform.machine() in ("arm64", "x86_64")


def _log(msg: str) -> None:
    print(f"[voice] {msg}", file=sys.stderr, flush=True)


def _source_hash() -> str:
    h = hashlib.sha256()
    for name in ("main.swift", "Info.plist"):
        try:
            h.update((_SRC / name).read_bytes())
        except OSError:
            pass
    return h.hexdigest()[:16]


def _built() -> bool:
    try:
        return _BIN.exists() and _STAMP.read_text().strip() == _source_hash()
    except OSError:
        return False


def ensure_built() -> bool:
    """Compile the helper if it is missing or its source changed. Blocks the first time (~20s)."""
    global _build_error
    if _built():
        return True
    with _build_lock:
        if _built():
            return True
        if _build_error:
            return False
        _log("building the Apple speech helper (one time, about 20 seconds)…")
        try:
            out = subprocess.run(["sh", str(_SRC / "build.sh"), str(_BIN)], capture_output=True, text=True,
                                 timeout=_BUILD_TIMEOUT_S)
            if out.returncode != 0 or not _BIN.exists():
                _build_error = (out.stderr or out.stdout or "build failed")[-400:]
                _log(f"Apple speech helper build failed: {_build_error}")
                return False
            _STAMP.write_text(_source_hash())
            return True
        except Exception as exc:
            _build_error = f"{type(exc).__name__}: {exc}"
            _log(f"Apple speech helper build failed: {_build_error}")
            return False


def warm_in_background() -> None:
    """Build and start the helper ahead of the first command so it does not pay for it."""
    if not (enabled() and supported()):
        return

    def go() -> None:
        try:
            _ensure_proc()
        except Exception:
            pass

    threading.Thread(target=go, name="apple-stt-warm", daemon=True).start()


def _locale() -> str | None:
    lang = (os.environ.get("VOICE_STT_LANGUAGE", "en") or "en").strip().lower()
    if lang in ("", "en", "en-us"):
        return "en-US"
    if lang == "en-gb":
        return "en-GB"
    if "-" in lang and len(lang) == 5:
        return lang[:2] + "-" + lang[3:].upper()
    return None   # no confident mapping: caller decides (whisper handles other languages)


def _ensure_proc() -> subprocess.Popen:
    global _proc, _started_logged
    if _proc is not None and _proc.poll() is None:
        return _proc
    if not ensure_built():
        raise RuntimeError(_build_error or "Apple speech helper unavailable")
    proc = subprocess.Popen([str(_BIN), "--serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, bufsize=1)
    ready = proc.stdout.readline()   # {"ready":true}
    if '"ready"' not in ready:
        proc.kill()
        raise RuntimeError("Apple speech helper did not start")
    _proc = proc
    if not _started_logged:
        _started_logged = True
        _log("speech-to-text: Apple SpeechAnalyzer (on-device)")
    return proc


def _ask(wav_path: str, locale: str) -> str:
    return (_ask_raw(wav_path, locale).get("text") or "").strip()


def _ask_raw(wav_path: str, locale: str, timeout_s: float = _REQUEST_TIMEOUT_S) -> dict:
    global _proc
    with _proc_lock:
        proc = _ensure_proc()
        try:
            proc.stdin.write(json.dumps({"id": 1, "engine": "analyzer", "file": wav_path, "locale": locale}) + "\n")
            proc.stdin.flush()
            box: dict = {}

            def read() -> None:
                box["line"] = proc.stdout.readline()

            t = threading.Thread(target=read, daemon=True)
            t.start()
            t.join(timeout_s)
            if t.is_alive() or not box.get("line"):
                raise TimeoutError("Apple speech helper did not answer")
            data = json.loads(box["line"])
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            _proc = None
            raise
    if data.get("error"):
        raise RuntimeError(str(data["error"])[:300])
    return data


def transcribe_wav_path(wav_path: str) -> str | None:
    """Text for a WAV file, or None when the Apple engine cannot be used (unsupported, build failed,
    language it does not map, or the call failed). Callers treat None as 'not available'."""
    if not (enabled() and supported()):
        return None
    locale = _locale()
    if locale is None:
        return None
    try:
        return _ask(wav_path, locale)
    except Exception as exc:
        _log(f"Apple speech failed ({type(exc).__name__}: {str(exc).splitlines()[0][:100] if str(exc) else ''})")
        return None


def transcribe_wav_bytes(data: bytes) -> str | None:
    if not data[:4] == b"RIFF":
        return None   # the helper reads WAV/CAF/M4A, not browser WebM/Opus
    fd, path = tempfile.mkstemp(prefix="aanya_stt_", suffix=".wav")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        return transcribe_wav_path(path)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def transcribe_pcm16(pcm: bytes) -> str | None:
    from .audio import pcm16_to_wav_bytes
    return transcribe_wav_bytes(pcm16_to_wav_bytes(pcm))


def transcribe_segments(wav_path: str, timeout_s: float = 600.0) -> list[dict] | None:
    """Timestamped phrases ``[{start, end, text}]`` (seconds) for a WAV, or None when
    the Apple engine is not usable here. Unlike the other entry points this does
    not require VOICE_STT_ENGINE=apple: callers (learn mode) choose it explicitly."""
    if not supported():
        return None
    locale = _locale() or "en-US"
    try:
        data = _ask_raw(wav_path, locale, timeout_s=timeout_s)
    except Exception as exc:
        _log(f"Apple speech (segments) failed ({type(exc).__name__}: {str(exc)[:100]})")
        return None
    segs = data.get("segments")
    if isinstance(segs, list):
        return [{"start": float(x.get("start") or 0), "end": float(x.get("end") or 0),
                 "text": str(x.get("text") or "").strip()} for x in segs if str(x.get("text") or "").strip()]
    text = (data.get("text") or "").strip()
    return [{"start": 0.0, "end": 0.0, "text": text}] if text else []
