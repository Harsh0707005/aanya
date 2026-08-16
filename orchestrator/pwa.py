"""API surface used only by the PWA client (``client/app.js``).

Deliberately separate from server.py's core ``/ask`` / ``/ask/stream`` /
``/tasks`` endpoints — this module only adds what the browser client
specifically needs: browsing durable conversation history (reusing
``conversations.py``, the same store the TUI already reads/writes) and
push-to-talk transcription. Auth is applied once, centrally, by ``server.py``
via ``app.include_router(router, dependencies=[Depends(_require_auth)])`` —
this module never has to know how auth works, only that every route on it
already requires it.

Static asset serving (the PWA shell itself — index.html/manifest/sw.js/icons)
is mounted directly in server.py via ``StaticFiles``; nothing here serves
files.
"""

from __future__ import annotations

import os

from fastapi import APIRouter, File, HTTPException, UploadFile, status
from pydantic import BaseModel

from . import conversations

router = APIRouter()

# A push-to-talk clip is a few seconds to ~a minute of compressed opus/aac —
# comfortably under a megabyte in practice. This is a generous ceiling against
# a runaway client, not a tuned expectation.
_MAX_AUDIO_BYTES = 20 * 1024 * 1024

# Mirrors voice/stt.py's own calibration (see its module docstring for the
# measured separation): real speech scores 0.001-0.014, non-speech/silence
# scores 0.92+. Duplicated rather than imported — this endpoint deliberately
# does not touch the voice/ package (the always-listening HUD pipeline);
# it only shares the *idea*, via OpenAI's own per-segment signal.
_NO_SPEECH_THRESHOLD = 0.6


class CreateConversationRequest(BaseModel):
    title: str | None = None


@router.get("/conversations")
def list_conversations() -> dict:
    """Real conversation threads only (not the voice 'day' groups — those
    are unscoped voice history the PWA doesn't create or need to browse)."""
    rows = conversations.list_conversations()
    real = [r for r in rows if r.get("kind") == "conversation"]
    return {"conversations": real}


@router.post("/conversations")
def create_conversation(payload: CreateConversationRequest) -> dict:
    title = (payload.title or "").strip() or conversations._PLACEHOLDER_TITLE
    cid = conversations.create_conversation(title, source="pwa")
    if cid is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="conversation store unavailable (is DATABASE_URL reachable?)",
        )
    return {"id": cid, "title": title}


@router.get("/conversations/{conversation_id}/messages")
def get_conversation_messages(conversation_id: str) -> dict:
    exchanges = conversations.conversation_exchanges(conversation_id)
    return {"messages": exchanges}


def _is_non_speech(result) -> bool:
    segments = getattr(result, "segments", None) or []
    probs = []
    for seg in segments:
        data = seg if isinstance(seg, dict) else getattr(seg, "__dict__", {})
        prob = data.get("no_speech_prob")
        if isinstance(prob, (int, float)):
            probs.append(float(prob))
    if not probs:
        return False
    return min(probs) > _NO_SPEECH_THRESHOLD


def _transcribe_bytes(data: bytes, filename: str, content_type: str) -> str:
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="transcription unavailable: OPENAI_API_KEY is not set",
        )
    from openai import OpenAI

    from .voice import vocabulary

    options: dict = {}
    prompt = vocabulary.hint()
    if prompt:
        options["prompt"] = prompt
    language = os.environ.get("VOICE_STT_LANGUAGE", "en").strip()
    if language:
        options["language"] = language

    try:
        client = OpenAI(api_key=api_key)
        result = client.audio.transcriptions.create(
            model="whisper-1",
            file=(filename, data, content_type or "application/octet-stream"),
            response_format="verbose_json",
            **options,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"transcription failed: {exc}",
        ) from exc

    text = (result.text or "").strip()
    if text and _is_non_speech(result):
        return ""
    return text


@router.post("/transcribe")
async def transcribe(file: UploadFile = File(...)) -> dict:
    """Push-to-talk: one recorded clip in, transcribed text out.

    Deliberately does not also run the agent — the client sends the returned
    text through the normal ``/ask/stream`` flow, so voice and typed input
    share one code path and one conversation history from here on.
    """
    data = await file.read()
    if not data:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="empty audio upload")
    if len(data) > _MAX_AUDIO_BYTES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="audio clip too large")
    text = _transcribe_bytes(data, file.filename or "utterance.webm", file.content_type or "")
    return {"text": text}
