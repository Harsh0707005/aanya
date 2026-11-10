"""git_repo: work on a person's GitHub repositories from the server, the way
hosted coding agents do — clone into their workspace, branch, commit, push,
open a pull request — plus the consent step that makes it possible.

Why this exists (see github_link.py for the longer story): the coding agents
run on the shared server in each person's sandboxed workspace, and a person's
code lives on GitHub. Nothing is ever copied back and forth as files: the
repo is cloned once (blobless, so even a large repository arrives fast),
re-used with a fetch on later tasks, and git carries the result back.

Two halves in one tool so the model has one thing to reach for:

  access      status | connect | disconnect — whether aanya's server may act
              on the person's GitHub. `connect` returns the authorization
              link; the prompt tells the model to ASK the person first, in
              one sentence, and give the link only when they agree.
  repository  list_repos | clone | sync | status | branch | commit | push |
              pull_request | create_repo — ordinary git, run OUTSIDE the
              agent sandbox with the person's token, so the token is spent on
              their behalf but never visible to what runs for them (the agent
              commits locally inside the sandbox; identity is set per repo at
              clone time so those commits carry the person's name).

Paths are confined to the caller's workspace (user_workspace.confine); the
default location for a clone is ``<workspace>/projects/<repo name>``. For the
owner in dev nothing is confined and git runs with the machine's own
credentials when no token is stored.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from .. import github_link, user_workspace
from .base import Tool
from .registry import register

_ACCESS_ACTIONS = ("status", "connect", "disconnect")
_REPO_ACTIONS = ("list_repos", "clone", "sync", "repo_status", "branch", "commit", "push", "pull_request", "create_repo")
_ACTIONS = _ACCESS_ACTIONS + _REPO_ACTIONS

_CLONE_TIMEOUT = 900
_PUSH_TIMEOUT = 600
_GIT_TIMEOUT = 120
_MAX_OUT = 6000

def _in_background() -> bool:
    """True inside a background worker (a dispatched task), which has nobody to
    ask: `ask_user` is a manager-only tool. Read from the run's status label,
    the same per-thread marker the terminal output groups by."""
    try:
        from .. import ui

        return ui.current_label() is not None
    except Exception:  # noqa: BLE001
        return False


def _not_connected() -> str:
    """The result for an action that needs the person's GitHub when aanya does
    not have it. A `hold:` (the registry's own convention for "needs the
    person's go-ahead", never an error and never a tool lesson), worded for
    who is reading it.

    A background worker cannot ask the person — only the manager can — so for
    a worker the only correct move is to stop the step and report the blocker.
    This is exactly the case where a worker, told "ask them" with no way to,
    went around it: tarred the repository on the person's computer, fetched
    it, and shipped files back by hand."""
    if _in_background():
        return (
            "hold: this needs the person's GitHub, and aanya's server is not connected to it yet. Only they "
            "can grant that, and you are a background worker who cannot ask them. Stop this step: do not "
            "fetch, copy or ship repository files another way, do not push from their computer, and do not "
            "look for a token anywhere. End your run reporting exactly this: the work needs aanya connected "
            "to their GitHub (read and push to their repositories); the manager will ask them and re-dispatch."
        )
    return (
        "hold: aanya's server does not have access to this person's GitHub yet, and that needs their "
        "go-ahead. Ask them, in one plain sentence, whether aanya may connect to their GitHub to read and push "
        "to their repositories. If they agree, call git_repo(action='connect') and give them the link it "
        "returns; once they say they have approved it, check git_repo(action='status') and carry on. Do not "
        "ask them to upload or send the repository, and do not move repository files another way."
    )

_askpass_path: str | None = None
_askpass_lock = threading.Lock()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _askpass() -> str:
    """A tiny GIT_ASKPASS script that answers git's credential prompt from the
    AANYA_GIT_TOKEN environment variable (never from argv or a URL, so the
    token shows up in neither `ps` nor the remote URL stored in .git/config)."""
    global _askpass_path
    with _askpass_lock:
        if _askpass_path and os.path.exists(_askpass_path):
            return _askpass_path
        fd, path = tempfile.mkstemp(prefix="aanya-askpass-", suffix=".sh")
        with os.fdopen(fd, "w") as fh:
            fh.write('#!/bin/sh\ncase "$1" in\n  *sername*) echo x-access-token ;;\n  *) printf "%s\\n" "$AANYA_GIT_TOKEN" ;;\nesac\n')
        os.chmod(path, stat.S_IRWXU)
        _askpass_path = path
        return path


def _git_env(tok: str | None) -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GIT_PAGER", "cat")
    env.pop("GIT_DIR", None)
    env.pop("GIT_WORK_TREE", None)
    if tok:
        env["GIT_ASKPASS"] = _askpass()
        env["AANYA_GIT_TOKEN"] = tok
    return env


def _run(args: list[str], cwd: str | None, tok: str | None, timeout: int, cancel_event=None) -> tuple[int, str]:
    proc = subprocess.Popen(args, cwd=cwd, env=_git_env(tok), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace", stdin=subprocess.DEVNULL)
    deadline = time.monotonic() + timeout
    out_parts: list[str] = []

    def _drain():
        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                out_parts.append(line)
        except Exception:  # noqa: BLE001
            pass

    t = threading.Thread(target=_drain, daemon=True)
    t.start()
    while proc.poll() is None:
        if cancel_event is not None and cancel_event.is_set():
            proc.kill()
            proc.wait()
            return 130, "cancelled"
        if time.monotonic() > deadline:
            proc.kill()
            proc.wait()
            return 124, f"timed out after {timeout}s\n" + "".join(out_parts)
        time.sleep(0.1)
    t.join(timeout=5)
    out = "".join(out_parts)
    if tok:
        out = out.replace(tok, "<token>")
    if len(out) > _MAX_OUT:
        out = out[:_MAX_OUT] + "\n... [truncated]"
    return proc.returncode, out


_FULL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _full_name(spec: str, tok: str | None) -> str:
    """owner/name from 'owner/name', an https or ssh GitHub URL, or (with a
    token) a bare repository name the person's account has exactly one of."""
    s = (spec or "").strip()
    s = re.sub(r"\.git$", "", s)
    m = re.match(r"^(?:https?://|git@)?(?:www\.)?github\.com[:/]+([^/]+/[^/\s]+)/?$", s)
    if m:
        return re.sub(r"\.git$", "", m.group(1))
    if _FULL_NAME_RE.match(s):
        return s
    if "/" not in s and s and tok:
        matches = [r["repo"] for r in github_link.list_repos(tok, s, limit=50) if r["repo"].split("/")[1].lower() == s.lower()]
        if len(matches) == 1:
            return matches[0]
        if matches:
            raise ValueError(f"'{s}' matches several repositories: {', '.join(matches)} — say which one")
        raise ValueError(f"no repository called '{s}' is visible to the connected GitHub account (try action='list_repos')")
    raise ValueError(f"could not read a GitHub repository from {spec!r}; give owner/name or the GitHub URL")


def _clone_url(full_name: str) -> str:
    return f"https://github.com/{full_name}.git"


def _repo_path(path: str | None, default: Path | None = None) -> tuple[Path | None, str | None]:
    p, err = user_workspace.confine(path, default=default or user_workspace.subdir("projects"))
    if err:
        return None, err
    if p is None or not (p / ".git").exists():
        return None, f"error: {path or p} is not a git repository (clone it first with action='clone')"
    return p, None


def _identity_args(repo: Path, tok: str | None) -> list[str]:
    """-c user.name/-c user.email when the repo has none configured, taken from
    the connected GitHub account so commits carry the person's identity."""
    code, out = _run(["git", "config", "user.email"], str(repo), None, _GIT_TIMEOUT)
    if code == 0 and out.strip():
        return []
    name = github_link.login() or "aanya"
    mail = github_link.email() or "aanya@users.noreply.github.com"
    return ["-c", f"user.name={name}", "-c", f"user.email={mail}"]


def _set_identity(repo: Path) -> None:
    name, mail = github_link.login(), github_link.email()
    if name and mail:
        _run(["git", "config", "user.name", name], str(repo), None, _GIT_TIMEOUT)
        _run(["git", "config", "user.email", mail], str(repo), None, _GIT_TIMEOUT)


def _current_branch(repo: Path, tok: str | None) -> str:
    code, out = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], str(repo), tok, _GIT_TIMEOUT)
    return out.strip() if code == 0 else ""


def _default_branch(repo: Path, tok: str | None, full_name: str | None) -> str:
    code, out = _run(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], str(repo), tok, _GIT_TIMEOUT)
    if code == 0 and out.strip().startswith("origin/"):
        return out.strip()[len("origin/"):]
    if tok and full_name:
        try:
            return github_link.repo_info(tok, full_name).get("default_branch") or "main"
        except Exception:  # noqa: BLE001
            pass
    return "main"


def _origin_full_name(repo: Path, tok: str | None) -> str | None:
    code, out = _run(["git", "remote", "get-url", "origin"], str(repo), tok, _GIT_TIMEOUT)
    if code != 0:
        return None
    try:
        return _full_name(out.strip(), None)
    except ValueError:
        return None


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:40] or "work"


# ---------------------------------------------------------------------------
# the tool
# ---------------------------------------------------------------------------


def _git_repo(action: str, repo: str | None = None, path: str | None = None, branch: str | None = None,
              message: str | None = None, title: str | None = None, body: str | None = None, base: str | None = None,
              query: str | None = None, private: bool = True, cancel_event=None) -> str:
    action = (action or "").strip().lower()
    if action == "git_status":
        action = "repo_status"
    if action not in _ACTIONS:
        return f"error: action must be one of {', '.join(_ACTIONS)}."

    tok = github_link.token()
    confined = user_workspace.confined()

    # ---- access -----------------------------------------------------------
    if action == "status":
        st = github_link.status()
        if not st["configured"]:
            st["note"] = ("GitHub access is not configured on this aanya; for the owner, git uses this machine's "
                          "own credentials.")
        elif not st["connected"]:
            st["note"] = _not_connected()
        return json.dumps(st)
    if action == "connect":
        if not github_link.configured():
            return "error: GitHub access is not configured on this aanya (AANYA_GITHUB_CLIENT_ID/SECRET are unset)."
        if tok:
            return json.dumps({"connected": True, "login": github_link.login(), "note": "Already connected."})
        from .. import user_scope

        url = github_link.authorize_url(user_scope.effective_user_id())
        return json.dumps({"url": url, "scopes": github_link.SCOPES,
                           "next": "Give the person this link only after they agreed; it opens GitHub's own "
                                   "authorization page (read and push to their repositories). When they say they "
                                   "have approved it, call git_repo(action='status')."})
    if action == "disconnect":
        return json.dumps({"disconnected": github_link.forget()})

    # ---- repositories -------------------------------------------------------
    if action == "list_repos":
        if not tok:
            return _not_connected() if github_link.configured() else "error: no GitHub connection to list repositories from."
        try:
            return json.dumps({"repos": github_link.list_repos(tok, query)})
        except Exception as exc:  # noqa: BLE001
            return f"error: could not list repositories: {exc}"

    if confined and not tok and action in ("clone", "push", "pull_request", "create_repo"):
        return _not_connected() if github_link.configured() else (
            "error: GitHub access is not configured on this aanya, so repositories cannot be fetched or pushed."
        )

    try:
        if action == "clone":
            full = _full_name(repo or "", tok)
            name = full.split("/")[1]
            dest, err = user_workspace.confine(path, default=user_workspace.subdir("projects") / name)
            if err:
                return err
            if dest is not None and (dest / ".git").exists():
                existing = _origin_full_name(dest, tok)
                if existing and existing.lower() == full.lower():
                    code, out = _run(["git", "fetch", "--prune", "origin"], str(dest), tok, _PUSH_TIMEOUT, cancel_event)
                    return json.dumps({"path": str(dest), "repo": full, "already_cloned": True,
                                       "fetched": code == 0, "branch": _current_branch(dest, tok),
                                       "note": "Already here; fetched the latest from origin. Work in this folder."})
                return f"error: {dest} already holds a different repository ({existing}); give another path."
            if dest is not None and dest.exists() and any(dest.iterdir()):
                return f"error: {dest} exists and is not empty; give another path."
            dest.parent.mkdir(parents=True, exist_ok=True)
            code, out = _run(["git", "clone", "--filter=blob:none", _clone_url(full), str(dest)], None, tok,
                             _CLONE_TIMEOUT, cancel_event)
            if code != 0:
                hint = (" The connected GitHub account may not have access to it, or the token was revoked; "
                        "check with action='status'." if tok else " Connect GitHub (action='connect') for a private repository.")
                return f"error: clone failed ({code}): {out.strip()[-800:]}{hint}"
            _set_identity(dest)
            return json.dumps({"path": str(dest), "repo": full, "branch": _current_branch(dest, tok),
                               "note": ("Cloned (blobless: file contents are fetched on demand). Point the coding "
                                        "agent's workspace at this path; commit there, then action='push' and "
                                        "action='pull_request' from here.")})

        if action == "create_repo":
            if not tok:   # an API action: the machine's own git credentials cannot do this, even for the owner
                return _not_connected() if github_link.configured() else (
                    "error: creating a GitHub repository needs a connected GitHub account, and GitHub access is not "
                    "configured on this aanya.")
            name = re.sub(r"[^A-Za-z0-9_.-]+", "-", (repo or "").strip()).strip("-")
            if not name:
                return "error: 'repo' must be the name for the new repository."
            local, err = user_workspace.confine(path, default=user_workspace.subdir("projects") / name)
            if err:
                return err
            local.mkdir(parents=True, exist_ok=True)
            if not (local / ".git").exists():
                _run(["git", "init", "-b", "main"], str(local), None, _GIT_TIMEOUT)
            _set_identity(local)
            info = github_link.create_repo(tok, name, private=bool(private), description=(message or "")[:300])
            full = info.get("full_name") or f"{github_link.login()}/{name}"
            _run(["git", "remote", "remove", "origin"], str(local), None, _GIT_TIMEOUT)
            _run(["git", "remote", "add", "origin", _clone_url(full)], str(local), None, _GIT_TIMEOUT)
            pushed = None
            code, _ = _run(["git", "rev-parse", "--verify", "HEAD"], str(local), None, _GIT_TIMEOUT)
            if code == 0:
                code, out = _run(["git", "push", "-u", "origin", "HEAD"], str(local), tok, _PUSH_TIMEOUT, cancel_event)
                pushed = code == 0
            return json.dumps({"path": str(local), "repo": full, "url": info.get("html_url"), "private": bool(private),
                               "pushed_existing_commits": pushed,
                               "note": "Repository created on the person's GitHub and wired as origin. Commit, then action='push'."})

        # the rest operate on an existing clone
        rp, err = _repo_path(path)
        if err:
            return err
        assert rp is not None
        full = _origin_full_name(rp, tok)

        if action == "sync":
            code, out = _run(["git", "fetch", "--prune", "origin"], str(rp), tok, _PUSH_TIMEOUT, cancel_event)
            if code != 0:
                return f"error: fetch failed: {out.strip()[-600:]}"
            code, dirty = _run(["git", "status", "--porcelain"], str(rp), tok, _GIT_TIMEOUT)
            cur = _current_branch(rp, tok)
            pulled = None
            if not dirty.strip():
                code, out = _run(["git", "pull", "--ff-only"], str(rp), tok, _PUSH_TIMEOUT, cancel_event)
                pulled = code == 0
            return json.dumps({"path": str(rp), "branch": cur, "fetched": True, "fast_forwarded": pulled,
                               "uncommitted_changes": bool(dirty.strip())})

        if action == "repo_status":
            _, st = _run(["git", "status", "--short", "--branch"], str(rp), tok, _GIT_TIMEOUT)
            _, log = _run(["git", "log", "-5", "--oneline"], str(rp), tok, _GIT_TIMEOUT)
            return json.dumps({"path": str(rp), "repo": full, "status": st.strip(), "recent_commits": log.strip()})

        if action == "branch":
            name = (branch or "").strip() or f"aanya/{_slug(message or title or '')}"
            code, out = _run(["git", "switch", "-c", name], str(rp), tok, _GIT_TIMEOUT)
            if code != 0:
                code, out = _run(["git", "switch", name], str(rp), tok, _GIT_TIMEOUT)
                if code != 0:
                    return f"error: could not create or switch to branch {name}: {out.strip()[-400:]}"
            return json.dumps({"path": str(rp), "branch": name})

        if action == "commit":
            msg = (message or "").strip()
            if not msg:
                return "error: 'message' is required for a commit."
            _run(["git", "add", "-A"], str(rp), tok, _GIT_TIMEOUT)
            code, staged = _run(["git", "diff", "--cached", "--quiet"], str(rp), tok, _GIT_TIMEOUT)
            if code == 0:
                return json.dumps({"path": str(rp), "committed": False, "note": "Nothing to commit; the tree is clean."})
            code, out = _run(["git", *_identity_args(rp, tok), "commit", "-q", "-m", msg], str(rp), tok, _GIT_TIMEOUT)
            if code != 0:
                return f"error: commit failed: {out.strip()[-600:]}"
            _, sha = _run(["git", "rev-parse", "--short", "HEAD"], str(rp), tok, _GIT_TIMEOUT)
            return json.dumps({"path": str(rp), "committed": True, "commit": sha.strip(), "branch": _current_branch(rp, tok)})

        if action == "push":
            cur = _current_branch(rp, tok)
            target = (branch or "").strip() or cur
            if not target or target == "HEAD":
                return "error: not on a branch; create one with action='branch' first."
            args = ["git", "push", "-u", "origin", f"HEAD:{target}" if target != cur else target]
            code, out = _run(args, str(rp), tok, _PUSH_TIMEOUT, cancel_event)
            if code != 0:
                return f"error: push failed: {out.strip()[-800:]}"
            return json.dumps({"path": str(rp), "repo": full, "pushed_branch": target,
                               "note": "Pushed. Open a pull request with action='pull_request' unless the person asked "
                                       "for a direct push, and tell them the branch name."})

        if action == "pull_request":
            if not full:
                return "error: opening a pull request needs an origin on github.com."
            if not tok:
                return _not_connected() if github_link.configured() else (
                    "error: opening a pull request needs a connected GitHub account, and GitHub access is not "
                    "configured on this aanya.")
            head = _current_branch(rp, tok)
            base_branch = (base or "").strip() or _default_branch(rp, tok, full)
            if head == base_branch:
                return f"error: you are on {base_branch} itself; create a branch (action='branch') and push it first."
            _, log = _run(["git", "log", "--oneline", f"origin/{base_branch}..HEAD"], str(rp), tok, _GIT_TIMEOUT)
            _, subject = _run(["git", "log", "-1", "--pretty=%s"], str(rp), tok, _GIT_TIMEOUT)
            pr_title = (title or "").strip() or subject.strip() or f"Changes on {head}"
            pr_body = (body or "").strip() or ("Changes:\n\n" + "\n".join(f"- {ln}" for ln in log.strip().splitlines()))
            pr = github_link.open_pull_request(tok, full, head, base_branch, pr_title, pr_body)
            return json.dumps({"url": pr.get("html_url"), "number": pr.get("number"), "head": head, "base": base_branch})

    except ValueError as exc:
        return f"error: {exc}"
    except Exception as exc:  # noqa: BLE001 — a tool never raises into the run
        return f"error: {type(exc).__name__}: {str(exc)[:400]}"
    return "error: unhandled action"


register(
    Tool(
        name="git_repo",
        aliases={"repository": "repo", "url": "repo", "workspace": "path", "folder": "path", "dir": "path",
                 "commit_message": "message", "msg": "message", "branch_name": "branch", "name": "repo"},
        description=(
            "Work on the person's GitHub repositories from here, the way hosted coding agents do: their code "
            "lives on GitHub, it is cloned ONCE into their workspace (projects/<repo>), the coding agent works "
            "there, and git carries the result back — commit, push a branch, open a pull request. Never ask a "
            "person to upload or send a repository, and never move repository files by hand. "
            "Access first: action='status' says whether aanya's server may act on their GitHub. If it is not "
            "connected, ASK the person in one plain sentence whether aanya may connect to their GitHub (read and "
            "push to their repositories); only when they agree call action='connect' and give them the link it "
            "returns, then check action='status' after they approve. action='disconnect' revokes it. "
            "Repositories: 'list_repos' (query= to filter) finds the repo a person means by a loose name; "
            "'clone' (repo=owner/name or the GitHub URL; path= optional) brings it into their workspace — "
            "idempotent, a second call fetches instead; 'sync' fetches and fast-forwards; 'repo_status' shows "
            "status and recent commits; 'branch' (branch= or derived from message=) creates/switches; 'commit' "
            "(message=) stages everything and commits with the person's identity; 'push' (branch= optional) "
            "pushes the current branch; 'pull_request' (title=, body=, base= optional) opens a PR from the current "
            "branch; 'create_repo' (repo=name, private=, path= optional) makes a new GitHub repository for a "
            "project built from scratch and wires it as origin. Typical flow: clone → point cursor_agent/"
            "claude_code at the path (the agent edits and may commit; it cannot push) → commit → branch if not "
            "already → push → pull_request, and tell the person the branch or PR link. If the person's code is "
            "only on their computer with no remote, ask them to push it to GitHub once (or do it through their "
            "device shell if their machine already has git set up) rather than copying files."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": list(_ACTIONS)},
                "repo": {"type": "string", "description": "owner/name, a GitHub URL, or (clone) a bare name the account has one of; (create_repo) the new repo's name."},
                "path": {"type": "string", "description": "The clone's folder in the workspace; default projects/<repo name>."},
                "branch": {"type": "string", "description": "Branch name for 'branch' / 'push'."},
                "message": {"type": "string", "description": "Commit message ('commit'); also seeds a branch name or a new repo's description."},
                "title": {"type": "string", "description": "Pull request title (default: last commit subject)."},
                "body": {"type": "string", "description": "Pull request body (default: the commit list)."},
                "base": {"type": "string", "description": "Pull request base branch (default: the repo's default branch)."},
                "query": {"type": "string", "description": "Filter for 'list_repos'."},
                "private": {"type": "boolean", "description": "'create_repo': private (default true)."},
            },
            "required": ["action"],
        },
        handler=_git_repo,
        parallel_safe=False,
        family="coding",
    )
)
