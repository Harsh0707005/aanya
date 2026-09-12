"""image_harvest — HTTP-first image discovery, content-addressed storage, text metadata.

Phase 1 of the aanya image_harvester tool. Bytes live in S3 (or a local
filesystem backend for offline use); rich textual metadata lives in the
dedicated Postgres schema ``image_harvest``. No vision model ever sees
pixels here — the optional LLM pass compresses TEXT signals only.
"""

__all__ = ["__version__"]
__version__ = "0.1.0"
