"""Change files the person has: one call, a chain of steps, seconds.

Before this, "merge these PDFs", "trim the video to 20 seconds", "change the
date in this letter" each started a background worker that wrote a script for
it: 1 to 20 minutes measured in real use. The editing itself is
file_edit/worker.py, run by python3 inside the person's own sandbox.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
from pathlib import Path

from .. import agent_cgroup, agent_sandbox, user_workspace
from .base import Tool
from .registry import register

_WORKER = Path(__file__).resolve().parent.parent / "file_edit" / "worker.py"
_TIMEOUT = 285
_AT_ONCE = threading.BoundedSemaphore(3)     # video work is heavy; the rest wait their turn
# The careful cutout (hair, ears, jewellery) needs 6.8 GB for a few seconds, so
# one at a time and only when that much is free; otherwise a light one is used.
_ONE_CUTOUT = threading.BoundedSemaphore(1)
_CUTOUT_FREE_MB, _CUTOUT_MB, _MEMORY_MB = 9500, 7600, 3072
_FILE_KEYS = ("image", "audio", "background")


def _find(raw: str) -> tuple[Path | None, str | None]:
    """The file meant by a path or just a name."""
    raw = str(raw or "").strip().strip("`\"'")
    path, problem = user_workspace.confine(raw)
    if path is not None and not problem and path.is_file():
        return path, None
    name = os.path.basename(raw)
    # A name sent twice is kept as name-2.pdf: the newest one is the one they mean.
    stem, ext = os.path.splitext(user_workspace.safe_filename(name))
    again = re.compile(re.escape(stem) + r"-\d{1,3}" + re.escape(ext))
    spots = [user_workspace.subdir("files"), user_workspace.subdir("out")]
    if not user_workspace.confined():
        from .. import attachments

        spots.append(attachments.upload_dir())
    found = []
    for folder in spots:
        try:
            found += [f for f in folder.iterdir() if f.is_file() and (f.name == name or again.fullmatch(f.name) or f.name.endswith("_" + name) and len(f.name) == len(name) + 33
                      or f.name == user_workspace.safe_filename(name))]
        except OSError:
            continue
    if found:
        return max(found, key=lambda f: f.stat().st_mtime), None
    if problem:
        return None, problem
    here = sorted((f for folder in spots[:2] if folder.is_dir() for f in folder.iterdir() if f.is_file()), key=lambda f: -f.stat().st_mtime)[:12]
    return None, f"error: no file named {raw!r}. Recent files here: " + (", ".join(f.name for f in here) or "none")


def command(paths: list[str], steps: list[dict], out: Path, name: str = "") -> tuple[list | None, dict | None, str | None]:
    """The sandboxed command that runs the editor on these files (file_preview.py uses it too)."""
    out.mkdir(parents=True, exist_ok=True)
    job = json.dumps({"files": paths, "steps": steps, "out": str(out), "name": name})
    python = "/usr/bin/python3" if user_workspace.confined() and os.path.exists("/usr/bin/python3") else sys.executable
    return agent_sandbox.prepare("shell", [python, "-", job], str(out))


def _edit_file(files, steps, name: str | None = None) -> str:
    files = [files] if isinstance(files, str) else list(files or [])
    if isinstance(steps, str):
        try:
            steps = json.loads(steps)
        except ValueError:
            steps = [{"do": steps}]
    steps = [steps] if isinstance(steps, dict) else list(steps or [])
    if not files or not steps:
        return 'error: give files and steps, e.g. files=["invoice.pdf"], steps=[{"do": "replace_text", "changes": {"Dec 10": "Dec 20"}}]'
    if len(files) > 60 or len(steps) > 20:
        return "error: at most 60 files and 20 steps in one call"
    paths, clean = [], []
    for f in files:
        p, problem = _find(f)
        if problem or p is None:
            return problem or f"error: no file {f}"
        paths.append(str(p))
    for s in steps:
        s = dict(s) if isinstance(s, dict) else {"do": str(s)}
        s.setdefault("do", s.pop("action", s.pop("op", "")))
        for key in _FILE_KEYS:
            v = s.get(key)
            if not v or str(v).isdigit() or (key == "background" and "." not in str(v)):
                continue
            p, problem = _find(v)
            if problem or p is None:
                return problem or f"error: no file {v}"
            s[key] = str(p)
        clean.append(s)
    cutout = any("background" in str(s["do"]) or "cutout" in str(s["do"]) for s in clean)
    careful = cutout and _free_mb() >= _CUTOUT_FREE_MB
    if cutout and not careful:
        for s in clean:
            s.setdefault("light", True)
    argv, env, problem = command(paths, clean, user_workspace.subdir("out"), name or "")
    if problem:
        return "error: files can't be edited on this server right now (its sandbox is not available)"
    with _AT_ONCE, (_ONE_CUTOUT if cutout else contextlib.nullcontext()):
        result = _run(argv, env, _CUTOUT_MB if careful else _MEMORY_MB)
    if result.get("error"):
        return f"error: {result['error']}"
    return _report(result, paths)


def _free_mb() -> int:
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            return next(int(ln.split()[1]) // 1024 for ln in fh if ln.startswith("MemAvailable"))
    except (OSError, StopIteration, ValueError):
        return 1 << 20          # not Linux: the owner's own computer, which manages memory itself


def _run(argv, env, memory_mb: int = _MEMORY_MB) -> dict:
    allowance = agent_cgroup.Allowance("edit", mb=memory_mb if agent_cgroup.enabled() else None)
    try:
        proc = subprocess.Popen(argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace",
                                start_new_session=True, preexec_fn=allowance.preexec_fn())
    except OSError as exc:
        allowance.finish()
        return {"error": f"could not start the editor: {exc}"}
    late = threading.Event()

    def stop():
        late.set()
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass

    timer = threading.Timer(_TIMEOUT, stop)
    timer.daemon = True
    timer.start()
    try:
        out, err = proc.communicate(_WORKER.read_text(encoding="utf-8"))
    finally:
        timer.cancel()
    memory = allowance.finish()
    if late.is_set():
        return {"error": f"it was still going after {_TIMEOUT} seconds and was stopped; do a shorter piece"}
    try:
        return json.loads((out or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": "the file is too big to edit here" if memory else f"the editor stopped: {(err or '').strip()[-300:]}"}


def _report(result: dict, sources: list[str]) -> str:
    made, notes, text = result.get("files") or [], result.get("notes") or [], result.get("text") or ""
    lines = []
    if made:
        from .. import outbound_files

        # An edit of something already attached in this reply replaces it: one finished file, not each stage.
        outbound_files.withdraw([f for f in sources if f not in made])
        sent = []
        for f in made[:12]:
            try:
                sent.append(outbound_files.save_outbound(f)["filename"])
            except Exception as exc:  # noqa: BLE001
                notes.append(f"{os.path.basename(f)} could not be attached: {exc}")
        if sent:
            lines.append("Done, and attached to your reply (do not send again, do not give paths): " + "; ".join(result.get("about") or sent))
        if len(made) > 12:
            lines.append(f"{len(made)} files were made; the first 12 are attached. All are in out/ (convert or zip them in the shell if needed).")
        lines.append("Kept as: " + ", ".join(made[:12]))
    lines += [f"Note: {n}" for n in notes]
    if text:
        lines.append(text)
    return "\n".join(lines) or "Nothing was changed."


register(Tool(
    name="edit_file",
    description=(
        "Change a file the person sent or you made, in seconds, instead of writing a script: PDF, Word, Excel, PowerPoint, pictures, video, audio. "
        "Steps run in order on the result of the one before, so do everything asked in ONE call. The finished file is attached by itself.\n"
        "ANY: info (exact text, fields, sizes, durations; use when you need to see inside first), convert {to: pdf|docx|xlsx|csv|txt|png|jpg|webp|mp4|gif|mp3...}, merge (PDFs, documents and pictures into one PDF; or clips {crossfade}).\n"
        "PDF: replace_text {changes: {\"old\": \"new\"}, pages}, redact {texts: [..]}, keep_pages/delete_pages {pages: \"1-3,5\"} (keep_pages in another order reorders), split {parts: [\"1-5\",\"6-9\"]}, rotate {degrees, pages}, add_text {text, page, position | x,y, size, color}, "
        "add_image {image, page, position, width} (signature, stamp, logo), watermark {text}, page_numbers {position, format: \"{n} of {total}\"}, fill_form {values}, compress {max_mb}, protect/unlock {password}.\n"
        "WORD/POWERPOINT/EXCEL (layout, styles and charts stay): replace_text {changes} (an empty new text removes the line), keep_pages/delete_pages for slides, set_cells {sheet, cells: {\"B2\": 450, \"C9\": \"=SUM(C2:C8)\"}}.\n"
        "PICTURE: resize {width, height | percent | max}, crop {aspect: \"1:1\" | box: [left,top,right,bottom], position}, pad {aspect, color | \"blur\"}, text {text, position, size, color, background}, overlay {image, position, scale, opacity}, adjust {auto, brightness, contrast, saturation, sharpness, grayscale, blur}, "
        "blur_area {boxes, pixelate}, rotate {degrees | flip}, round {circle}, compress {max_kb}, remove_background {background: colour or picture, trim} (true pixels, faces untouched), collage {columns, aspect}, slideshow {seconds, aspect} (photos to video).\n"
        "VIDEO/AUDIO: trim {start, end | length}, cut_out {start, end}, aspect {aspect: \"9:16\", fit: blur|crop|pad}, resize, crop, speed {factor}, compress {max_mb}, text {text, start, end, position}, captions {lines: [{text,start,end}]}, overlay {image}, add_audio {audio, keep, volume}, mute, extract_audio, "
        "volume {volume | normalize}, fade {seconds}, rotate, adjust, reverse, gif {start, length}, frame {times}.\n"
        "Times are seconds or m:ss. Positions are words like \"top right\". Brightness and the like: 1 is unchanged, 1.2 is more. To redraw or invent content in a picture use make_image; a NEW document is make_file."
    ),
    parameters={
        "type": "object",
        "properties": {
            "files": {"type": "array", "items": {"type": "string"}, "description": "File names or paths, in the order they matter (the first is the main one)."},
            "steps": {"type": "array", "items": {"type": "object", "properties": {"do": {"type": "string"}}, "required": ["do"]},
                      "description": 'E.g. [{"do": "trim", "start": "0:05", "end": "0:25"}, {"do": "aspect", "aspect": "9:16"}, {"do": "compress", "max_mb": 15}]'},
            "name": {"type": "string", "description": "Name for the result, without extension."},
        },
        "required": ["files", "steps"],
    },
    handler=_edit_file,
    aliases={"file": "files", "path": "files", "operations": "steps", "actions": "steps", "filename": "name", "output_name": "name"},
))
