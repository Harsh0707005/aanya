"""Usage visibility: ``GET /usage`` (the caller's own quota and running work)
and ``GET /admin/usage`` (every user, admin only).

Same auth pattern as admin.py: the routes carry no blanket dependency and
resolve the caller through server.py lazily, so a missing/bad token is a 401
and an authenticated non-admin is a 403 on the admin route.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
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
        "default_limit_units": quota.default_limit(),
        "scheduler": stats,
        "rate_limiter": limits.limiter().stats(),
        "overall": overall,
        "users": users,
    }


@router.get("/admin/usage/{user_id}")
def one_users_usage(user_id: str, days: int = 30, _admin=Depends(require_admin)) -> dict:
    """One person's day-by-day usage for the window (newest first), their
    limit, and what is running for them right now."""
    days = max(1, min(int(days), 365))
    limit = quota.limit_for(user_id)
    stats = task_runner.scheduler_stats()
    return {
        "user_id": str(user_id),
        "window_days": days,
        "limit_units": limit,
        "unlimited": limit <= 0,
        "today": quota.today(user_id),
        "history": quota.history(user_id, days),
        "tasks": _task_counts(str(user_id)),
        "worker_slots": {"running": stats["running"].get(str(user_id), 0), "queued": stats["queued"].get(str(user_id), 0)},
    }
