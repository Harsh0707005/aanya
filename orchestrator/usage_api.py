"""Usage visibility: ``GET /usage`` (the caller's own quota and running work)
and ``GET /admin/usage`` (every user, admin only).

Same auth pattern as admin.py: the routes carry no blanket dependency and
resolve the caller through server.py lazily, so a missing/bad token is a 401
and an authenticated non-admin is a 403 on the admin route.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from . import limits, quota, user_scope
from .admin import require_admin
from .tasks import runner as task_runner

router = APIRouter()
_bearer = HTTPBearer(auto_error=False)


def _caller(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(_bearer)):
    from . import server as srv

    return srv._resolved_user(request, credentials)


def _task_counts(user_id: str | None = None) -> dict:
    running = queued = 0
    for t in task_runner.registry().active():
        owner = str(getattr(t, "user_id", None) or user_scope.OWNER_USER_ID)
        if user_id is not None and owner != user_id:
            continue
        if getattr(t.status, "value", t.status) == "queued":
            queued += 1
        else:
            running += 1
    return {"running": running, "queued": queued}


@router.get("/usage")
def my_usage(resolved=Depends(_caller)) -> dict:
    with user_scope.acting_as(resolved.user_id):
        out = quota.summary(resolved.user_id)
    out["tasks"] = _task_counts(str(resolved.user_id))
    stats = task_runner.scheduler_stats()
    out["worker_slots"] = {
        "per_user_cap": stats["per_user_cap"],
        "mine_running": stats["running"].get(str(resolved.user_id), 0),
        "mine_queued": stats["queued"].get(str(resolved.user_id), 0),
    }
    return out


@router.get("/admin/usage")
def all_usage(days: int = 7, _admin=Depends(require_admin)) -> dict:
    """Every user's usage plus the overall picture: totals for today and the
    trailing window, how many people were active, and a per-day series."""
    days = max(1, min(int(days), 90))
    stats = task_runner.scheduler_stats()
    users = quota.all_users_usage(days)
    for u in users:
        uid = u["user_id"]
        u["tasks"] = _task_counts(uid)
        u["worker_slots"] = {"running": stats["running"].get(uid, 0), "queued": stats["queued"].get(uid, 0)}
    overall = quota.overall_usage(days)
    overall["tasks"] = _task_counts()
    return {
        "enforced": quota.enabled(),
        "day": quota._utc_today().isoformat(),
        "window_days": days,
        "default_limit_units": quota.default_settings()["monthly_units"] if quota.default_settings()["enabled"] else 0,
        "default_limits": quota.default_settings(),
        "suggested_limits": dict(quota.SUGGESTED),
        "scheduler": stats,
        "rate_limiter": limits.limiter().stats(),
        "overall": overall,
        "month": quota.month_breakdown(),
        "spend": _spend(users),
        "users": users,
    }


def _spend(users: list[dict]) -> dict:
    """This month's real spend by provider and by person (see metering.py),
    with names filled in from the usage rows."""
    from . import metering

    report = metering.month_report()
    names = {str(u.get("user_id")): (u.get("display_name") or u.get("email") or "") for u in users}
    emails = {str(u.get("user_id")): (u.get("email") or "") for u in users}
    for row in report["users"]:
        row["name"] = names.get(row["user_id"], "")
        row["email"] = emails.get(row["user_id"], "")
    report["metering_on"] = metering.enabled()
    return report


@router.get("/admin/usage/{user_id}")
def one_users_usage(user_id: str, days: int = 30, _admin=Depends(require_admin)) -> dict:
    """One person's day-by-day usage for the window (newest first), their
    limit, and what is running for them right now."""
    days = max(1, min(int(days), 365))
    limit = quota.limit_for(user_id)
    stats = task_runner.scheduler_stats()
    return {
        "limits": quota.effective(user_id),
        "own_setting": quota.user_setting(user_id),
        "month": quota.this_month(user_id),
        "user_id": str(user_id),
        "window_days": days,
        "limit_units": limit,
        "unlimited": limit <= 0,
        "today": quota.today(user_id),
        "history": quota.history(user_id, days),
        "tasks": _task_counts(str(user_id)),
        "worker_slots": {"running": stats["running"].get(str(user_id), 0), "queued": stats["queued"].get(str(user_id), 0)},
    }


# ------------------------------------------------------------ limit settings
class LimitSetting(BaseModel):
    """What the admin page saves. ``enabled=false`` means no limits. A number
    left out (or null) means: for the default, no limit of that kind; for one
    person, the same as the default."""

    enabled: bool
    monthly_units: int | None = None


_MAX = {"monthly_units": 10**13}


def _values(body: LimitSetting) -> dict:
    out = {}
    for f in quota.LIMIT_FIELDS:
        v = getattr(body, f)
        if v is None:
            out[f] = None
            continue
        if v < 0 or v > _MAX[f]:
            raise HTTPException(status_code=400, detail=f"{f} is out of range")
        out[f] = int(v)
    return out


def _save(scope: str, body: LimitSetting) -> None:
    try:
        quota.save_setting(scope, body.enabled, _values(body))
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="Couldn't save the limits right now. Try again in a moment.")


def _user_scope_id(user_id: str) -> str:
    try:
        return str(uuid.UUID(str(user_id)))
    except ValueError:
        raise HTTPException(status_code=404, detail="No such user")


@router.get("/admin/limits")
def get_limits(_admin=Depends(require_admin)) -> dict:
    return {"enforced": quota.enabled(), "default": quota.default_settings(), "suggested": dict(quota.SUGGESTED)}


@router.put("/admin/limits/default")
def put_default_limits(body: LimitSetting, _admin=Depends(require_admin)) -> dict:
    _save("default", body)
    return {"default": quota.default_settings()}


@router.delete("/admin/limits/default")
def reset_default_limits(_admin=Depends(require_admin)) -> dict:
    try:
        quota.clear_setting("default")
    except Exception:
        raise HTTPException(status_code=503, detail="Couldn't reset the limits right now. Try again in a moment.")
    return {"default": quota.default_settings()}


@router.put("/admin/limits/users/{user_id}")
def put_user_limits(user_id: str, body: LimitSetting, _admin=Depends(require_admin)) -> dict:
    uid = _user_scope_id(user_id)
    _save(uid, body)
    return {"user_id": uid, "limits": quota.effective(uid), "own_setting": quota.user_setting(uid)}


@router.delete("/admin/limits/users/{user_id}")
def reset_user_limits(user_id: str, _admin=Depends(require_admin)) -> dict:
    uid = _user_scope_id(user_id)
    try:
        quota.clear_setting(uid)
    except Exception:
        raise HTTPException(status_code=503, detail="Couldn't reset the limits right now. Try again in a moment.")
    return {"user_id": uid, "limits": quota.effective(uid), "own_setting": None}
