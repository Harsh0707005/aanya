"""Per-user GitHub access (github_link, through Composio) and the git_repo tool.

Composio is replaced by a small in-memory fake and GitHub's API by stubs; git
itself is real, against a bare repository in a temp dir standing in for
github.com.
"""
from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator import composio_link, github_link, user_scope, user_workspace
from orchestrator.tools import git_repo

OTHER = uuid.uuid4()


class FakeComposio:
    """Just enough of composio_link for github_link: per-user connected
    accounts, the token behind each, and connect/disconnect."""

    def __init__(self):
        self.accounts: dict[str, list[dict]] = {}      # composio user id -> [{id, name, status}]
        self.tokens: dict[str, str] = {}                # account id -> access token
        self.connects: list[str] = []
        self.removed: list[str] = []

    def uid(self, user_id=None):
        return str(user_id if user_id is not None else user_scope.effective_user_id())

    def connect_github(self, user_id, token, name="GitHub", status="connected"):
        acc_id = f"ca_{len(self.tokens) + 1}"
        self.accounts.setdefault(self.uid(user_id), []).append({"id": acc_id, "name": name, "status": status})
        self.tokens[acc_id] = token
        return acc_id

    # --- what composio_link exposes -------------------------------------
    def _accounts(self, user_id=None):
        rows = self.accounts.get(self.uid(user_id), [])
        return {"github": list(rows)} if rows else {}

    def client(self):
        fake = self

        class _Accounts:
            def get(self, account_id):
                return SimpleNamespace(state=SimpleNamespace(val=SimpleNamespace(access_token=fake.tokens.get(account_id))))

        return SimpleNamespace(connected_accounts=_Accounts())

    def connect(self, slug, name=None, account_id=None):
        assert slug == "github"
        self.connects.append(self.uid())
        return {"slug": slug, "redirect_url": "https://connect.composio.dev/link/abc123", "name": name or "GitHub",
                "account_id": "ca_pending"}

    def disconnect(self, slug, account_id=None):
        rows = self.accounts.pop(self.uid(), [])
        self.removed += [r["id"] for r in rows]
        return {"slug": slug, "removed": len(rows)}


@pytest.fixture
def gh(monkeypatch):
    """Composio configured, backed by FakeComposio; GitHub's /user answers for
    any token as 'maya'."""
    monkeypatch.setenv("COMPOSIO_API_KEY", "ck_test")
    fake = FakeComposio()
    monkeypatch.setattr(composio_link, "composio_user_id", lambda uid=None: fake.uid(uid))
    monkeypatch.setattr(composio_link, "_accounts", fake._accounts)
    monkeypatch.setattr(composio_link, "client", fake.client)
    monkeypatch.setattr(composio_link, "connect", fake.connect)
    monkeypatch.setattr(composio_link, "disconnect", fake.disconnect)
    github_link._cache.clear()

    def fake_get(url, **kw):
        assert kw["headers"]["Authorization"].startswith("Bearer ")
        if url.endswith("/user"):
            return _Resp(200, {"login": "maya", "id": 42, "email": None})
        if url.endswith("/user/emails"):
            return _Resp(200, [{"email": "maya@example.test", "primary": True, "verified": True}])
        raise AssertionError(f"unexpected GET {url}")

    monkeypatch.setattr(github_link.requests, "get", fake_get)
    return fake


class _Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._p = payload
        self.content = b"x"

    def json(self):
        return self._p

    def raise_for_status(self):
        if self.status_code >= 400:
            exc = github_link.requests.HTTPError(f"HTTP {self.status_code}")
            exc.response = self
            raise exc


# ------------------------------------------------------------------ connection
def test_connection_is_read_from_composio_and_cached(gh):
    assert github_link.status() == {"configured": True, "connected": False, "login": None, "account": None,
                                    "scopes": github_link.SCOPES}
    gh.connect_github(user_scope.OWNER_USER_ID, "gho_real", name="Work")
    st = github_link.status()
    assert st["connected"] and st["login"] == "maya" and st["account"] == "Work"
    assert github_link.token() == "gho_real" and github_link.email() == "maya@example.test"
    # cached: a change in Composio is not seen until the cache is dropped
    gh.tokens["ca_1"] = "gho_rotated"
    assert github_link.token() == "gho_real"
    github_link.forget_cache()
    assert github_link.token() == "gho_rotated"


def test_a_not_connected_answer_is_never_cached(gh):
    assert github_link.connected() is False
    gh.connect_github(user_scope.OWNER_USER_ID, "gho_new")
    assert github_link.connected() is True        # seen at once, no five-minute wait


def test_connections_are_per_user(gh):
    gh.connect_github(OTHER, "gho_other")
    assert github_link.token() is None
    with user_scope.acting_as(OTHER):
        assert github_link.token() == "gho_other"
    # a pending (unfinished) account is not a connection
    gh.connect_github(user_scope.OWNER_USER_ID, "gho_pending", status="pending")
    assert github_link.token() is None


def test_a_dead_token_reads_as_not_connected(gh, monkeypatch):
    gh.connect_github(user_scope.OWNER_USER_ID, "gho_dead")
    monkeypatch.setattr(github_link.requests, "get", lambda url, **kw: _Resp(401, {"message": "Bad credentials"}))
    assert github_link.status()["connected"] is False
    assert github_link._cache == {}


def test_connect_link_and_forget_go_through_composio(gh):
    link = github_link.connect_link()
    assert link["url"].startswith("https://connect.composio.dev/") and gh.connects == [gh.uid()]
    gh.connect_github(user_scope.OWNER_USER_ID, "gho_real")
    assert github_link.connected()
    assert github_link.forget() is True and gh.removed == ["ca_1"]
    assert github_link.connected() is False


def test_unconfigured_composio_means_no_connection(gh, monkeypatch):
    monkeypatch.delenv("COMPOSIO_API_KEY")
    gh.connect_github(user_scope.OWNER_USER_ID, "gho_real")
    assert github_link.configured() is False and github_link.token() is None
    assert github_link.status()["configured"] is False


# ------------------------------------------------------------------ git_repo
def _git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def remote(tmp_path):
    """A bare repo standing in for github.com/acme/widget, with one commit on main."""
    bare = tmp_path / "remote" / "widget.git"
    bare.parent.mkdir()
    _git("init", "--bare", "-b", "main", str(bare), cwd=tmp_path)
    seed = tmp_path / "seed"
    _git("clone", str(bare), str(seed), cwd=tmp_path)
    (seed / "README.md").write_text("# widget\n")
    _git("-c", "user.name=seed", "-c", "user.email=seed@example.test", "add", "-A", cwd=seed)
    _git("-c", "user.name=seed", "-c", "user.email=seed@example.test", "commit", "-qm", "seed", cwd=seed)
    _git("push", "-q", "origin", "main", cwd=seed)
    return bare


@pytest.fixture
def workspace(monkeypatch, tmp_path, gh, remote):
    """Dev mode (unconfined) with the projects folder redirected into tmp, a
    connected GitHub identity and github.com replaced by the bare repo."""
    monkeypatch.delenv("AANYA_DEPLOYMENT", raising=False)
    projects = tmp_path / "projects"
    projects.mkdir()
    monkeypatch.setattr(user_workspace, "subdir", lambda name, user_id=None: projects)
    gh.connect_github(user_scope.OWNER_USER_ID, "gho_t")
    monkeypatch.setattr(git_repo, "_clone_url", lambda full: str(remote))
    # origin is the bare path here, not a github.com URL, so name it as the real one would read
    monkeypatch.setattr(git_repo, "_origin_full_name", lambda rp, tok: "acme/widget")
    return projects


def test_full_name_parsing(gh):
    for spec in ("acme/widget", "https://github.com/acme/widget", "https://github.com/acme/widget.git",
                 "git@github.com:acme/widget.git", "github.com/acme/widget/"):
        assert git_repo._full_name(spec, None) == "acme/widget", spec
    with pytest.raises(ValueError):
        git_repo._full_name("just-a-name", None)
    with pytest.raises(ValueError):
        git_repo._full_name("", None)


def test_clone_commit_branch_push_pull_request(workspace, remote, monkeypatch):
    out = json.loads(git_repo._git_repo("clone", repo="acme/widget"))
    path = Path(out["path"])
    assert path == workspace / "widget" and out["branch"] == "main" and (path / "README.md").exists()
    # identity set per repo so a sandboxed agent's own commits carry the person's name
    assert _git("config", "user.email", cwd=path).strip() == "maya@example.test"
    # the token travels through GIT_ASKPASS, never into the stored remote URL
    assert "gho_t" not in _git("remote", "get-url", "origin", cwd=path)

    again = json.loads(git_repo._git_repo("clone", repo="https://github.com/acme/widget"))
    assert again["already_cloned"] is True and again["fetched"] is True

    (path / "feature.txt").write_text("hello\n")
    st = json.loads(git_repo._git_repo("repo_status", path=str(path)))
    assert "feature.txt" in st["status"]

    br = json.loads(git_repo._git_repo("branch", path=str(path), message="Add the feature file"))
    assert br["branch"] == "aanya/add-the-feature-file"

    c = json.loads(git_repo._git_repo("commit", path=str(path), message="Add feature"))
    assert c["committed"] is True and c["branch"] == "aanya/add-the-feature-file"
    assert _git("log", "-1", "--pretty=%an <%ae>", cwd=path).strip() == "maya <maya@example.test>"
    assert json.loads(git_repo._git_repo("commit", path=str(path), message="again"))["committed"] is False

    p = json.loads(git_repo._git_repo("push", path=str(path)))
    assert p["pushed_branch"] == "aanya/add-the-feature-file"
    assert "aanya/add-the-feature-file" in _git("branch", cwd=remote)

    opened = {}

    def fake_pr(tok, full, head, base, title, body):
        opened.update(tok=tok, full=full, head=head, base=base, title=title, body=body)
        return {"html_url": "https://github.com/acme/widget/pull/7", "number": 7}

    monkeypatch.setattr(github_link, "open_pull_request", fake_pr)
    monkeypatch.setattr(github_link, "repo_info", lambda tok, full: {"default_branch": "main"})
    pr = json.loads(git_repo._git_repo("pull_request", path=str(path)))
    assert pr["number"] == 7 and opened["head"] == "aanya/add-the-feature-file" and opened["base"] == "main"
    assert opened["title"] == "Add feature" and "Add feature" in opened["body"] and opened["tok"] == "gho_t"

    s = json.loads(git_repo._git_repo("sync", path=str(path)))
    assert s["fetched"] is True and s["uncommitted_changes"] is False


def test_pull_request_from_the_default_branch_is_refused(workspace):
    out = json.loads(git_repo._git_repo("clone", repo="acme/widget"))
    r = git_repo._git_repo("pull_request", path=out["path"])
    assert r.startswith("error:") and "create a branch" in r


def test_repo_actions_need_a_clone(workspace, tmp_path):
    bad = tmp_path / "nothing"
    bad.mkdir()
    assert git_repo._git_repo("commit", path=str(bad), message="x").startswith("error:")
    assert git_repo._git_repo("push", path=str(bad)).startswith("error:")


def test_confined_user_without_access_is_told_to_ask(monkeypatch, gh):
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    with user_scope.acting_as(OTHER):
        st = json.loads(git_repo._git_repo("status"))
        assert st["configured"] and not st["connected"] and "Ask them" in st["note"]
        assert git_repo._git_repo("clone", repo="acme/widget").startswith("not connected:")
        assert git_repo._git_repo("list_repos").startswith("not connected:")
        link = json.loads(git_repo._git_repo("connect"))
        assert link["url"].startswith("https://connect.composio.dev/") and "Connectors tab" in link["next"]
        assert gh.connects == [str(OTHER)]
        # connected: the tool goes quiet about permission
        gh.connect_github(OTHER, "gho_o")
        assert json.loads(git_repo._git_repo("status"))["connected"] is True
        assert json.loads(git_repo._git_repo("connect"))["connected"] is True
        assert json.loads(git_repo._git_repo("disconnect"))["disconnected"] is True
        assert json.loads(git_repo._git_repo("status"))["connected"] is False


def test_api_actions_without_a_token_ask_even_for_the_owner(gh, workspace):
    """Dev mode, owner, no GitHub in Composio: clone/push may use the machine's
    own git, but a new repo or a PR needs GitHub's API, so the tool asks
    instead of failing (the worker otherwise treats it as a dead end)."""
    gh.accounts.clear(); github_link._cache.clear()
    assert git_repo._git_repo("create_repo", repo="new-thing").startswith("not connected:")


def test_unconfigured_server_says_so(monkeypatch, gh):
    monkeypatch.delenv("COMPOSIO_API_KEY")
    assert git_repo._git_repo("connect").startswith("error: app connections (Composio) are not configured")
    assert json.loads(git_repo._git_repo("status"))["configured"] is False


def test_git_repo_is_credentialed_and_serial():
    from orchestrator.tools import policy, registry

    tool = registry._REGISTRY["git_repo"]
    assert policy.classify(tool) == policy.CREDENTIALED
    assert tool.parallel_safe is False and tool.runs_on == "server"
