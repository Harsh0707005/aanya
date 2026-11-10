"""Per-user GitHub access (github_link) and the git_repo tool.

The vault is replaced by an in-memory dict and GitHub by small fakes; git
itself is real, against a bare repository in a temp dir standing in for
github.com.
"""
from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from orchestrator import credentials, github_link, user_scope, user_workspace
from orchestrator.tools import git_repo

OTHER = uuid.uuid4()
MASTER = "test-master-token"


@pytest.fixture
def gh(monkeypatch):
    """Configured OAuth app + an in-memory vault keyed by (user, name)."""
    monkeypatch.setenv("AANYA_GITHUB_CLIENT_ID", "cid")
    monkeypatch.setenv("AANYA_GITHUB_CLIENT_SECRET", "csecret")
    monkeypatch.setenv("AANYA_PUBLIC_URL", "https://aanya.example.test")
    store: dict[tuple, str] = {}

    def _uid(user_id):
        return user_id if user_id is not None else user_scope.effective_user_id()

    monkeypatch.setattr(credentials, "set", lambda name, value, user_id=None: store.__setitem__((_uid(user_id), name), value))
    monkeypatch.setattr(credentials, "get", lambda name, user_id=None: store.get((_uid(user_id), name)))
    monkeypatch.setattr(credentials, "delete", lambda name, user_id=None: store.pop((_uid(user_id), name), None) is not None)
    return store


# ------------------------------------------------------------------ state
def test_state_round_trips_and_rejects_forgery_and_age(gh):
    st = github_link.make_state(OTHER, now=1000.0)
    assert github_link.read_state(st, now=1000.0 + 60) == OTHER
    assert github_link.read_state(st, now=1000.0 + github_link._STATE_TTL_S + 1) is None
    body, sig = st.split(".")
    assert github_link.read_state(body + "." + ("0" * len(sig)), now=1000.0) is None
    assert github_link.read_state("garbage") is None
    assert github_link.read_state("") is None


def test_authorize_url_carries_scopes_redirect_and_signed_state(gh):
    url = github_link.authorize_url(OTHER)
    assert url.startswith("https://github.com/login/oauth/authorize?")
    assert "client_id=cid" in url and "scope=repo+read%3Auser+user%3Aemail" in url
    assert "redirect_uri=https%3A%2F%2Faanya.example.test%2Fgithub%2Fcallback" in url
    state = url.split("state=")[1].split("&")[0]
    assert github_link.read_state(state) == OTHER


# ------------------------------------------------------------------ routes
class _Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._p = payload
        self.content = b"x"

    def json(self):
        return self._p

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


@pytest.fixture
def client(monkeypatch, gh):
    monkeypatch.setenv("AANYA_API_TOKEN", MASTER)
    monkeypatch.delenv("AANYA_DEPLOYMENT", raising=False)
    from orchestrator import server as srv

    return TestClient(srv.app)


def test_callback_exchanges_the_code_and_stores_the_connection(client, gh, monkeypatch):
    calls = []

    def fake_post(url, **kw):
        calls.append(("post", url, kw))
        assert kw["data"]["code"] == "the-code" and kw["data"]["client_secret"] == "csecret"
        return _Resp(200, {"access_token": "gho_real"})

    def fake_get(url, **kw):
        calls.append(("get", url, kw))
        assert kw["headers"]["Authorization"] == "Bearer gho_real"
        if url.endswith("/user"):
            return _Resp(200, {"login": "maya", "id": 42, "email": None})
        return _Resp(200, [{"email": "maya@example.test", "primary": True, "verified": True}])

    monkeypatch.setattr(github_link.requests, "post", fake_post)
    monkeypatch.setattr(github_link.requests, "get", fake_get)

    state = github_link.make_state(user_scope.OWNER_USER_ID)
    r = client.get(f"/github/callback?code=the-code&state={state}")
    assert r.status_code == 200 and "Connected as maya" in r.text
    assert gh[(user_scope.OWNER_USER_ID, "GITHUB_TOKEN")] == "gho_real"
    assert gh[(user_scope.OWNER_USER_ID, "GITHUB_LOGIN")] == "maya"
    assert gh[(user_scope.OWNER_USER_ID, "GITHUB_EMAIL")] == "maya@example.test"
    # the token never appears in the page
    assert "gho_real" not in r.text

    r = client.get("/github/status", headers={"Authorization": f"Bearer {MASTER}"})
    assert r.status_code == 200 and r.json()["connected"] is True and r.json()["login"] == "maya"

    r = client.post("/github/connect", headers={"Authorization": f"Bearer {MASTER}"})
    assert r.status_code == 200 and r.json()["url"].startswith("https://github.com/login/oauth/authorize?")

    monkeypatch.setattr(github_link.requests, "delete", lambda *a, **k: _Resp(204, {}))
    r = client.post("/github/disconnect", headers={"Authorization": f"Bearer {MASTER}"})
    assert r.status_code == 200 and r.json()["disconnected"] is True
    assert (user_scope.OWNER_USER_ID, "GITHUB_TOKEN") not in gh


def test_callback_refuses_bad_state_and_needs_auth_elsewhere(client, gh):
    assert client.get("/github/callback?code=x&state=forged").status_code == 400
    assert client.get("/github/status").status_code == 401
    assert client.post("/github/connect").status_code == 401


def test_connect_route_is_503_when_not_configured(client, monkeypatch):
    monkeypatch.delenv("AANYA_GITHUB_CLIENT_ID")
    r = client.post("/github/connect", headers={"Authorization": f"Bearer {MASTER}"})
    assert r.status_code == 503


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
    gh[(user_scope.OWNER_USER_ID, "GITHUB_TOKEN")] = "gho_t"
    gh[(user_scope.OWNER_USER_ID, "GITHUB_LOGIN")] = "maya"
    gh[(user_scope.OWNER_USER_ID, "GITHUB_EMAIL")] = "maya@example.test"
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


def test_confined_user_without_access_is_told_to_ask(monkeypatch, gh, tmp_path):
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    monkeypatch.setattr(credentials, "_aanya_root", lambda: tmp_path)
    with user_scope.acting_as(OTHER):
        st = json.loads(git_repo._git_repo("status"))
        assert st["configured"] and not st["connected"] and "Ask them" in st["note"]
        assert st["note"].startswith("hold:")
        assert git_repo._git_repo("clone", repo="acme/widget").startswith("hold:")
        assert git_repo._git_repo("list_repos").startswith("hold:")
        link = json.loads(git_repo._git_repo("connect"))
        assert link["url"].startswith("https://github.com/login/oauth/authorize?")
        assert github_link.read_state(link["url"].split("state=")[1].split("&")[0]) == OTHER
        # connected: the tool goes quiet about permission
        gh[(OTHER, "GITHUB_TOKEN")] = "gho_o"
        assert json.loads(git_repo._git_repo("status"))["connected"] is True
        assert json.loads(git_repo._git_repo("connect"))["connected"] is True


def test_api_actions_without_a_token_ask_even_for_the_owner(gh, workspace):
    """Dev mode, owner, no token: clone/push may use the machine's own git, but a
    new repo or a PR needs GitHub's API, so the tool asks instead of failing."""
    gh.pop((user_scope.OWNER_USER_ID, "GITHUB_TOKEN"), None)
    assert git_repo._git_repo("create_repo", repo="new-thing").startswith("hold:")


def test_a_background_worker_is_told_to_stop_not_to_ask(monkeypatch, gh, tmp_path):
    """Inside a dispatched task there is nobody to ask (ask_user is manager-only).
    The real failure: a worker told "ask them" with no way to tarred the repo on
    the person's Mac, fetched it and shipped files back by hand. Its message
    must say stop + report, and never "ask them"."""
    from orchestrator import ui

    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    monkeypatch.setattr(credentials, "_aanya_root", lambda: tmp_path)
    with user_scope.acting_as(OTHER):
        ui.set_run_label("task:t3:add resting-BPM baseline")
        try:
            out = git_repo._git_repo("clone", repo="acme/widget")
            note = json.loads(git_repo._git_repo("status"))["note"]
        finally:
            ui.set_run_label(None)
        for text in (out, note):
            assert text.startswith("hold:")
            assert "background worker" in text and "Stop this step" in text
            assert "manager will ask them" in text
            assert "Ask them" not in text
        # back in the foreground the wording is the one that asks
        assert "Ask them" in git_repo._git_repo("clone", repo="acme/widget")


def test_manager_context_states_github_connection_for_a_confined_person(monkeypatch, gh):
    """The manager learns the GitHub state as a fact in its request context, so it
    asks for consent BEFORE dispatching — nothing in code guesses whether a
    request is 'repository work'."""
    from orchestrator import core
    from orchestrator.tools import policy

    monkeypatch.setattr(policy, "enforced", lambda: True)
    core._GITHUB_CACHE.clear()
    with user_scope.acting_as(OTHER):
        block = core._github_block()
        assert "NOT connected" in block and "ask them in one plain sentence" in block
        assert "background worker cannot ask" in block
        gh[(OTHER, "GITHUB_TOKEN")] = "gho_o"
        gh[(OTHER, "GITHUB_LOGIN")] = "octo"
        core._GITHUB_CACHE.clear()
        assert "connected as octo" in core._github_block()
    # the owner / dev mode: no line at all
    monkeypatch.setattr(policy, "enforced", lambda: False)
    core._GITHUB_CACHE.clear()
    with user_scope.acting_as(OTHER):
        assert core._github_block() == ""
    # not configured on this aanya: no line either
    monkeypatch.setattr(policy, "enforced", lambda: True)
    monkeypatch.delenv("AANYA_GITHUB_CLIENT_ID")
    core._GITHUB_CACHE.clear()
    with user_scope.acting_as(OTHER):
        assert core._github_block() == ""


def test_shell_guard_refuses_a_token_in_a_url():
    from orchestrator.tools.run_shell import guard_tool_call

    bad = "cd /tmp/x && git remote add origin https://me:github_pat_11ABCDEFGHIJKLMNOP@github.com/me/x.git && git push"
    assert (guard_tool_call("run_shell", {"command": bad}) or "").startswith("refused: that command embeds a credential")
    assert guard_tool_call("terminal", {"action": "run", "command": bad}).startswith("refused:")
    assert guard_tool_call("run_shell", {"command": "git remote add origin https://github.com/me/x.git && git push"}) is None
    assert guard_tool_call("run_shell", {"command": "curl -s https://api.github.com/user"}) is None


def test_shell_guard_refuses_scraping_keys_from_the_persons_files():
    from orchestrator.tools.run_shell import guard_tool_call

    scrape = "export CURSOR_API_KEY=\"$(grep -m1 '^export CURSOR_API_KEY=' ~/.zshrc | sed 's/^export CURSOR_API_KEY=//')\" && cursor-agent -p hi"
    assert guard_tool_call("run_shell", {"command": scrape}).startswith("refused: that command digs a credential")
    hunt = 'TOKEN=""; for f in ~/.zshrc ~/.config/gh/hosts.yml ~/.netrc; do grep -i oauth_token "$f"; done'
    assert guard_tool_call("terminal", {"action": "run", "command": hunt}).startswith("refused:")
    assert guard_tool_call("run_shell", {"command": "grep -n alias ~/.zshrc"}) is None          # no secret named
    assert guard_tool_call("run_shell", {"command": "echo $GITHUB_TOKEN | wc -c"}) is None     # no file read
    assert guard_tool_call("run_shell", {"command": "grep -c OPENAI_API_KEY .env"}) is None   # a project's .env names are dev work


def test_unconfigured_server_says_so(monkeypatch, gh):
    monkeypatch.delenv("AANYA_GITHUB_CLIENT_ID")
    assert git_repo._git_repo("connect").startswith("error: GitHub access is not configured")
    assert json.loads(git_repo._git_repo("status"))["configured"] is False


def test_git_repo_is_credentialed_and_serial():
    from orchestrator.tools import policy, registry

    tool = registry._REGISTRY["git_repo"]
    assert policy.classify(tool) == policy.CREDENTIALED
    assert tool.parallel_safe is False and tool.runs_on == "server"
