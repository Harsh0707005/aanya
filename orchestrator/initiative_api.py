"""What the app shows and changes about aanya's own initiative
(orchestrator/initiative.py). Mounted behind the same sign-in as the chat API;
every call acts on the caller's own rows.

GET    /initiative                    interests, recent self-started work, on/off
PATCH  /initiative {enabled}          switch it on or off for this person
POST   /initiative/interests          {topic, detail?, kind?} add one by hand
DELETE /initiative/interests/{id}     stop looking into one
POST   /initiative/think              run a thinking pass now (returns what happened)
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from . import initiative

router = APIRouter()


class _Switch(BaseModel):
    enabled: bool


class _NewInterest(BaseModel):
    topic: str
    detail: str = ""
    kind: str = "want"


@router.get("/initiative")
def get_overview() -> dict:
    return initiative.overview()


@router.patch("/initiative")
def switch(body: _Switch) -> dict:
    initiative.set_enabled(body.enabled)
    return initiative.overview()


@router.post("/initiative/interests")
def add_interest(body: _NewInterest) -> dict:
    if not body.topic.strip():
        raise HTTPException(status_code=400, detail="Say what to keep an eye out for.")
    new_id = initiative.save_interest(body.topic, body.detail, body.kind, strength=0.8)
    if new_id is None:
        raise HTTPException(status_code=503, detail="Could not save that right now.")
    return initiative.overview()


@router.delete("/initiative/interests/{interest_id}")
def drop_interest(interest_id: int) -> dict:
    if not initiative.close_interest(interest_id, "dropped"):
        raise HTTPException(status_code=404, detail="That is not on the list.")
    return initiative.overview()


@router.post("/initiative/think")
def think_now() -> dict:
    """Blocks while she thinks (and works, if she decides to): up to several minutes."""
    return initiative.think(force=True)
