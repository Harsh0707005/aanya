"""Who may fetch an uploaded or outbound file.

Both stores name files `<uuid4 hex>_<name>` under one shared directory and the
download route resolved them by id alone, so the id was the only secret. An id
can leak (a shared screenshot, a log line, a proxy), and on a shared server the
next thing a leaked id must NOT do is hand one user another's file.

Each saved file therefore records its OWNER in a tiny marker under
`~/.aanya/file_owners/<id>` (a separate directory, so it can never be matched by
the stores' `<id>_*` globs). Reading checks the marker against the caller:

  * production only — dev (one user) is unchanged;
  * the marker names the owner: only that user may fetch it;
  * no marker (a file saved before this existed, or by the owner's own CLI):
    only the server OWNER may fetch it — fail closed for everyone else.
"""

from __future__ import annotations

import re
from pathlib import Path

from . import deployment, user_scope

_ROOT = Path.home() / ".aanya" / "file_owners"
_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _marker(file_id: str) -> Path:
    return _ROOT / file_id


def file_id_of(path_or_name: str | Path) -> str | None:
    """The 32-hex id a stored file name starts with, or None."""
    name = Path(str(path_or_name)).name
    head = name.split("_", 1)[0]
    return head if _ID_RE.match(head) else None


def record_owner(file_id: str) -> None:
    """Remember who saved `file_id` (the effective user). Best-effort and a
    no-op outside production."""
    if not deployment.is_production() or not _ID_RE.match(file_id or ""):
        return
    try:
        _ROOT.mkdir(parents=True, exist_ok=True)
        _marker(file_id).write_text(str(user_scope.effective_user_id()), encoding="utf-8")
    except OSError:
        pass


def may_access(file_id: str | None) -> bool:
    """True when the current caller may read this file."""
    if not deployment.is_production():
        return True
    if not file_id or not _ID_RE.match(file_id):
        return False
    caller = user_scope.effective_user_id()
    try:
        owner = _marker(file_id).read_text(encoding="utf-8").strip()
    except OSError:
        return user_scope.is_owner(caller)  # unmarked: the server owner's legacy file
    if owner == str(caller):
        return True
    # The owner signs in under more than one identity (the master token, and
    # an account listed in AANYA_OWNER_EMAILS): a file one of them saved is
    # the owner's, so any owner identity may read it. Never a non-owner's file.
    if user_scope.is_owner(caller):
        try:
            return user_scope.is_owner(user_scope._as_uuid(owner))
        except (ValueError, TypeError):
            return False
    return False
