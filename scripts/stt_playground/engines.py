"""Speech-to-text engines for the playground. Every engine takes a 16 kHz mono WAV
path and returns text; the runner times it. Nothing here touches aanya itself."""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
APPLE_BIN = Path.home() / ".aanya" / "bin" / "apple_stt"   # built by orchestrator/voice/apple_stt/build.sh
_lock = threading.Lock()
_models: dict[str, object] = {}


@dataclass
class Engine:
    id: str
    label: str
    group: str            # apple | local | cloud
    run: Callable[[str, str, str], str]   # (wav_path, hint, locale) -> text
    supports_hint: bool
    available: Callable[[], str | None]   # None when usable, else the reason it is not
    note: str = ""


def _apple_available() -> str | None:
    return None if APPLE_BIN.exists() else "build it: orchestrator/voice/apple_stt/build.sh"


def _apple(engine: str):
    def run(wav: str, hint: str, locale: str) -> str:
        cmd = [str(APPLE_BIN), "--engine", engine, "--file", wav, "--locale", locale or "en-US"]
        if hint:
            cmd += ["--hint", hint]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        line = (out.stdout.strip().splitlines() or [""])[-1]
        try:
            data = json.loads(line)
        except Exception:
            raise RuntimeError((out.stderr or out.stdout or "no output")[-300:])
        if data.get("error"):
            raise RuntimeError(data["error"])
        return data.get("text", "")
    return run


def _openai(model: str):
    def run(wav: str, hint: str, locale: str) -> str:
        from openai import OpenAI
        client = _models.get("openai") or OpenAI()
        _models["openai"] = client
        kw = {"model": model, "language": (locale or "en-US").split("-")[0]}
        if hint:
            kw["prompt"] = hint
        with open(wav, "rb") as fh:
            return client.audio.transcriptions.create(file=fh, **kw).text
    return run


def _openai_available() -> str | None:
    return None if os.environ.get("OPENAI_API_KEY") else "OPENAI_API_KEY not set"


def _mlx_whisper(repo: str):
    def run(wav: str, hint: str, locale: str) -> str:
        import mlx_whisper
        res = mlx_whisper.transcribe(
            wav, path_or_hf_repo=repo, language=(locale or "en-US").split("-")[0],
            initial_prompt=hint or None, verbose=None, fp16=True,
        )
        return (res.get("text") or "").strip()
    return run


def _parakeet(repo: str):
    def run(wav: str, hint: str, locale: str) -> str:
        from parakeet_mlx import from_pretrained
        with _lock:
            model = _models.get(repo)
            if model is None:
                model = _models[repo] = from_pretrained(repo)
        return model.transcribe(wav).text.strip()
    return run


def _module_available(mod: str) -> Callable[[], str | None]:
    def check() -> str | None:
        try:
            __import__(mod)
            return None
        except Exception as exc:
            return f"pip install {mod.replace('_', '-')} ({exc.__class__.__name__})"
    return check


ENGINES: list[Engine] = [
    Engine("apple_analyzer", "Apple SpeechAnalyzer", "apple", _apple("analyzer"), True, _apple_available,
           "macOS 26 on-device transcriber"),
    Engine("apple_dictation", "Apple DictationTranscriber", "apple", _apple("dictation"), True, _apple_available,
           "macOS 26 dictation-style model"),
    Engine("apple_legacy", "Apple SFSpeechRecognizer", "apple", _apple("legacy"), True, _apple_available,
           "classic API, forced on-device when supported"),
    Engine("mlx_tiny", "Whisper tiny (local)", "local", _mlx_whisper("mlx-community/whisper-tiny-mlx"), True,
           _module_available("mlx_whisper"), "~75 MB"),
    Engine("mlx_base", "Whisper base (local)", "local", _mlx_whisper("mlx-community/whisper-base-mlx"), True,
           _module_available("mlx_whisper"), "~140 MB"),
    Engine("mlx_small", "Whisper small (local)", "local", _mlx_whisper("mlx-community/whisper-small-mlx"), True,
           _module_available("mlx_whisper"), "~460 MB"),
    Engine("mlx_turbo", "Whisper large-v3-turbo (local)", "local",
           _mlx_whisper("mlx-community/whisper-large-v3-turbo"), True, _module_available("mlx_whisper"),
           "~1.6 GB, best local Whisper"),
    Engine("parakeet", "NVIDIA Parakeet v2 (local)", "local", _parakeet("mlx-community/parakeet-tdt-0.6b-v2"), False,
           _module_available("parakeet_mlx"), "English only, no vocabulary hint"),
    Engine("openai_whisper1", "OpenAI whisper-1 (current)", "cloud", _openai("whisper-1"), True, _openai_available,
           "what aanya uses today"),
    Engine("openai_4o_mini", "OpenAI gpt-4o-mini-transcribe", "cloud", _openai("gpt-4o-mini-transcribe"), True,
           _openai_available),
    Engine("openai_4o", "OpenAI gpt-4o-transcribe", "cloud", _openai("gpt-4o-transcribe"), True, _openai_available),
]
BY_ID = {e.id: e for e in ENGINES}


# ---------------------------------------------------------------- scoring
def _words(text: str) -> list[str]:
    return re.sub(r"[^a-z0-9' ]+", " ", (text or "").lower().replace("-", " ")).split()


def wer(reference: str, hypothesis: str) -> float | None:
    ref, hyp = _words(reference), _words(hypothesis)
    if not ref:
        return None
    prev = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        cur = [i]
        for j, h in enumerate(hyp, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (r != h)))
        prev = cur
    return round(prev[-1] / len(ref), 3)


def run_engine(engine_id: str, wav: str, hint: str, locale: str, reference: str = "") -> dict:
    eng = BY_ID.get(engine_id)
    if eng is None:
        return {"id": engine_id, "error": "unknown engine"}
    why = eng.available()
    if why:
        return {"id": engine_id, "error": why}
    result: dict = {"id": engine_id, "label": eng.label, "group": eng.group}
    try:
        first = engine_id not in _models and eng.group == "local"
        t0 = time.perf_counter()
        text = eng.run(wav, hint if eng.supports_hint else "", locale)
        total = (time.perf_counter() - t0) * 1000
        if first:   # first call of a local model includes download + load; measure a clean second pass
            t1 = time.perf_counter()
            text = eng.run(wav, hint if eng.supports_hint else "", locale)
            result["cold_ms"] = round(total)
            total = (time.perf_counter() - t1) * 1000
            _models.setdefault(engine_id, True)
        result.update(text=text, ms=round(total))
        if reference:
            result["wer"] = wer(reference, text)
    except Exception as exc:
        result["error"] = f"{exc.__class__.__name__}: {exc}"[:400]
    return result
