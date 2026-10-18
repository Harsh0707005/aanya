"""Turn a learn-mode timeline + keyframes into structured, reusable knowledge.

Goes through the ModelProvider abstraction (images via Message.images) using
the same cheap, fast vision model the screen-snip path benchmarked
(screen_snip._load_provider: gpt-4.1-mini when an OpenAI key exists). One call
per chunk of at most FRAMES_PER_CHUNK frames, then — only when there was more
than one chunk — one text-only call that merges the partial results. A
typical 3-5 minute demonstration is one or two calls.
"""
from __future__ import annotations

import json
import re

from ..providers.base import Message

_ALLOWED_STEP_TOOLS = {
    "browser_navigate", "browser_click", "browser_type", "browser_select_option",
    "browser_wait_for", "browser_snapshot", "browser_press_key", "desktop_control", "run_shell",
}
_SITE_KINDS = {"page", "path", "selector", "action", "api", "gotcha", "note"}
_APP_KINDS = {"quirk", "approach", "element", "path", "note"}

SCHEMA_TEXT = """{
  "title": "short name for what was taught, e.g. 'Checking grades and attendance on the VIT portal'",
  "summary": "2-4 plain sentences: what the user demonstrated and the key things to remember",
  "topic": "the subject in a few words",
  "sites": [{"host": "portal.example.edu", "landmarks": [
      {"kind": "page|path|selector|action|gotcha|note", "note": "Grades: Academics > Results (https://portal.example.edu/results)"}]}],
  "apps": [{"app": "App name", "notes": [{"kind": "path|element|approach|quirk|note", "note": "..."}]}],
  "procedures": [{
      "title": "Check attendance on the university portal",
      "description": "one sentence: what it does and when to use it",
      "where": "portal.example.edu or the app name",
      "params": [{"name": "subject", "description": "optional course name"}],
      "steps": [
        {"tool": "browser_navigate", "arguments": {"url": "https://portal.example.edu/login"}},
        {"tool": "browser_click", "arguments": {"element": "Academics menu"}},
        {"tool": "browser_click", "arguments": {"element": "Attendance"}}],
      "steps_text": ["Open https://portal.example.edu/login (already signed in)", "Click Academics", "Click Attendance"]}],
  "facts": ["Attendance on the VIT portal is under Academics > Attendance"]
}"""

_SYSTEM = (
    "You are watching a screen recording in which a person TEACHES an assistant how to use a website or an app, "
    "the way they would show a colleague. You get a timeline of what happened (pages visited, clicks with the "
    "label of the thing clicked, typed text, and what the person SAID while doing it) plus keyframes from the "
    "recording. Extract only reusable knowledge so the assistant can later do the same thing on its own: where "
    "things are (exact URLs/paths, menu routes, button and link labels), step-by-step procedures, and the tips, "
    "warnings and facts the person narrated. The person's narration is the most important signal: when they say "
    "'if you want X, go here', record exactly where 'here' is from the clicks, URLs and frames around that moment. "
    "People correct themselves while talking: when they say something and then take it back ('sorry, not that', "
    "'no wait', 'I mean', 'actually it's', 'just a second... it's'), the LATER statement replaces the earlier one "
    "and the earlier one is discarded entirely, exactly as a person listening would understand it. Never record "
    "both versions, and never offer the misspoken one as an alternative ('X or Y'). When narration and the "
    "timeline disagree about an address, the URLs the browser actually visited are the truth. "
    "Return ONE procedure per distinct task the person showed; different wordings, partial versions or extra "
    "detail about the same task are merged into that single procedure, never returned as separate procedures. "
    "Rules: never include passwords, codes, personal data values (grades, marks, balances, names of other people) "
    "or anything shown as <redacted> — record WHERE something is, not its current value. Use real URLs and labels "
    "from the timeline; do not invent pages. Learn only what the person deliberately DEMONSTRATED or SAID: text "
    "that merely happens to be visible on screen (logs, documents, other windows) is not a lesson — if nothing "
    "was really demonstrated, return empty lists and say so in the summary. CHOOSE THE FASTEST TOOL PER STEP: "
    "for a step on a WEB PAGE prefer the browser tools — browser_navigate {url}, browser_click {element}, "
    "browser_type {element, text}, browser_select_option {element, values}, browser_wait_for {text}, "
    "browser_snapshot {} — identifying each control by its VISIBLE LABEL (the button/link/field text), because "
    "aanya runs these in her own Chrome and clicks by label, far faster and more reliable than screenshots. Use "
    "desktop_control (computer use by screenshot) ONLY for a native desktop app, or for a web page that must stay "
    "in the user's own already-signed-in browser that aanya cannot drive. One procedure MAY MIX tools across "
    "surfaces (browser_* for the website part, then desktop_control for a desktop app) in the demonstrated order; "
    "do not split one task into separate procedures just because it crossed from a browser to an app. A value that "
    "changes per use becomes a {{param}} placeholder declared in params. A desktop step with no expressible tool "
    "call may be left in steps_text. "
    "Reply with ONE JSON object only, in exactly this shape (omit empty lists):\n" + SCHEMA_TEXT
)

_MERGE_SYSTEM = (
    "You merge partial notes extracted from consecutive parts of ONE teaching recording into a single final "
    "result. Combine duplicates, keep every distinct landmark, procedure and fact, join procedures that were "
    "split across parts into one complete procedure in order, and write one title and summary for the whole "
    "recording. A later self-correction by the person replaces what they said before it; keep only the corrected "
    "version. Same privacy rules: no secrets or personal values. Reply with ONE JSON object only, in exactly "
    "this shape:\n" + SCHEMA_TEXT
)


def _parse(text: str) -> dict | None:
    from ..memory.consolidate import _parse_json

    data = _parse_json(text or "")
    return data if isinstance(data, dict) else None


def _clean_str(v, cap: int = 400) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()[:cap]


def normalize(data: dict | None, topic: str = "") -> dict:
    """Coerce a model reply into the schema, dropping anything malformed."""
    data = data if isinstance(data, dict) else {}
    out = {
        "title": _clean_str(data.get("title"), 160) or _clean_str(topic, 160) or "Learned session",
        "summary": _clean_str(data.get("summary"), 1200),
        "topic": _clean_str(data.get("topic") or topic, 160),
        "sites": [], "apps": [], "procedures": [], "facts": [],
    }
    for s in data.get("sites") or []:
        if not isinstance(s, dict):
            continue
        host = _clean_str(s.get("host"), 200)
        marks = []
        for lm in s.get("landmarks") or []:
            if isinstance(lm, dict) and _clean_str(lm.get("note")):
                kind = str(lm.get("kind") or "note").lower()
                marks.append({"kind": kind if kind in _SITE_KINDS else "note", "note": _clean_str(lm.get("note"))})
        if host and marks:
            out["sites"].append({"host": host, "landmarks": marks})
    for a in data.get("apps") or []:
        if not isinstance(a, dict):
            continue
        app = _clean_str(a.get("app"), 120)
        notes = []
        for n in a.get("notes") or []:
            if isinstance(n, dict) and _clean_str(n.get("note")):
                kind = str(n.get("kind") or "note").lower()
                notes.append({"kind": kind if kind in _APP_KINDS else "note", "note": _clean_str(n.get("note"))})
        if app and notes:
            out["apps"].append({"app": app, "notes": notes})
    for p in data.get("procedures") or []:
        if not isinstance(p, dict) or not _clean_str(p.get("title")):
            continue
        steps = []
        for st in p.get("steps") or []:
            if isinstance(st, dict) and st.get("tool") in _ALLOWED_STEP_TOOLS and isinstance(st.get("arguments"), dict):
                steps.append({"tool": st["tool"], "arguments": st["arguments"]})
        params = [{"name": _clean_str(x.get("name"), 60), "description": _clean_str(x.get("description"), 200)}
                  for x in (p.get("params") or []) if isinstance(x, dict) and _clean_str(x.get("name"), 60)]
        out["procedures"].append({
            "title": _clean_str(p.get("title"), 160),
            "description": _clean_str(p.get("description"), 400),
            "where": _clean_str(p.get("where"), 200),
            "params": params,
            "steps": steps,
            "steps_text": [_clean_str(x, 300) for x in (p.get("steps_text") or []) if _clean_str(x, 300)][:30],
        })
    out["facts"] = [_clean_str(f, 400) for f in (data.get("facts") or []) if _clean_str(f, 400)][:20]
    return out


def _load_provider():
    from .. import screen_snip

    return screen_snip._load_provider()


def _call(provider, messages: list[Message], system: str, timeout_s: float = 120.0) -> str:
    import concurrent.futures as cf

    pool = cf.ThreadPoolExecutor(max_workers=1)
    try:
        fut = pool.submit(provider.complete, messages, None, system)
        resp = fut.result(timeout=timeout_s)
        return getattr(resp, "content", "") or ""
    finally:
        pool.shutdown(wait=False)


def _stamp(ms: int) -> str:
    s = max(0, int(ms)) // 1000
    return f"{s // 60:02d}:{s % 60:02d}"


def _ref_block(references: str) -> str:
    if not references.strip():
        return ""
    return (
        "\n\nREFERENCE MATERIAL the user told you to consult to understand this better "
        "(e.g. 'refer to the file/codebase at ...'). Use it to form ACCURATE landmarks, steps "
        "and facts — resolve what the demonstration was really doing. Do NOT turn reading these "
        "references into workflow steps; they are learning-time context, not part of the "
        "procedure to repeat:\n" + references[:30000]
    )


def extract(chunks: list[dict], images: dict[int, str], *, topic: str = "", provider=None,
            references: str = "") -> dict:
    """``chunks`` from timeline.chunks(); ``images`` maps a frame's t_ms to its
    base64 JPEG. Returns normalized knowledge. Raises if the model is unusable."""
    provider = provider or _load_provider()
    partials: list[dict] = []
    n = len(chunks)
    for i, ch in enumerate(chunks):
        frames = [f for f in ch.get("frames", []) if f["t_ms"] in images]
        legend = "\n".join(f"Image {k + 1}: at {_stamp(f['t_ms'])} ({f['reason']})" for k, f in enumerate(frames))
        text = (
            (f"What the user said they are teaching: {topic}\n" if topic else "")
            + (f"This is part {i + 1} of {n} of the recording.\n" if n > 1 else "")
            + "\nTimeline:\n" + (ch.get("text") or "(no events)")
            + ("\n\nKeyframes, in order:\n" + legend if legend else "")
            + _ref_block(references)
        )
        msg = Message(role="user", content=text, images=[images[f["t_ms"]] for f in frames])
        raw = _call(provider, [msg], _SYSTEM)
        partials.append(normalize(_parse(raw), topic))
    if len(partials) == 1:
        return partials[0]
    merged_raw = _call(provider, [Message(role="user", content=(
        (f"Topic: {topic}\n" if topic else "") + "Partial results, in recording order:\n"
        + json.dumps(partials, ensure_ascii=False) + _ref_block(references)))], _MERGE_SYSTEM)
    merged = _parse(merged_raw)
    if merged is None:
        # The merge call failed to produce JSON: fall back to a plain union.
        merged = {"title": partials[0]["title"], "summary": " ".join(p["summary"] for p in partials if p["summary"]),
                  "topic": topic, "sites": [s for p in partials for s in p["sites"]],
                  "apps": [a for p in partials for a in p["apps"]],
                  "procedures": [x for p in partials for x in p["procedures"]],
                  "facts": [f for p in partials for f in p["facts"]]}
    return normalize(merged, topic)
