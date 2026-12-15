"""Self-editing memory: tools that let aanya manage her own long-term memory in
the moment, instead of only via background consolidation — remember something
now, correct/forget a memory, or search what she knows. Same store, dedup,
supersession, and entity-linking the consolidation pass uses."""

from ..memory import consolidate, retrieval, store
from ..memory.embeddings import embed
from .base import Tool
from .registry import register

_TYPES = {"user", "project", "feedback", "reference"}


def _remember(content: str, type: str = "user", entities=None) -> str:
    content = (content or "").strip()
    if not content:
        return "error: nothing to remember (content is empty)"
    type = (type or "user").strip().lower()
    if type not in _TYPES:
        type = "user"
    if embed(content) is None:
        return "error: can't save memory — embeddings are unavailable (no OPENAI_API_KEY set)."
    # Reuse consolidation's dedup + supersession + entity-attach. confidence 1.0
    # because the user asked for this explicitly (strongest provenance).
    ents = [str(e) for e in (entities or []) if str(e).strip()]
    mem_id, _ent_ids = consolidate._store_fact(
        None,  # dedup against the nearest memories via the vector index, not a full load
        {"type": type, "content": content, "confidence": 1.0, "entities": ents},
    )
    if mem_id is None:
        return "Already knew that — nothing new to save."
    tail = f" (linked to {', '.join(ents)})" if ents else ""
    return f"Saved to memory (#{mem_id}){tail}."


def _search_memory(query: str, include_archived: bool = False) -> str:
    query = (query or "").strip()
    if not query:
        return "error: provide something to search for"
    hits = retrieval.retrieve(query, top_k=10, include_archived=bool(include_archived))
    chats = _past_chats(query)
    if not hits:
        return chats or "No matching memories, and nothing about this in past chats."
    lines = [
        f"#{m['id']} ({m['type']}, confidence {float(m.get('confidence') or 0.7):.1f}"
        f"{', archived' if m.get('archived') else ''}): {m['content']}"
        for m in hits
    ]
    return "\n".join(lines) + (f"\n\n{chats}" if chats else "")


def _past_chats(query: str) -> str:
    rows = store.search_exchanges(query)
    if not rows:
        return ""
    from .. import user_time

    tz = user_time.tz()
    return "FROM PAST CHATS (what was asked, and part of the answer then):\n" + "\n".join(
        f"- {r['when'].astimezone(tz):%d %b %Y}: they asked \"{r['asked']}\". {r['snippet']}" for r in rows)


def _forget(memory_id) -> str:
    try:
        mid = int(memory_id)
    except (TypeError, ValueError):
        return "error: memory_id must be the numeric #id shown by search_memory"
    if store.delete_memory(mid):
        return f"Forgotten (memory #{mid} deleted)."
    return f"error: no memory #{mid} (use search_memory to find the right id)"


def _update_memory(memory_id, new_content: str) -> str:
    try:
        mid = int(memory_id)
    except (TypeError, ValueError):
        return "error: memory_id must be the numeric #id shown by search_memory"
    new_content = (new_content or "").strip()
    if not new_content:
        return "error: new_content is empty"
    emb = embed(new_content)
    if emb is None:
        return "error: can't update — embeddings are unavailable (no OPENAI_API_KEY set)."
    if store.update_memory(mid, new_content, emb):
        return f"Updated memory #{mid}."
    return f"error: no memory #{mid} (use search_memory to find the right id)"


register(Tool(
    name="remember",
    aliases={'fact': 'content', 'text': 'content', 'memory': 'content'},
    description=(
        "Save a durable fact to your long-term memory right now, when the user tells you something "
        "worth remembering going forward ('remember that I prefer X', 'my flight is on the 3rd', "
        "'call me Harsh') — instead of waiting for background consolidation. Use for lasting facts "
        "about the user, their projects, preferences, or where things live; not for one-off answers "
        "or ephemeral state. It dedups automatically (won't double-store) and can attach the fact to "
        "the real-world things it's about via `entities`."
    ),
    parameters={
        "type": "object",
        "properties": {
            "content": {"type": "string", "description": "The fact, as a standalone sentence that will make sense later without this conversation."},
            "type": {"type": "string", "enum": ["user", "project", "feedback", "reference"], "description": "user=about them/their preferences; project=ongoing work/decisions; feedback=how they want you to work; reference=where info lives. Defaults to 'user'."},
            "entities": {"type": "array", "items": {"type": "string"}, "description": "Optional: the real-world things this fact is about (a person, project, company, service), by their fullest proper name, so it connects to related memories."},
        },
        "required": ["content"],
    },
    handler=_remember,
    # Not concurrency-safe: read-modify-write on shared memory (reads current
    # memories, then writes) — parallel calls would defeat dedup/supersession.
    parallel_safe=False,
))

register(Tool(
    name="search_memory",
    description=(
        "Search your own long-term memory and get matching facts back WITH their #ids, plus the parts of past "
        "chats that talk about it. Use it whenever they refer to something from before (a plan, a name, a file, "
        "\"what did we decide\"); search with the names and nouns. Also use it to check what you already know about something, or to find the id of a memory you need to "
        "update or forget. Returns the most relevant memories (hybrid semantic + keyword + entity "
        "search, reranked by recency/usage/confidence), each with its id, type, and confidence. "
        "Old, rarely-used memories are moved to a cold-storage tier and excluded by default — pass "
        "include_archived=true if the user is explicitly asking about something from long ago."
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "What to look for in memory."},
            "include_archived": {
                "type": "boolean",
                "description": "Also search old, rarely-used memories that have been archived. Default false.",
            },
        },
        "required": ["query"],
    },
    handler=_search_memory,
))

register(Tool(
    name="update_memory",
    aliases={'content': 'new_content', 'text': 'new_content', 'id': 'memory_id'},
    description=(
        "Correct or update an existing memory in place (e.g. the user says 'actually it's X now'). "
        "Find the memory's #id with search_memory first. Re-embeds the new content so retrieval stays "
        "accurate."
    ),
    parameters={
        "type": "object",
        "properties": {
            "memory_id": {"type": "integer", "description": "The #id of the memory to update (from search_memory)."},
            "new_content": {"type": "string", "description": "The corrected fact, as a standalone sentence."},
        },
        "required": ["memory_id", "new_content"],
    },
    handler=_update_memory,
    # Not concurrency-safe: read-modify-write on shared memory (reads current
    # memories, then writes) — parallel calls would defeat dedup/supersession.
    parallel_safe=False,
))

register(Tool(
    name="forget",
    description=(
        "Permanently delete a memory by its #id, when the user asks you to forget something or a fact "
        "is no longer true and shouldn't be kept at all. Find the id with search_memory first. (For a "
        "fact that merely CHANGED, prefer update_memory so the connection is kept.)"
    ),
    parameters={
        "type": "object",
        "properties": {"memory_id": {"type": "integer", "description": "The #id of the memory to delete (from search_memory)."}},
        "required": ["memory_id"],
    },
    handler=_forget,
    # Not concurrency-safe: read-modify-write on shared memory (reads current
    # memories, then writes) — parallel calls would defeat dedup/supersession.
    parallel_safe=False,
))
