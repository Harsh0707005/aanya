"""Matching a request against saved workflows.

Surfaces only a POINTER (id/title/description/mode/params), never the full
step list — the same lightweight-disclosure principle already used for tool
schemas past the tool-count threshold (see tool_selection.py): resolving the
concrete steps costs a `run_workflow` call, so a request that doesn't actually
use a matching workflow never pays for the detail.

No pgvector, same as memory/retrieval.py — cosine computed in Python over
whatever's in the (small, personal-scale) `workflows` table.
"""

import json
import re

import numpy as np

from ..memory.embeddings import embed
from . import store

# Saved from the days when an edit to a file meant writing a script for it. One
# edit_file call does these now, so following the old recipe is the slow way.
# Skipped when matching (not deleted): only routines whose every step is a script
# or a look at the result, and which are about a plain edit.
_BY_SCRIPT = {"workspace_shell", "run_shell", "terminal", "send_file", "view_image", "read_file", "wait_for", "share_with_user", "cursor_agent", "claude_code"}
_PLAIN_EDIT = re.compile(
    r"\b(remove|replace|change|swap)\b.{0,30}\bbackground|\bcut-?out\b|\b(crop|resiz|compress|watermark|collage|trim|rotat|caption|mute|merge|split|convert|redact|composite|overlay)\w*\b.{0,60}"
    r"\b(image|photo|picture|pdf|video|clip|reel|audio|slide|docx?|word|png|jpe?g|file)s?\b|\b(image|photo|picture|pdf|video|clip|reel|slide)s?\b.{0,40}\b(crop|resiz|compress|watermark|trim|merge|rotat)\w*", re.I)


def _outdated(w: dict) -> bool:
    if not _PLAIN_EDIT.search(str(w.get("title") or "")):
        return False
    try:
        steps = w.get("steps")
        steps = json.loads(steps) if isinstance(steps, str) else steps
        tools = {str(s.get("tool") or s.get("tool_name") or "") for s in steps or [] if isinstance(s, dict)}
    except (TypeError, ValueError):
        return False
    return bool(tools) and tools <= _BY_SCRIPT


_TOP_K = 2
_MIN_SCORE = 0.30


def _cosine(q: np.ndarray, qn: float, embedding) -> float:
    if not embedding:
        return 0.0
    v = np.asarray(embedding, dtype=np.float32)
    if v.shape != q.shape:
        return 0.0  # embedding from a different model — not comparable
    vn = float(np.linalg.norm(v))
    if vn == 0:
        return 0.0
    return float(np.dot(q, v) / (qn * vn))


def relevant_workflows(query: str) -> str:
    """Active saved workflows whose description plausibly matches `query`,
    formatted for injection into the system prompt. Empty string (never an
    error) if embeddings are unavailable, the DB is unreachable, or nothing
    saved yet clears the floor — matches every other retrieval helper's
    graceful-degradation contract."""
    q_emb = embed(query)
    if q_emb is None:
        return ""
    workflows = [w for w in store.all_active() if not _outdated(w)]
    if not workflows:
        return ""

    q = np.asarray(q_emb, dtype=np.float32)
    qn = float(np.linalg.norm(q))
    if qn == 0:
        return ""

    scored = [
        (score, w) for w in workflows
        if (score := _cosine(q, qn, w.get("description_embedding"))) >= _MIN_SCORE
    ]
    if not scored:
        return ""
    scored.sort(key=lambda pair: -pair[0])

    lines = []
    for _score, w in scored[:_TOP_K]:
        try:
            params = json.loads(w.get("params") or "[]")
        except (TypeError, ValueError):
            params = []
        param_names = ", ".join(p.get("name", "?") for p in params if isinstance(p, dict)) or "none"
        lines.append(
            f"#{w['id']} [{w['mode']}] {w['title']} — {w['description']} "
            f"(params: {param_names}; used {w['use_count']}x)"
        )
    return "\n".join(lines)
