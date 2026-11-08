"""Per-user workspaces on the shared server, the sandbox wrapper and the
loopback credential proxy for server-side coding agents."""
from __future__ import annotations

import http.server
import json
import os
import threading
import urllib.request
import uuid
from pathlib import Path

import pytest

from orchestrator import agent_sandbox, anthropic_proxy, credentials, deployment, user_scope, user_workspace

OTHER = uuid.uuid4()


@pytest.fixture
def prod_root(monkeypatch, tmp_path):
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    monkeypatch.setattr(credentials, "_aanya_root", lambda: tmp_path)
    return tmp_path


# ------------------------------------------------------------ confinement
def test_dev_and_owner_are_not_confined(monkeypatch, tmp_path):
    monkeypatch.delenv("AANYA_DEPLOYMENT", raising=False)
    with user_scope.acting_as(OTHER):
        assert not user_workspace.confined()
        assert user_workspace.root() == Path.home()
        p, err = user_workspace.confine("~/Desktop/x.pdf")
        assert err is None and p == Path.home() / "Desktop" / "x.pdf"
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    with user_scope.acting_as(user_scope.OWNER_USER_ID):
        assert not user_workspace.confined()
        assert user_workspace.root() == Path.home()


def test_confined_user_gets_a_workspace_with_subfolders(prod_root):
    with user_scope.acting_as(OTHER):
        assert user_workspace.confined()
        root = user_workspace.root()
        assert root == prod_root / "users" / str(OTHER) / "workspace"
        for sub in ("files", "projects", "out"):
            assert (root / sub).is_dir()
        assert oct(root.stat().st_mode & 0o777) == "0o700"
        assert user_workspace.subdir("files") == root / "files"
        # another user has their own
        with user_scope.acting_as(uuid.uuid4()):
            assert user_workspace.root() != root


def test_confine_resolves_inside_and_refuses_escapes(prod_root):
    with user_scope.acting_as(OTHER):
        root = user_workspace.root()
        p, err = user_workspace.confine("")
        assert err is None and p == root
        p, err = user_workspace.confine("out/report.pdf")
        assert err is None and p == root.resolve() / "out" / "report.pdf"
        p, err = user_workspace.confine(str(root / "projects" / "site"))
        assert err is None and p == root.resolve() / "projects" / "site"
        # "~" means the person's own space, not the server's home
        p, err = user_workspace.confine("~/files/a.txt")
        assert err is None and p == root.resolve() / "files" / "a.txt"
        for bad in ("/etc/hosts", "/opt/aanya/.env", "../../../etc/passwd", str(Path.home() / ".ssh")):
            p, err = user_workspace.confine(bad)
            assert p is None and err and "outside your workspace" in err, bad
        # a symlink planted in the workspace cannot reach out
        (root / "files" / "escape").symlink_to("/etc")
        p, err = user_workspace.confine("files/escape/hosts")
        assert p is None and "outside your workspace" in err


def test_unique_destination_never_overwrites(tmp_path):
    (tmp_path / "a.pdf").write_text("1")
    assert user_workspace.unique_destination(tmp_path, "a.pdf") == tmp_path / "a-2.pdf"
    (tmp_path / "a-2.pdf").write_text("2")
    assert user_workspace.unique_destination(tmp_path, "a.pdf") == tmp_path / "a-3.pdf"
    assert user_workspace.unique_destination(tmp_path, "../../x y?.txt").name == "x y_.txt"


def test_prompt_block_only_for_confined_users(prod_root):
    with user_scope.acting_as(user_scope.OWNER_USER_ID):
        assert user_workspace.prompt_block() == ""
    with user_scope.acting_as(OTHER):
        block = user_workspace.prompt_block()
        assert str(user_workspace.root()) in block
        assert "fetch_from_device" in block and "save_to_device" in block
        assert "Never quote this server path" in block


# ------------------------------------------------------------ sandbox
def test_sandbox_prepare_is_a_noop_when_unconfined(monkeypatch):
    monkeypatch.delenv("AANYA_DEPLOYMENT", raising=False)
    argv = ["claude", "-p", "hi"]
    out, env, err = agent_sandbox.prepare("claude", argv, "/tmp")
    assert (out, env, err) == (argv, None, None)


def test_sandbox_fails_closed_without_bwrap(prod_root, monkeypatch):
    monkeypatch.setattr(agent_sandbox, "available", lambda: False)
    with user_scope.acting_as(OTHER):
        out, env, err = agent_sandbox.prepare("claude", ["claude"], "/x")
        assert out is None and env is None
        assert err.startswith("error:") and "sandbox" in err and "install" in err


def test_sandbox_argv_binds_only_the_workspace_and_cli(prod_root, monkeypatch):
    monkeypatch.setattr(agent_sandbox, "bwrap_path", lambda: "/usr/bin/bwrap")
    monkeypatch.setattr(agent_sandbox, "available", lambda: True)
    monkeypatch.setattr(agent_sandbox, "_cli_dirs", lambda kind: ["/opt/claude"])
    monkeypatch.setattr(anthropic_proxy, "start", lambda: "http://127.0.0.1:4242")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-real-secret")
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret")
    with user_scope.acting_as(OTHER):
        root = user_workspace.root()
        argv, env, err = agent_sandbox.prepare("claude", ["claude", "-p", "x"], str(root / "projects"))
        assert err is None
        joined = " ".join(argv)
        assert argv[0] == "/usr/bin/bwrap" and argv[-3:] == ["claude", "-p", "x"]
        assert f"--bind {root} {root}" in joined
        assert "--ro-bind /opt/claude /opt/claude" in joined
        assert "/opt/aanya" not in joined and "--bind /home" not in joined
        assert "--tmpfs /home" in joined and "--tmpfs /opt" in joined
        assert "--clearenv" in joined and f"--chdir {root / 'projects'}" in joined
        # the environment is built from scratch: proxy, placeholder, no server secrets
        assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:4242"
        assert env["ANTHROPIC_API_KEY"] == anthropic_proxy.PLACEHOLDER_KEY
        assert "sk-real-secret" not in joined and "DATABASE_URL" not in env
        assert env["HOME"] == str(agent_sandbox.agent_home())
        assert str(agent_sandbox.agent_home()).startswith(str(prod_root / "users" / str(OTHER)))


def test_sandbox_binds_the_real_resolv_conf_when_it_lives_under_run(prod_root, monkeypatch):
    """systemd-resolved hosts symlink /etc/resolv.conf into /run, which is an
    empty tmpfs in the sandbox — without this bind Cursor cannot resolve its
    API host (Claude Code never noticed, it talks to the loopback proxy)."""
    import os as _os

    monkeypatch.setattr(agent_sandbox, "bwrap_path", lambda: "/usr/bin/bwrap")
    monkeypatch.setattr(agent_sandbox, "available", lambda: True)
    monkeypatch.setattr(agent_sandbox, "_cli_dirs", lambda kind: ["/opt/cursor-agent"])
    monkeypatch.setattr(agent_sandbox.os.path, "realpath",
                        lambda p: "/run/systemd/resolve/stub-resolv.conf" if p == "/etc/resolv.conf" else _os.path.abspath(p))
    with user_scope.acting_as(OTHER):
        argv, env, err = agent_sandbox.prepare("cursor", ["cursor-agent", "-p", "x"], str(user_workspace.root()))
    assert err is None
    assert "--ro-bind-try /run/systemd/resolve/stub-resolv.conf /run/systemd/resolve/stub-resolv.conf" in " ".join(argv)
    # a plain file in /etc needs no extra bind
    monkeypatch.setattr(agent_sandbox.os.path, "realpath", lambda p: "/etc/resolv.conf" if p == "/etc/resolv.conf" else _os.path.abspath(p))
    with user_scope.acting_as(OTHER):
        argv, _, _ = agent_sandbox.prepare("cursor", ["cursor-agent", "-p", "x"], str(user_workspace.root()))
    assert "--ro-bind-try" not in " ".join(argv)


def test_sandbox_cursor_gets_its_key_and_can_be_kept_owner_only(prod_root, monkeypatch):
    monkeypatch.setattr(agent_sandbox, "bwrap_path", lambda: "/usr/bin/bwrap")
    monkeypatch.setattr(agent_sandbox, "available", lambda: True)
    monkeypatch.setattr(agent_sandbox, "_cli_dirs", lambda kind: ["/opt/cursor-agent"])
    monkeypatch.setenv("CURSOR_API_KEY", "crsr_test")
    with user_scope.acting_as(OTHER):
        argv, env, err = agent_sandbox.prepare("cursor", ["cursor-agent"], str(user_workspace.root()))
        assert err is None and env["CURSOR_API_KEY"] == "crsr_test"
        monkeypatch.setenv("AANYA_CURSOR_FOR_USERS", "0")
        argv, env, err = agent_sandbox.prepare("cursor", ["cursor-agent"], str(user_workspace.root()))
        assert argv is None and "claude_code" in err


# ------------------------------------------------------------ credential proxy
class _Upstream(http.server.BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *a):
        return

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        _Upstream.seen.append({"path": self.path, "headers": dict(self.headers), "body": body})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for piece in (b"event: a\ndata: 1\n\n", b"event: b\ndata: 2\n\n"):
            self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
            self.wfile.flush()
        self.wfile.write(b"0\r\n\r\n")


@pytest.fixture
def upstream(monkeypatch):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    _Upstream.seen.clear()
    monkeypatch.setenv("AANYA_ANTHROPIC_UPSTREAM", f"http://127.0.0.1:{srv.server_address[1]}")
    anthropic_proxy.stop()
    yield srv
    anthropic_proxy.stop()
    srv.shutdown()
    srv.server_close()


def test_proxy_swaps_the_credential_and_streams(upstream, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-the-real-one")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    base = anthropic_proxy.start()
    assert base.startswith("http://127.0.0.1:")
    assert anthropic_proxy.start() == base  # one server per process
    req = urllib.request.Request(
        base + "/v1/messages?beta=true", data=json.dumps({"model": "m"}).encode(), method="POST",
        headers={"x-api-key": anthropic_proxy.PLACEHOLDER_KEY, "Authorization": "Bearer junk",
                 "anthropic-version": "2023-06-01", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        assert resp.status == 200
        body = resp.read()
    assert b"data: 1" in body and b"data: 2" in body
    seen = _Upstream.seen[0]
    hdrs = {k.lower(): v for k, v in seen["headers"].items()}
    assert seen["path"] == "/v1/messages?beta=true"
    assert hdrs["x-api-key"] == "sk-the-real-one"
    assert "authorization" not in hdrs
    assert hdrs["anthropic-version"] == "2023-06-01"
    assert json.loads(seen["body"]) == {"model": "m"}


def test_proxy_prefers_a_setup_token_and_needs_some_credential(upstream, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-xyz")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-key")
    base = anthropic_proxy.start()
    req = urllib.request.Request(base + "/v1/messages", data=b"{}", method="POST",
                                 headers={"x-api-key": "placeholder"})
    urllib.request.urlopen(req, timeout=10).read()
    hdrs = {k.lower(): v for k, v in _Upstream.seen[-1]["headers"].items()}
    assert hdrs["authorization"] == "Bearer sk-ant-oat01-xyz"
    assert "x-api-key" not in hdrs
    # a subscription token is only accepted with the oauth beta flag, which the
    # sandboxed Claude Code (holding a placeholder API key) does not send itself
    assert hdrs["anthropic-beta"] == anthropic_proxy.OAUTH_BETA
    req = urllib.request.Request(base + "/v1/messages", data=b"{}", method="POST",
                                 headers={"x-api-key": "placeholder", "Anthropic-Beta": "fine-grained-tool-streaming-2025-05-14"})
    urllib.request.urlopen(req, timeout=10).read()
    hdrs = {k.lower(): v for k, v in _Upstream.seen[-1]["headers"].items()}
    assert hdrs["anthropic-beta"] == "fine-grained-tool-streaming-2025-05-14," + anthropic_proxy.OAUTH_BETA
    anthropic_proxy.stop()
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert anthropic_proxy.start() is None


def test_confined_agent_workspace_is_created_when_missing(prod_root, monkeypatch):
    """A worker's first call names projects/<new-name>; inside the user's own
    workspace that folder is created rather than refused (a live run lost a
    turn to 'no such directory' and then asked the agent to mkdir it)."""
    from orchestrator.tools import cursor_agent

    with user_scope.acting_as(OTHER):
        root = user_workspace.root()
        cwd, err = cursor_agent._resolve_workspace(str(root / "projects" / "brand-new"))
        assert err is None and cwd == str(root / "projects" / "brand-new")
        assert (root / "projects" / "brand-new").is_dir()
        # outside the workspace is still refused, not created
        cwd, err = cursor_agent._resolve_workspace("/opt/aanya/projects/x")
        assert cwd is None and err
    # dev / owner: a missing folder stays an error (a typo, not a request)
    monkeypatch.delenv("AANYA_DEPLOYMENT", raising=False)
    cwd, err = cursor_agent._resolve_workspace(str(prod_root / "nope" / "missing"))
    assert cwd is None and err and "no such directory" in err
