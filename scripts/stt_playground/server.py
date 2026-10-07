"""STT playground: record or upload audio, run it through every engine, compare.

    .venv/bin/python scripts/stt_playground/server.py     # http://127.0.0.1:8765

Standalone. It does not import or change aanya's voice pipeline (the one optional
exception is the 'load aanya hint' button, which reads the same vocabulary text
aanya feeds Whisper today)."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except Exception:
    pass

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse

import engines

DATA = Path.home() / ".aanya" / "stt_playground"
CLIPS = DATA / "clips"
CLIPS.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="aanya STT playground")


def _to_wav(src: Path, dst: Path) -> None:
    out = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-i", str(src), "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(dst)],
        capture_output=True, text=True)
    if out.returncode != 0:
        raise HTTPException(400, f"could not decode audio: {out.stderr[-200:]}")


def _duration(wav: Path) -> float:
    try:
        import soundfile as sf
        info = sf.info(str(wav))
        return round(info.frames / info.samplerate, 2)
    except Exception:
        return 0.0


def _run_all(wav: Path, ids: list[str], hint: str, locale: str, reference: str) -> list[dict]:
    # Sequential on purpose: engines running at once would fight over the CPU/GPU and skew timings.
    return [engines.run_engine(i, str(wav), hint, locale, reference) for i in ids]


def _meta_path(cid: str) -> Path:
    return CLIPS / f"{cid}.json"


@app.get("/")
def index():
    return FileResponse(HERE / "index.html")


@app.get("/api/engines")
def list_engines():
    return [{"id": e.id, "label": e.label, "group": e.group, "supports_hint": e.supports_hint,
             "note": e.note, "unavailable": e.available()} for e in engines.ENGINES]


@app.get("/api/hint")
def aanya_hint():
    try:
        from orchestrator.voice import vocabulary
        return {"hint": vocabulary.hint(force_refresh=True)}
    except Exception as exc:
        return {"hint": "", "error": str(exc)}


@app.post("/api/transcribe")
async def transcribe(audio: UploadFile = File(...), engines_csv: str = Form(...), hint: str = Form(""),
                     locale: str = Form("en-US"), reference: str = Form(""), label: str = Form(""),
                     save: str = Form("1")):
    ids = [x for x in engines_csv.split(",") if x]
    cid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp) / (audio.filename or "clip.webm")
        raw.write_bytes(await audio.read())
        wav = CLIPS / f"{cid}.wav"
        _to_wav(raw, wav)
    results = _run_all(wav, ids, hint, locale, reference)
    meta = {"id": cid, "label": label or cid, "reference": reference, "duration": _duration(wav), "created": time.time()}
    if save == "1":
        _meta_path(cid).write_text(json.dumps(meta))
    else:
        wav.unlink(missing_ok=True)
    return {"clip": meta, "results": results}


@app.get("/api/clips")
def clips():
    out = []
    for p in sorted(CLIPS.glob("*.json"), reverse=True):
        try:
            out.append(json.loads(p.read_text()))
        except Exception:
            continue
    return out


@app.get("/api/clips/{cid}/audio")
def clip_audio(cid: str):
    p = CLIPS / f"{Path(cid).name}.wav"
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="audio/wav")


@app.post("/api/clips/{cid}/run")
def rerun(cid: str, body: dict):
    wav = CLIPS / f"{Path(cid).name}.wav"
    if not wav.exists():
        raise HTTPException(404)
    meta = json.loads(_meta_path(cid).read_text())
    if "reference" in body:
        meta["reference"] = body["reference"] or ""
        _meta_path(cid).write_text(json.dumps(meta))
    results = _run_all(wav, body.get("engines", []), body.get("hint", ""), body.get("locale", "en-US"), meta["reference"])
    return {"clip": meta, "results": results}


@app.delete("/api/clips/{cid}")
def delete_clip(cid: str):
    for ext in ("wav", "json"):
        (CLIPS / f"{Path(cid).name}.{ext}").unlink(missing_ok=True)
    return {"ok": True}


@app.post("/api/warmup")
def warmup(body: dict):
    """Run each engine once on a second of silence so the first real timing is not a cold start."""
    import numpy as np
    import soundfile as sf
    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "silence.wav"
        sf.write(str(wav), np.zeros(16000, dtype="float32"), 16000)
        res = []
        for i in body.get("engines", []):
            t0 = time.perf_counter()
            r = engines.run_engine(i, str(wav), "", "en-US")
            res.append({"id": i, "ms": round((time.perf_counter() - t0) * 1000), "error": r.get("error")})
    return res


if __name__ == "__main__":
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg is required (brew install ffmpeg)")
    print("STT playground on http://127.0.0.1:8765")
    uvicorn.run(app, host="127.0.0.1", port=8765, log_level="warning")
