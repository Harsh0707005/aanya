import os
import threading
from collections import OrderedDict

from openai import OpenAI

_MODEL = "text-embedding-3-small"
_client: OpenAI | None = None

# The same request text is embedded by more than one pre-flight lookup (the
# user's memories, the shared global memory). Remember recent successes so
# that is one API call, not several. Failures are never cached.
_CACHE_MAX = 128
_cache: "OrderedDict[str, list[float]]" = OrderedDict()
_cache_lock = threading.Lock()


def _get_client() -> OpenAI | None:
    global _client
    if _client is not None:
        return _client
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        return None
    _client = OpenAI(api_key=api_key)
    return _client


_in_flight: dict = {}


def embed(text: str) -> list[float] | None:
    """Embedding for `text`, or None if unavailable (no OPENAI_API_KEY, or
    the API call failed). Anthropic has no embeddings endpoint of its own,
    so this always goes through OpenAI regardless of MODEL_PROVIDER — every
    caller must treat None as "skip this gracefully", never as an error,
    since users on Claude-only setups may not have this key at all."""
    with _cache_lock:
        hit = _cache.get(text)
        if hit is not None:
            _cache.move_to_end(text)
            return hit
    client = _get_client()
    if client is None:
        return None
    # Several lookups embed the same message at the same moment (memories,
    # shared know-how, saved routines, documents). The first one asks; the
    # others wait for its answer instead of each making the same request.
    with _cache_lock:
        waiting = _in_flight.get(text)
        mine = waiting is None
        if mine:
            waiting = _in_flight[text] = threading.Event()
    if not mine:
        waiting.wait(20)
        with _cache_lock:
            return _cache.get(text)
    try:
        try:
            result = client.embeddings.create(model=_MODEL, input=text)
            _meter(result)
            vec = result.data[0].embedding
        except Exception:
            return None
        with _cache_lock:
            _cache[text] = vec
            while len(_cache) > _CACHE_MAX:
                _cache.popitem(last=False)
        return vec
    finally:
        with _cache_lock:
            _in_flight.pop(text, None)
        waiting.set()


def _meter(result) -> None:
    try:
        from .. import metering

        metering.record_tokens("embeddings", _MODEL, int(getattr(result.usage, "total_tokens", 0) or 0), what="embeddings")
    except Exception:
        pass


def embed_many(texts: list[str]) -> list[list[float]] | None:
    """Embeddings for several texts in one request (same order), or None."""
    if not texts:
        return []
    client = _get_client()
    if client is None:
        return None
    try:
        result = client.embeddings.create(model=_MODEL, input=list(texts))
        _meter(result)
        return [d.embedding for d in sorted(result.data, key=lambda d: d.index)]
    except Exception:
        return None
