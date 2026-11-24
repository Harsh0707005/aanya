"""Public routes a machine uses to install aanya's agent and join.

  GET  /device/agent.py             the agent program (orchestrator/agent/aanya_agent.py)
  GET  /device/aanya-win-helper.ps1 the Windows desktop helper it uses
  GET  /device/install.sh           installer for Linux / macOS
  GET  /device/install.ps1          installer for Windows
  POST /device/enroll {code, name, platform, host_id} -> {token, device_id, name}

None of these need a signed-in caller: a fresh server has no account. What
protects them is the join code: one use, one hour, minted by aanya for one
person (device_enroll.py). Enrolling is rate limited per address. The files
served are the same for everyone and contain no secrets.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from . import device_enroll, machines

router = APIRouter()

_AGENT_DIR = Path(__file__).resolve().parent / "agent"
_WIN_HELPER = Path(__file__).resolve().parent.parent / "desktop" / "lib" / "win" / "aanya-win-helper.ps1"

_ENROLL_LIMIT = 20  # attempts per address per hour
_attempts: dict[str, list[float]] = {}
_attempts_lock = threading.Lock()


def public_base(request: Request | None = None) -> str:
    env = (os.environ.get("AANYA_PUBLIC_URL") or "").strip().rstrip("/")
    if env:
        return env
    if request is None:
        return ""
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}"


def _ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "?"


def _limited(ip: str) -> bool:
    now = time.monotonic()
    with _attempts_lock:
        recent = [t for t in _attempts.get(ip, []) if now - t < 3600]
        recent.append(now)
        _attempts[ip] = recent
        if len(_attempts) > 5000:
            for k in [k for k, v in _attempts.items() if not v or now - v[-1] > 3600]:
                _attempts.pop(k, None)
        return len(recent) > _ENROLL_LIMIT


def _serve(path: Path, request: Request, media: str = "text/plain") -> PlainTextResponse:
    try:
        text = path.read_text()
    except OSError:
        raise HTTPException(status_code=404, detail="not available on this server") from None
    return PlainTextResponse(text.replace("__SERVER__", public_base(request)), media_type=media)


@router.get("/device/agent.py")
def agent_file(request: Request) -> PlainTextResponse:
    return _serve(_AGENT_DIR / "aanya_agent.py", request, "text/x-python")


@router.get("/device/aanya-win-helper.ps1")
def win_helper(request: Request) -> PlainTextResponse:
    return _serve(_WIN_HELPER, request)


@router.get("/device/install.sh")
def install_sh(request: Request) -> PlainTextResponse:
    return _serve(_AGENT_DIR / "install.sh", request, "text/x-shellscript")


@router.get("/device/install.ps1")
def install_ps1(request: Request) -> PlainTextResponse:
    return _serve(_AGENT_DIR / "install.ps1", request)


class EnrollRequest(BaseModel):
    code: str
    name: str | None = None
    platform: str | None = None
    host_id: str | None = None


@router.post("/device/enroll")
def enroll(payload: EnrollRequest, request: Request) -> dict:
    if _limited(_ip(request)):
        raise HTTPException(status_code=429, detail="too many attempts; try again later")
    got = device_enroll.redeem(payload.code, platform=payload.platform or "", host_id=payload.host_id or "")
    if got is None:
        raise HTTPException(status_code=403, detail="this join code is not valid (unknown, already used, or expired)")
    # The machine now exists for its owner: an agent-kind row under the name
    # the code was minted for.
    try:
        machines.save(got["name"], kind="agent", user_id=got["owner"], device_id=got["device_id"],
                      os={"win32": "windows", "darwin": "macos"}.get(payload.platform or "", payload.platform or None))
    except Exception:
        pass
    return {"token": got["token"], "device_id": got["device_id"], "name": got["name"]}
