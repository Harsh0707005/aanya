import numpy as np

from . import store
from .embeddings import embed

_TOP_K = 5
_MIN_SIMILARITY = 0.3


def relevant_memories(query: str) -> str:
    """Formatted block of the most relevant stored memories for `query`, or
    an empty string if there are none yet / embeddings are unavailable —
    always safe to append to a prompt with no special-casing by the caller."""
    memories = store.all_memories()
    if not memories:
        return ""

    query_embedding = embed(query)
    if query_embedding is None:
        return ""

    q = np.array(query_embedding, dtype=np.float32)
    q_norm = np.linalg.norm(q)
    if q_norm == 0:
        return ""

    scored = []
    for mem in memories:
        v = np.array(mem["embedding"], dtype=np.float32)
        v_norm = np.linalg.norm(v)
        if v_norm == 0:
            continue
        similarity = float(np.dot(q, v) / (q_norm * v_norm))
        if similarity >= _MIN_SIMILARITY:
            scored.append((similarity, mem))

    if not scored:
        return ""

    scored.sort(key=lambda pair: pair[0], reverse=True)
    lines = [f"- ({mem['type']}) {mem['content']}" for _sim, mem in scored[:_TOP_K]]
    return "\n".join(lines)
