"""Save and recall long-form knowledge — the retrievable corpus tier.

When aanya researches or learns something substantial (a reference write-up, a
how-to, a body of findings), it belongs here, not scattered into one-line
`remember` facts and not left only as a file nothing retrieves. A saved
document is chunked, embedded and full-text indexed, and the relevant parts are
pulled back into context automatically on a later request — so "learn X" means
aanya can actually recall and use X, without re-reading the whole file.

Writing the human-readable file is separate and encouraged (keep it under the
canonical ~/Documents/aanya/ location); point `source_path` at it so an excerpt
can say where the full document lives.
"""

from __future__ import annotations

from ..memory import knowledge
from .base import Tool
from .registry import register


def _save_knowledge(title: str, content: str, topic: str = "", source_path: str = "") -> str:
    res = knowledge.ingest_document(
        title, content, topic=(topic or None), source_path=(source_path or None),
    )
    if not res.get("ok"):
        return f"error: {res.get('error', 'could not save')}"
    if res.get("unchanged"):
        return f"Already have '{title}' with the same content — nothing to re-learn."
    return (
        f"Learned '{title}' — stored as {res['chunks']} retrievable sections. "
        "It will surface automatically when a future request relates to it."
    )


def _search_knowledge(query: str, limit: int = 6) -> str:
    try:
        n = max(1, min(12, int(limit)))
    except (TypeError, ValueError):
        n = 6
    hits = knowledge.search(query, limit=n)
    if not hits:
        return "Nothing in your knowledge base matches that."
    out = []
    for h in hits:
        where = h["heading"] or h["title"]
        body = h["body"].strip()
        if len(body) > 1200:
            body = body[:1200].rsplit("\n", 1)[0] + "…"
        src = f"\n[full document: {h['source_path']}]" if h.get("source_path") else ""
        out.append(f"▸ {where} (doc #{h['doc_id']})\n{body}{src}")
    return "\n\n".join(out)


def _list_knowledge() -> str:
    docs = knowledge.list_docs()
    if not docs:
        return "Your knowledge base is empty."
    lines = []
    for d in docs:
        topic = f" [{d['topic']}]" if d.get("topic") else ""
        where = f" — {d['source_path']}" if d.get("source_path") else ""
        lines.append(f"#{d['id']} {d['title']}{topic} ({d['chunks']} sections){where}")
    return "\n".join(lines)


def _forget_knowledge(doc_id) -> str:
    try:
        did = int(doc_id)
    except (TypeError, ValueError):
        return "error: doc_id must be the numeric #id shown by list_knowledge / search_knowledge"
    return f"Forgotten (document #{did})." if knowledge.forget_doc(did) else f"error: no document #{did}"


register(Tool(
    name="save_knowledge",
    aliases={"text": "content", "document": "content", "body": "content", "name": "title", "path": "source_path"},
    description=(
        "Store long-form knowledge so you can RECALL and use it later — the way to actually 'learn' "
        "something, not just file it away. Use this after you research a topic in depth, build up a "
        "reference, or gather a body of findings worth keeping: pass the whole write-up as `content` "
        "(markdown with headings is ideal — it's chunked by section). Unlike `remember` (one short "
        "fact), this holds a full document and makes every part of it retrievable: when a later "
        "request relates to it, the relevant sections are pulled back into your context automatically, "
        "so you don't re-research what you already learned. If you also wrote the document to a file "
        "(keep it under ~/Documents/aanya/), pass its path as `source_path` so an excerpt can point to "
        "the full copy. Idempotent by title: re-saving the same title updates it. Prefer this over "
        "leaving research only in a file — a file is not retrievable; this is."
    ),
    parameters={
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "A clear name for this body of knowledge (e.g. 'Web pentesting reference')."},
            "content": {"type": "string", "description": "The full text to learn. Markdown with # headings is chunked by section for best recall."},
            "topic": {"type": "string", "description": "Optional short topic tag (e.g. 'security', 'acme-reports')."},
            "source_path": {"type": "string", "description": "Optional path to the human-readable file holding the full document, so excerpts can cite it."},
        },
        "required": ["title", "content"],
    },
    handler=_save_knowledge,
    # Read-modify-write on the corpus (dedup by title, replace chunks).
    parallel_safe=False,
))

register(Tool(
    name="search_knowledge",
    description=(
        "Search your own knowledge base — the long-form documents you saved with save_knowledge — and "
        "get the most relevant sections back (hybrid semantic + keyword search). Relevant knowledge is "
        "already surfaced to you automatically each turn, so reach for this when you want to look "
        "something up deliberately, pull more detail than the auto-surfaced excerpt, or find a "
        "document's #id to update or forget it."
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "What to look up in your knowledge base."},
            "limit": {"type": "integer", "description": "Max sections to return (1-12, default 6)."},
        },
        "required": ["query"],
    },
    handler=_search_knowledge,
))

register(Tool(
    name="list_knowledge",
    description="List the documents in your knowledge base (title, topic, size, file path, #id).",
    parameters={"type": "object", "properties": {}},
    handler=_list_knowledge,
))

register(Tool(
    name="forget_knowledge",
    description="Delete a document from your knowledge base by its #id (from list_knowledge / search_knowledge).",
    parameters={
        "type": "object",
        "properties": {"doc_id": {"type": "integer", "description": "The numeric #id of the document to forget."}},
        "required": ["doc_id"],
    },
    handler=_forget_knowledge,
    parallel_safe=False,
))
