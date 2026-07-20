import os

from openai import OpenAI

_MODEL = "text-embedding-3-small"
_client: OpenAI | None = None


def _get_client() -> OpenAI | None:
    global _client
    if _client is not None:
        return _client
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        return None
    _client = OpenAI(api_key=api_key)
    return _client


def embed(text: str) -> list[float] | None:
    """Embedding for `text`, or None if unavailable (no OPENAI_API_KEY, or
    the API call failed). Anthropic has no embeddings endpoint of its own,
    so this always goes through OpenAI regardless of MODEL_PROVIDER — every
    caller must treat None as "skip this gracefully", never as an error,
    since users on Claude-only setups may not have this key at all."""
    client = _get_client()
    if client is None:
        return None
    try:
        result = client.embeddings.create(model=_MODEL, input=text)
        return result.data[0].embedding
    except Exception:
        return None
