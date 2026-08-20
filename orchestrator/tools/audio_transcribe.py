"""Transcribe local audio/video files via OpenAI's Audio API.

Covers the documented Audio API surface that applies to speech-to-text —
transcriptions and translations — plus a local transcript store under
~/Documents/Transcripts/ (list/get/search/delete/summarize already-saved
files). Credentials come from OPENAI_API_KEY; never hardcoded.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
from datetime import datetime
from pathlib import Path
from typing import Any

from .base import Tool
from .registry import register

try:
    from openai import OpenAI
except ImportError:  # pragma: no cover
    OpenAI = None  # type: ignore[misc, assignment]


_MAX_UPLOAD_BYTES = 24 * 1024 * 1024  # stay under OpenAI's 25 MB limit
_CHUNK_SECONDS = 600.0  # 10 minutes per chunk when splitting large files
_OVERLAP_SECONDS = 1.5  # overlap so words at a cut aren't truncated
_QUIET_MEAN_DB = -18.0  # normalize when mean volume is at or below this
_DEFAULT_OUTPUT_DIR = "~/Documents/Transcripts/"
_DEFAULT_MODEL = "gpt-4o-mini-transcribe"
_TRANSLATE_MODEL = "whisper-1"
_POLL_SECONDS = 0.25
_FFMPEG_TIMEOUT = 300.0
_API_TIMEOUT = 600.0

_SUPPORTED_SUFFIXES = frozenset(
    {".m4a", ".mp3", ".wav", ".aac", ".flac", ".ogg", ".opus", ".webm", ".mp4",
     ".mpeg", ".mpga", ".m4b", ".wma"}
)

_WHISPER_MODELS = frozenset({"whisper-1"})
_JSON_ONLY_MODELS = frozenset({
    "gpt-4o-mini-transcribe",
    "gpt-4o-transcribe",
    "gpt-4o-mini-transcribe-2025-12-15",
    "gpt-4o-mini-transcribe-2025-03-20",
    "gpt-transcribe",
})

_KNOWN_TRANSCRIBE_MODELS = [
    "whisper-1",
    "gpt-4o-mini-transcribe",
    "gpt-4o-transcribe",
    "gpt-4o-transcribe-diarize",
    "gpt-transcribe",
]

_VALID_ACTIONS = (
    "transcribe_file",
    "transcribe_files",
    "translate_file",
    "list_models",
    "list_transcripts",
    "get_transcript",
    "search_transcripts",
    "delete_transcript",
    "summarize_transcript",
)

_SUMMARY_SYSTEM = (
    "You summarize audio transcripts. Write a structured 3-5 line summary of "
    "what was said, then a short 'Key points:' list. Do not invent content "
    "that isn't in the transcript. No preamble."
)


class _Cancelled(Exception):
    """Raised when cancel_event fires mid-work; the handler maps this to '(cancelled)'."""


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------


def _ffmpeg_bin() -> str | None:
    return shutil.which("ffmpeg") or (
        "/opt/homebrew/bin/ffmpeg" if Path("/opt/homebrew/bin/ffmpeg").is_file() else None
    )


def _ffprobe_bin() -> str | None:
    return shutil.which("ffprobe") or (
        "/opt/homebrew/bin/ffprobe" if Path("/opt/homebrew/bin/ffprobe").is_file() else None
    )


def _timestamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise _Cancelled()


def _file_size(path: Path) -> int:
    return path.stat().st_size


def _resolve_path(path: str) -> Path:
    return Path(path).expanduser().resolve()


def _default_output_dir() -> Path:
    return Path(_DEFAULT_OUTPUT_DIR).expanduser()


def _ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _suffix_ok(path: Path) -> bool:
    return path.suffix.lower() in _SUPPORTED_SUFFIXES


def _safe_stem(path: Path) -> str:
    stem = re.sub(r"[^\w.\-]+", "_", path.stem, flags=re.UNICODE).strip("._")
    return stem or "transcript"


def _openai_client() -> Any:
    if OpenAI is None:
        raise RuntimeError("openai package is not installed")
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("OPENAI_API_KEY is not set")
    return OpenAI(api_key=key)


def _default_model() -> str:
    return os.environ.get("OPENAI_TRANSCRIBE_MODEL", _DEFAULT_MODEL).strip() or _DEFAULT_MODEL


# ---------------------------------------------------------------------------
# ffmpeg / duration
# ---------------------------------------------------------------------------


def _run_cmd(
    cmd: list[str],
    *,
    timeout: float,
    cancel_event: threading.Event | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess; honour cancel_event by killing it promptly."""
    _check_cancel(cancel_event)
    if cancel_event is None:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        text=True,
    )
    deadline = time.monotonic() + timeout
    while True:
        _check_cancel(cancel_event)
        if proc.poll() is not None:
            stdout, stderr = proc.communicate()
            return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
        if time.monotonic() >= deadline:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            raise subprocess.TimeoutExpired(cmd, timeout)
        time.sleep(_POLL_SECONDS)


def _wav_duration_seconds(path: Path) -> float:
    try:
        with wave.open(str(path), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate() or 1
            return frames / float(rate)
    except Exception:
        return 0.0


def _probe_duration(path: Path, cancel_event: threading.Event | None = None) -> float:
    """Duration in seconds via ffprobe, then wav header, else 0."""
    probe = _ffprobe_bin()
    if probe:
        try:
            proc = _run_cmd(
                [
                    probe, "-v", "error", "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1", str(path),
                ],
                timeout=30,
                cancel_event=cancel_event,
            )
            if proc.returncode == 0:
                raw = (proc.stdout or "").strip()
                if raw and raw.upper() != "N/A":
                    return float(raw)
        except _Cancelled:
            raise
        except Exception:
            pass
    return _wav_duration_seconds(path)


def _mean_volume_db(path: Path, cancel_event: threading.Event | None = None) -> float | None:
    ffmpeg = _ffmpeg_bin()
    if not ffmpeg:
        return None
    try:
        proc = _run_cmd(
            [ffmpeg, "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
            timeout=_FFMPEG_TIMEOUT,
            cancel_event=cancel_event,
        )
    except _Cancelled:
        raise
    except Exception:
        return None
    text = (proc.stderr or "") + (proc.stdout or "")
    match = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", text)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def _maybe_normalize(
    src: Path,
    dest: Path,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Return a loudness-normalized copy when the source is quiet; else src."""
    ffmpeg = _ffmpeg_bin()
    if not ffmpeg:
        return src
    mean = _mean_volume_db(src, cancel_event=cancel_event)
    if mean is None or mean > _QUIET_MEAN_DB:
        return src
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-y", "-i", str(src),
        "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
        "-ar", "16000", "-ac", "1",
        "-c:a", "aac",
        str(dest),
    ]
    try:
        proc = _run_cmd(cmd, timeout=_FFMPEG_TIMEOUT, cancel_event=cancel_event)
    except _Cancelled:
        raise
    except Exception:
        return src
    if proc.returncode == 0 and dest.is_file() and dest.stat().st_size > 0:
        return dest
    return src


def _plan_chunk_windows(
    duration_seconds: float,
    chunk_seconds: float = _CHUNK_SECONDS,
    overlap_seconds: float = _OVERLAP_SECONDS,
) -> list[tuple[float, float]]:
    """(start, end) windows covering [0, duration], overlapping slightly."""
    if duration_seconds <= 0:
        return [(0.0, 0.0)]
    if duration_seconds <= chunk_seconds:
        return [(0.0, duration_seconds)]
    overlap = max(0.0, min(overlap_seconds, chunk_seconds / 4.0))
    step = max(1.0, chunk_seconds - overlap)
    windows: list[tuple[float, float]] = []
    t = 0.0
    while t < duration_seconds:
        end = min(t + chunk_seconds, duration_seconds)
        windows.append((t, end))
        if end >= duration_seconds:
            break
        t += step
    return windows


def _extract_chunk(
    src: Path,
    start: float,
    end: float,
    dest: Path,
    cancel_event: threading.Event | None = None,
) -> str | None:
    """Extract [start, end) to a compact mp3 for upload. None on success."""
    ffmpeg = _ffmpeg_bin()
    if not ffmpeg:
        return "error: ffmpeg not found — install ffmpeg to split large audio files"
    duration = max(0.1, end - start)
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-y",
        "-ss", f"{start:.3f}",
        "-t", f"{duration:.3f}",
        "-i", str(src),
        "-ac", "1", "-ar", "16000",
        "-codec:a", "libmp3lame", "-b:a", "64k",
        str(dest),
    ]
    try:
        proc = _run_cmd(cmd, timeout=_FFMPEG_TIMEOUT, cancel_event=cancel_event)
    except _Cancelled:
        raise
    except Exception as exc:
        return f"error: chunk extract failed: {exc}"
    if proc.returncode != 0 or not dest.is_file():
        return f"error: chunk extract failed: {(proc.stderr or '')[:400]}"
    if dest.stat().st_size > _MAX_UPLOAD_BYTES:
        smaller = dest.with_suffix(".lo.mp3")
        cmd2 = [
            ffmpeg, "-y", "-i", str(dest),
            "-ac", "1", "-ar", "16000",
            "-codec:a", "libmp3lame", "-b:a", "32k",
            str(smaller),
        ]
        try:
            proc2 = _run_cmd(cmd2, timeout=_FFMPEG_TIMEOUT, cancel_event=cancel_event)
        except _Cancelled:
            raise
        except Exception as exc:
            return f"error: chunk recompress failed: {exc}"
        if proc2.returncode == 0 and smaller.is_file():
            smaller.replace(dest)
    return None


def _stitch_transcripts(parts: list[str]) -> str:
    """Join chunk transcripts, dropping duplicated overlap at boundaries."""
    cleaned = [p.strip() for p in parts if p and p.strip()]
    if not cleaned:
        return ""
    out = cleaned[0]
    for nxt in cleaned[1:]:
        out_words = out.split()
        nxt_words = nxt.split()
        max_k = min(12, len(out_words), len(nxt_words))
        overlap = 0
        for k in range(max_k, 0, -1):
            if [w.lower() for w in out_words[-k:]] == [w.lower() for w in nxt_words[:k]]:
                overlap = k
                break
        remainder = " ".join(nxt_words[overlap:])
        if remainder:
            out = (out + " " + remainder).strip()
    return out


# Whisper (and similar STT) often loops a short phrase or a multi-sentence
# block on silence / trailing audio. Cap the unit length so a long transcript
# stays O(words * max_n), not cubic in transcript length.
_MAX_LOOP_UNIT_WORDS = 48
_MIN_PHRASE_REPEATS = 3  # 2+-word units
_MIN_WORD_REPEATS = 5  # single-word runs ("no no no" is real speech)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _min_repeats_for_unit_len(n: int, *, n1: int = _MIN_WORD_REPEATS) -> int:
    if n <= 1:
        return n1
    return _MIN_PHRASE_REPEATS


def _collapse_consecutive_units(
    items: list[str],
    *,
    max_n: int,
    n1_repeats: int = _MIN_WORD_REPEATS,
) -> list[str]:
    """Keep one copy of any consecutive unit that repeats at the threshold."""
    if not items:
        return items
    words = list(items)
    max_n = min(max_n, len(words))
    # Smallest unit first: a 2-word phrase looping 6× is also a 4-word
    # unit looping 3×; taking the large unit would leave two copies.
    for n in range(1, max_n + 1):
        need = _min_repeats_for_unit_len(n, n1=n1_repeats)
        if len(words) < n * need:
            continue
        keys = [w.lower() for w in words]
        out: list[str] = []
        i = 0
        while i < len(words):
            if i + n * need > len(words):
                out.extend(words[i:])
                break
            unit_key = keys[i : i + n]
            repeats = 1
            j = i + n
            while j + n <= len(words) and keys[j : j + n] == unit_key:
                repeats += 1
                j += n
            if repeats >= need:
                out.extend(words[i : i + n])
                i = j
            else:
                out.append(words[i])
                i += 1
        words = out
    return words


def _collapse_sentence_block_loops(text: str) -> str:
    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(text.strip()) if s.strip()]
    if len(sentences) < _MIN_PHRASE_REPEATS:
        return text
    collapsed = _collapse_consecutive_units(
        sentences,
        max_n=min(6, len(sentences)),
        n1_repeats=_MIN_PHRASE_REPEATS,
    )
    return " ".join(collapsed)


def _collapse_word_ngram_loops(text: str) -> str:
    words = text.split()
    if len(words) < _MIN_WORD_REPEATS:
        return text
    collapsed = _collapse_consecutive_units(
        words, max_n=min(_MAX_LOOP_UNIT_WORDS, len(words)),
    )
    return " ".join(collapsed)


def _clean_repetition_loops(text: str) -> str:
    """Detect and collapse hallucinated consecutive repetition loops.

    Common in Whisper/audio transcription on silence or trailing audio,
    where a phrase or a multi-sentence block is emitted many times in a
    row. Consecutive repeats at/above the threshold collapse to one copy.
    Natural doubled words ("no no") and ordinary prose are left alone.
    """
    if not text or not str(text).strip():
        return text
    cleaned = str(text).strip()
    cleaned = _collapse_sentence_block_loops(cleaned)
    cleaned = _collapse_word_ngram_loops(cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r" *\n *", "\n", cleaned)
    return cleaned.strip()


# ---------------------------------------------------------------------------
# OpenAI Audio API
# ---------------------------------------------------------------------------


def _result_to_dict(result: Any) -> dict[str, Any]:
    if hasattr(result, "model_dump"):
        data = result.model_dump()
        if isinstance(data, dict):
            return data
    if isinstance(result, dict):
        return result
    if isinstance(result, str):
        return {"text": result}
    return {
        "text": getattr(result, "text", "") or "",
        "language": getattr(result, "language", None),
        "duration": getattr(result, "duration", None),
    }


def _transcription_kwargs(
    model: str,
    language: str | None,
    prompt: str | None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"model": model, "timeout": _API_TIMEOUT}
    # gpt-4o-* transcribe models only accept response_format=json.
    if model in _WHISPER_MODELS:
        kwargs["response_format"] = "verbose_json"
    else:
        kwargs["response_format"] = "json"
    if language:
        kwargs["language"] = language
    if prompt:
        kwargs["prompt"] = prompt
    return kwargs


def _call_openai_transcription(
    path: Path,
    *,
    model: str,
    language: str | None = None,
    prompt: str | None = None,
) -> dict[str, Any]:
    client = _openai_client()
    kwargs = _transcription_kwargs(model, language, prompt)
    with path.open("rb") as fh:
        result = client.audio.transcriptions.create(file=fh, **kwargs)
    return _result_to_dict(result)


def _call_openai_translation(
    path: Path,
    *,
    prompt: str | None = None,
) -> dict[str, Any]:
    """Translate speech in `path` into English (OpenAI /v1/audio/translations)."""
    client = _openai_client()
    kwargs: dict[str, Any] = {
        "model": _TRANSLATE_MODEL,
        "response_format": "verbose_json",
        "timeout": _API_TIMEOUT,
    }
    if prompt:
        kwargs["prompt"] = prompt
    with path.open("rb") as fh:
        result = client.audio.translations.create(file=fh, **kwargs)
    return _result_to_dict(result)


def _list_openai_transcribe_models() -> list[str]:
    """Live inventory of transcription-capable models, falling back to the known set."""
    names: list[str] = []
    try:
        client = _openai_client()
        listed = client.models.list()
        data = getattr(listed, "data", None) or []
        for item in data:
            mid = getattr(item, "id", None) or (item.get("id") if isinstance(item, dict) else None)
            if not isinstance(mid, str):
                continue
            low = mid.lower()
            if "whisper" in low or "transcribe" in low:
                names.append(mid)
    except Exception:
        names = []
    if not names:
        names = list(_KNOWN_TRANSCRIBE_MODELS)
    # Stable unique, known models first so the LLM sees the usual choices.
    seen: set[str] = set()
    ordered: list[str] = []
    for mid in list(_KNOWN_TRANSCRIBE_MODELS) + names:
        if mid not in seen:
            seen.add(mid)
            ordered.append(mid)
    return ordered


# ---------------------------------------------------------------------------
# Summarization (orchestrator ModelProvider — never a raw SDK call)
# ---------------------------------------------------------------------------


def _summarize_text(transcript: str) -> str:
    text = (transcript or "").strip()
    if not text:
        return "(empty transcript — nothing to summarize)"
    try:
        from orchestrator.config import load_provider
        from orchestrator.providers.base import Message
    except Exception as exc:
        return f"error: summarizer unavailable: {exc}"
    try:
        provider = load_provider()
        response = provider.complete(
            [Message(role="user", content="Transcript:\n" + text[:50_000])],
            system=_SUMMARY_SYSTEM,
        )
        return (response.content or "").strip() or "(empty summary)"
    except Exception as exc:
        return f"error: summarization failed: {exc}"


# ---------------------------------------------------------------------------
# Persist
# ---------------------------------------------------------------------------


def _save_transcript(
    source: Path,
    transcript: str,
    output_dir: Path,
    extra: dict[str, Any] | None = None,
) -> Path:
    _ensure_dir(output_dir)
    name = f"{_safe_stem(source)}_{_timestamp()}.txt"
    dest = output_dir / name
    # Collision (two files in the same second): suffix a counter.
    n = 1
    while dest.exists():
        dest = output_dir / f"{_safe_stem(source)}_{_timestamp()}_{n}.txt"
        n += 1
    body = transcript.rstrip() + "\n"
    if extra:
        summary = extra.get("summary")
        if summary:
            body += "\n--- summary ---\n" + str(summary).rstrip() + "\n"
    dest.write_text(body, encoding="utf-8")
    return dest


# ---------------------------------------------------------------------------
# Core transcribe / translate of one file
# ---------------------------------------------------------------------------


def _transcribe_chunks(
    work: Path,
    duration: float,
    tmpdir: Path,
    *,
    model: str,
    language: str | None,
    prompt: str | None,
    cancel_event: threading.Event | None,
    translate: bool,
) -> tuple[str, str | None]:
    windows = _plan_chunk_windows(duration if duration > 0 else _CHUNK_SECONDS)
    texts: list[str] = []
    detected: str | None = language
    for i, (start, end) in enumerate(windows):
        _check_cancel(cancel_event)
        chunk_path = tmpdir / f"chunk_{i:03d}.mp3"
        err = _extract_chunk(work, start, end, chunk_path, cancel_event=cancel_event)
        if err:
            raise RuntimeError(err)
        if translate:
            data = _call_openai_translation(chunk_path, prompt=prompt)
        else:
            data = _call_openai_transcription(
                chunk_path, model=model, language=language, prompt=prompt,
            )
        part = (data.get("text") or "").strip()
        if part:
            texts.append(part)
        if not detected:
            lang = data.get("language")
            if isinstance(lang, str) and lang:
                detected = lang
    return _stitch_transcripts(texts), detected


def _process_file(
    path: Path,
    *,
    language: str | None,
    prompt: str | None,
    summarize: bool,
    normalize: bool,
    output_dir: Path,
    model: str,
    translate: bool,
    cancel_event: threading.Event | None,
) -> dict[str, Any]:
    if not path.is_file():
        raise RuntimeError(f"error: no such file: {path}")
    if not _suffix_ok(path):
        raise RuntimeError(
            f"error: unsupported file type {path.suffix!r}; "
            f"supported: {', '.join(sorted(_SUPPORTED_SUFFIXES))}"
        )

    duration = _probe_duration(path, cancel_event=cancel_event)
    detected_language = language

    with tempfile.TemporaryDirectory(prefix="aanya-transcribe-") as td:
        tmpdir = Path(td)
        work = path
        if normalize:
            work = _maybe_normalize(
                path, tmpdir / "normalized.m4a", cancel_event=cancel_event,
            )
            if work != path:
                # Re-probe after a re-encode; keep the original duration if this fails.
                redone = _probe_duration(work, cancel_event=cancel_event)
                if redone > 0:
                    duration = redone

        size = _file_size(work)
        needs_split = size > _MAX_UPLOAD_BYTES
        if needs_split:
            if duration <= 0:
                raise RuntimeError(
                    "error: file is larger than 24MB and duration could not be "
                    "detected (need ffmpeg/ffprobe) so it cannot be split"
                )
            text, detected_language = _transcribe_chunks(
                work,
                duration,
                tmpdir,
                model=model,
                language=language,
                prompt=prompt,
                cancel_event=cancel_event,
                translate=translate,
            )
        else:
            _check_cancel(cancel_event)
            if translate:
                data = _call_openai_translation(work, prompt=prompt)
            else:
                data = _call_openai_transcription(
                    work, model=model, language=language, prompt=prompt,
                )
            text = (data.get("text") or "").strip()
            lang = data.get("language")
            if isinstance(lang, str) and lang:
                detected_language = lang
            api_dur = data.get("duration")
            if duration <= 0 and isinstance(api_dur, (int, float)) and api_dur > 0:
                duration = float(api_dur)

    text = _clean_repetition_loops(text)

    summary: str | None = None
    if summarize:
        summary = _summarize_text(text)

    saved_to = _save_transcript(
        path, text, output_dir, extra={"summary": summary} if summary else None,
    )
    payload: dict[str, Any] = {
        "transcript": text,
        "duration_seconds": round(float(duration), 3) if duration else 0.0,
        "language": detected_language or ("en" if translate else None),
        "saved_to": str(saved_to),
        "source": str(path),
        "model": _TRANSLATE_MODEL if translate else model,
        "translated_to_english": bool(translate),
    }
    if summarize:
        payload["summary"] = summary
    return payload


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------


def _require_path(path: str | None, action: str) -> Path:
    if not path or not str(path).strip():
        raise RuntimeError(f"error: path is required for action '{action}'")
    return _resolve_path(str(path).strip())


def _resolve_output_dir(output_dir: str | None) -> Path:
    if output_dir and str(output_dir).strip():
        return Path(str(output_dir)).expanduser()
    return _default_output_dir()


def _action_transcribe_file(
    path: str | None,
    *,
    language: str | None,
    prompt: str | None,
    summarize: bool,
    normalize: bool,
    output_dir: str | None,
    model: str | None,
    cancel_event: threading.Event | None,
) -> str:
    payload = _process_file(
        _require_path(path, "transcribe_file"),
        language=language or None,
        prompt=prompt or None,
        summarize=bool(summarize),
        normalize=bool(normalize),
        output_dir=_resolve_output_dir(output_dir),
        model=(model or _default_model()).strip() or _default_model(),
        translate=False,
        cancel_event=cancel_event,
    )
    return _dumps(payload)


def _action_transcribe_files(
    paths: list[str] | None,
    *,
    language: str | None,
    prompt: str | None,
    summarize: bool,
    normalize: bool,
    output_dir: str | None,
    model: str | None,
    cancel_event: threading.Event | None,
) -> str:
    if not paths:
        raise RuntimeError("error: paths is required for action 'transcribe_files'")
    if not isinstance(paths, (list, tuple)):
        raise RuntimeError("error: paths must be a list of file paths")
    cleaned = [str(p).strip() for p in paths if str(p).strip()]
    if not cleaned:
        raise RuntimeError("error: paths is required for action 'transcribe_files'")

    results: list[dict[str, Any]] = []
    for raw in cleaned:
        _check_cancel(cancel_event)
        try:
            item = _process_file(
                _resolve_path(raw),
                language=language or None,
                prompt=prompt or None,
                summarize=bool(summarize),
                normalize=bool(normalize),
                output_dir=_resolve_output_dir(output_dir),
                model=(model or _default_model()).strip() or _default_model(),
                translate=False,
                cancel_event=cancel_event,
            )
            results.append(item)
        except _Cancelled:
            raise
        except Exception as exc:
            msg = str(exc)
            if not msg.startswith("error:"):
                msg = f"error: {exc}"
            results.append({"source": raw, "error": msg})
    return _dumps({"count": len(results), "results": results})


def _action_translate_file(
    path: str | None,
    *,
    prompt: str | None,
    summarize: bool,
    normalize: bool,
    output_dir: str | None,
    cancel_event: threading.Event | None,
) -> str:
    payload = _process_file(
        _require_path(path, "translate_file"),
        language=None,
        prompt=prompt or None,
        summarize=bool(summarize),
        normalize=bool(normalize),
        output_dir=_resolve_output_dir(output_dir),
        model=_TRANSLATE_MODEL,
        translate=True,
        cancel_event=cancel_event,
    )
    return _dumps(payload)


def _action_list_models() -> str:
    models = _list_openai_transcribe_models()
    return _dumps({
        "models": models,
        "default": _default_model(),
        "translate_model": _TRANSLATE_MODEL,
        "note": (
            "whisper-1 supports verbose timestamps and is required for "
            "translate_file. gpt-4o-mini-transcribe / gpt-4o-transcribe are "
            "more accurate for transcribe_file."
        ),
    })


def _iter_transcript_files(output_dir: Path) -> list[Path]:
    if not output_dir.is_dir():
        return []
    files = [p for p in output_dir.iterdir() if p.is_file() and p.suffix.lower() == ".txt"]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files


def _action_list_transcripts(output_dir: str | None) -> str:
    folder = _resolve_output_dir(output_dir)
    rows = []
    for p in _iter_transcript_files(folder):
        try:
            size = p.stat().st_size
            mtime = datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")
        except OSError:
            continue
        rows.append({"path": str(p), "name": p.name, "bytes": size, "modified": mtime})
    return _dumps({"output_dir": str(folder), "count": len(rows), "transcripts": rows})


def _resolve_saved(path: str | None, output_dir: str | None, action: str) -> Path:
    if not path or not str(path).strip():
        raise RuntimeError(f"error: path is required for action '{action}'")
    raw = str(path).strip()
    p = Path(raw).expanduser()
    if p.is_file():
        return p.resolve()
    # Treat as a basename inside the transcripts folder.
    candidate = _resolve_output_dir(output_dir) / raw
    if candidate.is_file():
        return candidate.resolve()
    raise RuntimeError(f"error: no such transcript: {raw}")


def _action_get_transcript(path: str | None, output_dir: str | None) -> str:
    dest = _resolve_saved(path, output_dir, "get_transcript")
    text = dest.read_text(encoding="utf-8", errors="replace")
    return _dumps({"path": str(dest), "text": text, "bytes": dest.stat().st_size})


def _action_search_transcripts(query: str | None, output_dir: str | None) -> str:
    q = (query or "").strip()
    if not q:
        raise RuntimeError("error: query is required for action 'search_transcripts'")
    folder = _resolve_output_dir(output_dir)
    needle = q.lower()
    hits = []
    for p in _iter_transcript_files(folder):
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if needle not in text.lower() and needle not in p.name.lower():
            continue
        idx = text.lower().find(needle)
        if idx >= 0:
            start = max(0, idx - 60)
            end = min(len(text), idx + len(q) + 60)
            snippet = text[start:end].replace("\n", " ").strip()
        else:
            snippet = p.name
        hits.append({"path": str(p), "name": p.name, "snippet": snippet})
    return _dumps({"query": q, "count": len(hits), "matches": hits})


def _action_delete_transcript(path: str | None, output_dir: str | None) -> str:
    dest = _resolve_saved(path, output_dir, "delete_transcript")
    dest.unlink()
    return _dumps({"deleted": str(dest)})


def _action_summarize_transcript(path: str | None, output_dir: str | None) -> str:
    dest = _resolve_saved(path, output_dir, "summarize_transcript")
    text = dest.read_text(encoding="utf-8", errors="replace")
    # Don't feed a previously-appended summary block back into the summarizer.
    body = text.split("\n--- summary ---\n", 1)[0].strip()
    summary = _summarize_text(body)
    return _dumps({"path": str(dest), "summary": summary})


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------


def _audio_transcribe(
    action: str,
    path: str | None = None,
    paths: list[str] | None = None,
    language: str | None = None,
    prompt: str | None = None,
    summarize: bool = False,
    normalize: bool = True,
    output_dir: str | None = None,
    model: str | None = None,
    query: str | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    try:
        act = (action or "").strip()
        if act not in _VALID_ACTIONS:
            return (
                "error: unknown action "
                f"{action!r}; expected one of: {', '.join(_VALID_ACTIONS)}"
            )
        lang = (language.strip() if isinstance(language, str) and language.strip() else None)
        pr = (prompt.strip() if isinstance(prompt, str) and prompt.strip() else None)
        mdl = (model.strip() if isinstance(model, str) and model.strip() else None)

        if act == "transcribe_file":
            return _action_transcribe_file(
                path, language=lang, prompt=pr, summarize=summarize,
                normalize=normalize, output_dir=output_dir, model=mdl,
                cancel_event=cancel_event,
            )
        if act == "transcribe_files":
            return _action_transcribe_files(
                paths, language=lang, prompt=pr, summarize=summarize,
                normalize=normalize, output_dir=output_dir, model=mdl,
                cancel_event=cancel_event,
            )
        if act == "translate_file":
            return _action_translate_file(
                path, prompt=pr, summarize=summarize, normalize=normalize,
                output_dir=output_dir, cancel_event=cancel_event,
            )
        if act == "list_models":
            return _action_list_models()
        if act == "list_transcripts":
            return _action_list_transcripts(output_dir)
        if act == "get_transcript":
            return _action_get_transcript(path, output_dir)
        if act == "search_transcripts":
            return _action_search_transcripts(query, output_dir)
        if act == "delete_transcript":
            return _action_delete_transcript(path, output_dir)
        if act == "summarize_transcript":
            return _action_summarize_transcript(path, output_dir)
        return f"error: unhandled action {act}"
    except _Cancelled:
        return "(cancelled)"
    except Exception as exc:  # noqa: BLE001 — tool handlers must not raise
        msg = str(exc)
        if msg.startswith("error:"):
            return msg
        return f"error: {exc}"


register(
    Tool(
        name="audio_transcribe",
        description=(
            "Transcribe local audio and video files (m4a, mp3, wav, aac, flac, ogg, opus, "
            "webm, mp4) using OpenAI's transcription models (Whisper / gpt-4o-mini-transcribe) "
            "with automatic audio chunking for large files, optional loudness normalization, "
            "and optional LLM-driven summarization. Automatically saves transcript outputs to "
            "~/Documents/Transcripts/. Actions: transcribe_file (one path), transcribe_files "
            "(list of paths), translate_file (speech → English via /v1/audio/translations), "
            "list_models (live inventory of transcription models), list_transcripts / "
            "get_transcript / search_transcripts / delete_transcript (local saved files), "
            "summarize_transcript (summarize an already-saved transcript without re-uploading)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(_VALID_ACTIONS),
                    "description": (
                        "transcribe_file: transcribe one local audio/video file (path required). "
                        "transcribe_files: transcribe several files (paths required). "
                        "translate_file: translate speech in one file into English (path). "
                        "list_models: list available OpenAI transcription models. "
                        "list_transcripts: list saved .txt transcripts in output_dir. "
                        "get_transcript: read a saved transcript (path or basename). "
                        "search_transcripts: substring search over saved transcripts (query). "
                        "delete_transcript: delete a saved transcript file (path or basename). "
                        "summarize_transcript: summarize a saved transcript without re-transcribing."
                    ),
                },
                "path": {
                    "type": "string",
                    "description": (
                        "Absolute or ~-relative path to an audio/video file "
                        "(transcribe_file / translate_file) or to a saved transcript "
                        "(get_transcript / delete_transcript / summarize_transcript). "
                        "A bare filename is resolved inside output_dir."
                    ),
                },
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of audio/video file paths for action=transcribe_files.",
                },
                "language": {
                    "type": "string",
                    "description": (
                        "Optional ISO-639-1 language code (e.g. 'en', 'es', 'fr', 'hi'). "
                        "If omitted, the model auto-detects."
                    ),
                },
                "prompt": {
                    "type": "string",
                    "description": (
                        "Optional text prompt to guide transcription style or vocabulary "
                        "(spellings of names, domain terms)."
                    ),
                },
                "summarize": {
                    "type": "boolean",
                    "description": (
                        "If true, generate a structured 3-5 line summary and key points "
                        "via the orchestrator's LLM provider. Default false."
                    ),
                },
                "normalize": {
                    "type": "boolean",
                    "description": (
                        "If true (default), loudness-normalize with ffmpeg when the file "
                        "is quiet before sending it to OpenAI."
                    ),
                },
                "output_dir": {
                    "type": "string",
                    "description": (
                        "Directory for saved transcript .txt files. "
                        "Defaults to ~/Documents/Transcripts/."
                    ),
                },
                "model": {
                    "type": "string",
                    "description": (
                        "OpenAI transcription model. Default gpt-4o-mini-transcribe "
                        "(overridable via OPENAI_TRANSCRIBE_MODEL). Use whisper-1 for "
                        "verbose timestamps; gpt-4o-transcribe for higher accuracy. "
                        "translate_file always uses whisper-1."
                    ),
                },
                "query": {
                    "type": "string",
                    "description": "Search string for action=search_transcripts.",
                },
            },
            "required": ["action"],
        },
        handler=_audio_transcribe,
    )
)


# ---------------------------------------------------------------------------
# CLI: aanya-transcribe <path> [path ...]
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except Exception:
        pass

    parser = argparse.ArgumentParser(
        prog="aanya-transcribe",
        description="Transcribe local audio/video files via OpenAI and save them to ~/Documents/Transcripts/.",
    )
    parser.add_argument("paths", nargs="+", help="Audio or video file path(s)")
    parser.add_argument("--summarize", action="store_true", help="Also generate a short summary")
    parser.add_argument("--no-normalize", action="store_true", help="Skip loudness normalization")
    parser.add_argument("--language", default=None, help="ISO-639-1 language code (auto-detect if omitted)")
    parser.add_argument("--prompt", default=None, help="Vocabulary/style hint for the transcriber")
    parser.add_argument("--output-dir", default=None, help="Where to write .txt transcripts")
    parser.add_argument("--model", default=None, help="OpenAI transcription model")
    parser.add_argument(
        "--translate",
        action="store_true",
        help="Translate speech into English (single file only)",
    )
    args = parser.parse_args(argv if argv is not None else None)

    kwargs: dict[str, Any] = {
        "language": args.language,
        "prompt": args.prompt,
        "summarize": bool(args.summarize),
        "normalize": not bool(args.no_normalize),
        "output_dir": args.output_dir,
        "model": args.model,
    }
    if args.translate:
        if len(args.paths) != 1:
            print("error: --translate accepts exactly one file", file=sys.stderr)
            return 2
        result = _audio_transcribe(action="translate_file", path=args.paths[0], **kwargs)
    elif len(args.paths) == 1:
        result = _audio_transcribe(action="transcribe_file", path=args.paths[0], **kwargs)
    else:
        result = _audio_transcribe(action="transcribe_files", paths=args.paths, **kwargs)

    print(result)
    return 1 if result.startswith("error:") else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
