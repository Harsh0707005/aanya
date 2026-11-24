"""Remote machines: the store, the SSH shell protocol, device selection, join
codes, the secure password card, and a real agent talking to a real server."""

from __future__ import annotations

import os
import socket
import subprocess
import threading
import time
import uuid

import pytest

from orchestrator import (
    device_enroll,
    device_routing,
    machines,
    origin_device,
    remote_exec,
    user_input,
    user_scope,
)
from orchestrator.device_registry import registry as device_registry
from orchestrator.tools import load_tools
from orchestrator.tools import registry as tool_registry

load_tools()
NEEDS_DB = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs DATABASE_URL")


@pytest.fixture
def as_user(monkeypatch, tmp_path):
    """A fresh user with their own machine list and a temp secret folder."""
    uid = uuid.uuid4()
    token = user_scope.set_current_user_id(uid)
    from orchestrator import credentials

    monkeypatch.setattr(credentials, "_aanya_root", lambda: tmp_path / ".aanya")
    monkeypatch.setattr(credentials, "vault_enabled", lambda: False)
    yield str(uid)
    for m in machines.all_machines():
        machines.remove(m["name"])
    device_registry.clear()
    user_scope.reset_current_user_id(token)


# ---------------------------------------------------------------- store

@NEEDS_DB
def test_machine_rows_notes_and_secret_are_per_user(as_user):
    m = machines.save("Web 1", kind="ssh", host="203.0.113.5", username="ubuntu", auth="password")
    assert m["name"] == "web-1" and m["port"] == 22
    assert machines.find("web 1")["id"] == m["id"]
    machines.put_secret(m["id"], "hunter2\nline two")
    assert machines.get_secret(m["id"]) == "hunter2\nline two"

    assert machines.add_note("web-1", "nginx config lives in /etc/nginx/sites-enabled", "path").startswith("Saved")
    machines.add_note("web-1", "nginx config lives in /etc/nginx/sites-enabled", "path")  # reinforced, not doubled
    assert len(machines.notes(m["id"])) == 1
    assert "nginx config" in machines.prompt_block()

    other = user_scope.set_current_user_id(uuid.uuid4())
    try:
        assert machines.all_machines() == []
        assert machines.find("web-1") is None
        assert machines.prompt_block() == ""
    finally:
        user_scope.reset_current_user_id(other)

    machines.remove("web-1")
    assert machines.find("web-1") is None
    assert machines.get_secret(m["id"]) is None


def test_a_note_that_is_a_live_secret_is_refused(as_user):
    if not os.environ.get("DATABASE_URL"):
        pytest.skip("needs DATABASE_URL")
    machines.save("box", kind="ssh", host="203.0.113.9", username="root")
    out = machines.add_note("box", "the root password is hunter2")
    assert out.startswith("error")


def test_other_users_may_not_ssh_into_the_server_itself(monkeypatch):
    from orchestrator import deployment

    monkeypatch.setattr(deployment, "is_production", lambda: True)
    monkeypatch.setattr(user_scope, "is_owner", lambda uid: False)
    for host in ("127.0.0.1", "localhost", "10.0.0.8", "169.254.169.254"):
        assert (machines.host_refusal(host) or "").startswith("error"), host
    assert machines.host_refusal("8.8.8.8") is None
    monkeypatch.setattr(user_scope, "is_owner", lambda uid: True)
    assert machines.host_refusal("127.0.0.1") is None


# ---------------------------------------------------------------- the shell protocol

class _LocalChannel:
    """Stands in for a paramiko channel: a local bash fed through pipes."""

    def __init__(self):
        self.proc = subprocess.Popen(["/bin/bash"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT)
        os.set_blocking(self.proc.stdout.fileno(), False)
        self.closed = False
        self._pending = b""

    def sendall(self, data):
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def recv_ready(self):
        if not self._pending:
            try:
                self._pending = self.proc.stdout.read() or b""
            except (BlockingIOError, ValueError):
                self._pending = b""
        return bool(self._pending)

    def recv(self, n):
        out, self._pending = self._pending[:n], self._pending[n:]
        return out

    def exit_status_ready(self):
        return self.proc.poll() is not None

    def close(self):
        self.closed = True
        self.proc.kill()


def _local_session():
    s = remote_exec.SshSession({"id": 1, "name": "local", "host": "x", "os": "linux"}, "tester")
    s.ensure = lambda: (setattr(s, "chan", _LocalChannel()) if s.chan is None or s.chan.closed else None)
    return s


def test_one_shell_keeps_its_directory_and_reports_exit_codes(tmp_path):
    s = _local_session()
    try:
        assert s.run(f"cd {tmp_path} && export AANYA_T=kept", 20)["exit_code"] == 0
        res = s.run("pwd; echo $AANYA_T", 20)
        assert str(tmp_path) in res["output"] and "kept" in res["output"]
        assert s.run("ls /definitely/not/here", 20)["exit_code"] != 0
        # quoting, a here-document and a syntax error cannot break the shell
        res = s.run("cat <<'X'\nit's \"fine\" $HOME\nX", 20)
        assert "it's \"fine\" $HOME" in res["output"] and res["exit_code"] == 0
        assert s.run("if then fi (", 20)["exit_code"] != 0
        assert "still" in s.run("echo still alive", 20)["output"]
    finally:
        s.close()


def test_a_long_command_keeps_running_and_can_be_read_or_stopped():
    s = _local_session()
    try:
        res = s.run("echo first; sleep 2; echo second", 0.6)
        assert res["exit_code"] is None and "first" in res["output"]
        assert s.run("echo nope", 5) == {"busy": True}
        res = s.read(10)
        assert "second" in res["output"] and res["exit_code"] == 0
        assert s.read(1) == {"idle": True}
        s.run("sleep 30", 0.3)
        s.interrupt()
        assert s.run("echo back", 10)["output"].strip() == "back"
    finally:
        s.close()


# ---------------------------------------------------------------- which device

def _register(uid, device_id, name, kind="computer", caps=("run_shell", "terminal", "fetch_file")):
    return device_registry.register(uid, device_id, 0, name, platform="darwin", transport="ws",
                                    capabilities=caps, kind=kind)


def test_device_choice_named_origin_and_servers_only_by_name(as_user, monkeypatch):
    monkeypatch.setattr(device_routing, "brain_is_remote", lambda: True)
    tool = tool_registry._REGISTRY["run_shell"]
    _register(as_user, "mac-1", "Work Mac")
    _register(as_user, "win-1", "Home PC")
    _register(as_user, "agent-7", "game-server", kind="server")

    # no name: the computer the request came from, never the server
    assert device_routing.plan_route(tool, arguments={}).device.device_id == "mac-1"
    tok = origin_device.set_current("win-1")
    try:
        assert device_routing.plan_route(tool, arguments={}).device.device_id == "win-1"
    finally:
        origin_device.reset(tok)

    # a name wins, loosely matched
    assert device_routing.plan_route(tool, arguments={"device": "game-server"}).device.device_id == "agent-7"
    assert device_routing.plan_route(tool, arguments={"device": "home pc"}).device.device_id == "win-1"

    # an unknown name is refused and lists what is connected
    route = device_routing.plan_route(tool, arguments={"device": "old laptop"})
    assert route.mode == "refuse" and "Work Mac" in route.message and "game-server" in route.message

    block = device_routing.device_prompt_block()
    assert "SEVERAL COMPUTERS" in block and "game-server" in block and "ONLY when you name one" in block

    # only a server connected: an unnamed call does not land on it
    device_registry.unregister(as_user, "mac-1")
    device_registry.unregister(as_user, "win-1")
    screen = tool_registry._REGISTRY["screen_capture"]
    route = device_routing.plan_route(screen, arguments={})
    assert route.mode == "refuse" and "game-server" in route.message


def test_a_named_machine_is_used_even_when_the_brain_is_the_persons_computer(as_user, monkeypatch):
    monkeypatch.setattr(device_routing, "brain_is_remote", lambda: False)
    tool = tool_registry._REGISTRY["run_shell"]
    assert device_routing.plan_route(tool, arguments={}).mode == "local"
    _register(as_user, "agent-3", "build-box", kind="server")
    assert device_routing.plan_route(tool, arguments={"device": "build-box"}).mode == "device"
    assert device_routing.plan_route(tool, arguments={}).mode == "local"


def test_every_device_tool_takes_a_device_and_the_handler_never_sees_it(as_user, monkeypatch):
    schema = tool_registry._REGISTRY["fetch_from_device"].schema()
    assert "device" in schema["parameters"]["properties"]
    assert "device" not in tool_registry._REGISTRY["web_search"].schema()["parameters"]["properties"]

    seen = {}
    monkeypatch.setattr(device_routing, "brain_is_remote", lambda: True)
    monkeypatch.setattr(device_routing, "execute_on_device",
                        lambda tool, args, device, user_id=None: seen.update(args=args, dev=device.name) or "ran")
    _register(as_user, "agent-9", "db-box", kind="server")
    out = tool_registry.execute("run_shell", {"command": "uptime", "device": "db-box"})
    assert out == "ran" and seen == {"args": {"command": "uptime"}, "dev": "db-box"}


# ---------------------------------------------------------------- join codes

@NEEDS_DB
def test_join_code_is_single_use_and_its_key_can_be_revoked():
    owner = str(uuid.uuid4())
    minted = device_enroll.mint(owner, "web-9")
    assert minted["code"].startswith("AJ-")
    got = device_enroll.redeem(minted["code"].lower(), platform="linux", host_id="i-abc")
    assert got["owner"] == owner and got["device_id"] == f"agent-{got['id']}"
    assert device_enroll.redeem(minted["code"]) is None  # spent
    assert device_enroll.redeem("AJ-AAAAA-BBBBB-CCCCC") is None

    assert device_enroll.resolve(got["token"])["name"] == "web-9"
    assert device_enroll.resolve(got["token"], host_id="i-abc")["restored"] is False
    assert device_enroll.resolve(got["token"], host_id="i-other")["restored"] is True
    assert device_enroll.resolve("adev_wrong") is None
    assert device_enroll.resolve("some-session-token") is None

    assert device_enroll.revoke(owner, "web-9") == 1
    assert device_enroll.resolve(got["token"]) is None


# ---------------------------------------------------------------- the password card

@NEEDS_DB
def test_a_password_typed_on_the_card_is_stored_and_never_kept_with_the_question(as_user):
    m = machines.save("vault-box", kind="ssh", host="203.0.113.7", username="root")
    payload = user_input.normalize("What is the password?", kind="choice",
                                   secret={"store": f"machine:{m['id']}"})
    assert payload["kind"] == "text"
    row = user_input.create(payload, conversation_id="c-secret", task_id=None, source=None, waiting=False)
    shown = user_input.public_row(row)
    assert shown["secret"] == {"multiline": False} and "machine:" not in str(shown)

    res = user_input.answer(row["id"], text="s3cret-pw")
    assert "s3cret-pw" not in str(res) and res["message"].startswith("(saved securely)")
    assert machines.get_secret(m["id"]) == "s3cret-pw"
    assert "s3cret-pw" not in str(user_input.get(row["id"]))


# ---------------------------------------------------------------- a real agent against a real server

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@NEEDS_DB
def test_agent_joins_and_runs_commands_keeps_a_shell_and_moves_files(as_user, monkeypatch, tmp_path):
    import uvicorn

    from orchestrator import server
    from orchestrator.agent import aanya_agent
    from orchestrator.tools.machines import _machines
    from orchestrator.tools.remote_shell import _remote_shell

    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("AANYA_PUBLIC_URL", base)
    srv = uvicorn.Server(uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=srv.run, daemon=True).start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    assert srv.started

    agent_dir = tmp_path / "agent"
    monkeypatch.setenv("AANYA_AGENT_DIR", str(agent_dir))
    monkeypatch.setattr(aanya_agent, "host_id", lambda: "host-one")
    try:
        script = _machines("agent_script", name="build box", os="linux")
        code = script.split("install.sh | sh -s -- ")[1].split()[0]
        assert "user_data" in script and code.startswith("AJ-")
        assert "waiting for its agent" in _machines("list")

        assert aanya_agent.join(base, code, "build-box") == 0
        cfg = aanya_agent.load_config()
        assert cfg["token"].startswith("adev_")
        assert aanya_agent.join(base, code, "again") == 1  # the code is spent

        agent = aanya_agent.Agent(cfg)
        threading.Thread(target=agent.run_forever, daemon=True).start()
        for _ in range(100):
            if device_registry.list_live(as_user):
                break
            time.sleep(0.05)
        (dev,) = device_registry.list_live(as_user)
        assert dev.kind == "server" and dev.name == "build-box" and "shell_session" in dev.capabilities
        assert "connected" in _machines("list")

        # a one-off command, routed by name (the brain here is this Mac)
        out = tool_registry.execute("run_shell", {"command": "echo from-agent", "device": "build-box"})
        assert "from-agent" in out and "[ran on build-box (server" in out

        # one kept-open shell
        work = tmp_path / "work"
        work.mkdir()
        assert "new shell" in _remote_shell("build-box", "run", f"cd {work} && X=7")
        out = _remote_shell("build-box", "run", "pwd; echo x=$X; exit_me() { return 3; }; exit_me")
        assert str(work) in out and "x=7" in out and "[exit code 3]" in out
        out = _remote_shell("build-box", "run", "echo a; sleep 2; echo b", timeout_seconds=5)
        assert "a" in out and "b" in out

        # files both ways, in pieces
        from orchestrator import user_workspace

        monkeypatch.setattr(user_workspace, "subdir", lambda name, user_id=None: tmp_path)
        monkeypatch.setattr(user_workspace, "confine", lambda p, **k: (__import__("pathlib").Path(p), None))
        big = work / "big.bin"
        big.write_bytes(os.urandom(5 * 1024 * 1024 + 123))
        out = tool_registry.execute("fetch_from_device", {"path": str(big), "device": "build-box"})
        assert "Fetched big.bin" in out, out
        assert (tmp_path / "big.bin").read_bytes() == big.read_bytes()
        src = tmp_path / "note.txt"
        src.write_text("hello machine")
        out = _remote_shell("build-box", "put", local_path=str(src), remote_path=str(work))
        assert "Copied note.txt" in out and (work / "note.txt").read_text() == "hello machine"

        # a copy restored from a snapshot connects as its own machine
        monkeypatch.setattr(aanya_agent, "host_id", lambda: "host-two-restored")
        threading.Thread(target=aanya_agent.Agent(cfg).run_forever, daemon=True).start()
        for _ in range(100):
            if len(device_registry.list_live(as_user)) == 2:
                break
            time.sleep(0.05)
        names = sorted(d.name for d in device_registry.list_live(as_user))
        assert names == ["build-box", "build-box-restored"]

        # removing the machine kills its key
        assert "Forgot" in _machines("remove", name="build-box")
        assert device_enroll.resolve(cfg["token"]) is None
    finally:
        srv.should_exit = True


# ---------------------------------------------------------------- real SSH

@pytest.fixture
def sshd(tmp_path):
    """A throwaway OpenSSH server for this user on a spare port, with its own
    host key and authorized key. Nothing of the user's SSH setup is touched."""
    import getpass
    import shutil

    binary = shutil.which("sshd") or "/usr/sbin/sshd"
    if not os.path.exists(binary) or not shutil.which("ssh-keygen"):
        pytest.skip("no sshd here")
    host_key, user_key = tmp_path / "host_key", tmp_path / "user_key"
    for k in (host_key, user_key):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(k)], check=True)
    auth = tmp_path / "authorized_keys"
    auth.write_text((tmp_path / "user_key.pub").read_text())
    os.chmod(auth, 0o600)
    port = _free_port()
    cfg = tmp_path / "sshd_config"
    cfg.write_text(
        f"Port {port}\nListenAddress 127.0.0.1\nHostKey {host_key}\nAuthorizedKeysFile {auth}\n"
        f"PidFile {tmp_path / 'sshd.pid'}\nUsePAM no\nStrictModes no\nPasswordAuthentication no\n"
        "Subsystem sftp internal-sftp\n"
    )
    proc = subprocess.Popen([binary, "-D", "-e", "-f", str(cfg)], stderr=subprocess.PIPE)
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.skip("sshd would not start: " + proc.stderr.read().decode()[:200])
    yield {"port": port, "user": getpass.getuser(), "key": user_key.read_text(), "host_key": host_key, "dir": tmp_path}
    proc.kill()


@NEEDS_DB
def test_ssh_machine_connects_with_a_saved_key_keeps_its_shell_and_copies_files(as_user, sshd, monkeypatch, tmp_path):
    from orchestrator import user_workspace
    from orchestrator.tools.machines import _machines
    from orchestrator.tools.remote_shell import _remote_shell

    key_file = tmp_path / "id_test"
    key_file.write_text(sshd["key"])
    monkeypatch.setattr(user_workspace, "confine", lambda p, **k: (__import__("pathlib").Path(p), None))
    monkeypatch.setattr(user_workspace, "subdir", lambda name, user_id=None: tmp_path)

    out = _machines("add", name="local ssh", host="127.0.0.1", port=sshd["port"], username=sshd["user"],
                    key_file=str(key_file))
    assert "Saved 'local-ssh'" in out
    assert sshd["key"].strip() not in out

    out = _remote_shell("local-ssh", "run", f"cd {tmp_path} && echo marker-$((6*7))")
    assert "marker-42" in out and "new shell" in out
    assert str(tmp_path) in _remote_shell("local-ssh", "run", "pwd")  # same shell, same directory
    m = machines.find("local-ssh")
    assert m["host_key"].startswith("ssh-ed25519 ") and m["os"] in ("macos", "linux")

    src = tmp_path / "up.txt"
    src.write_text("to the machine")
    target = tmp_path / "landed.txt"
    assert "Copied up.txt" in _remote_shell("local-ssh", "put", local_path=str(src), remote_path=str(target))
    assert target.read_text() == "to the machine"
    out = _remote_shell("local-ssh", "get", remote_path=str(target), local_path=str(tmp_path / "back.txt"))
    assert "Copied" in out and (tmp_path / "back.txt").read_text() == "to the machine"

    # a different host key later is refused until the person confirms a rebuild
    remote_exec.drop(m["id"])
    machines.save("local-ssh", kind="ssh", host_key="ssh-ed25519 AAAAsomethingelse")
    out = _remote_shell("local-ssh", "run", "echo should-not-run")
    assert out.startswith("error") and "different host key" in out and "should-not-run" not in out
    assert "Updated" in _machines("update", name="local-ssh", reset_host_key=True)
    assert "ok-again" in _remote_shell("local-ssh", "run", "echo ok-again")

    # a wrong key is reported without leaking anything
    remote_exec.drop(m["id"])
    other = tmp_path / "other_key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(other)], check=True)
    machines.put_secret(m["id"], other.read_text())
    out = _remote_shell("local-ssh", "run", "echo nope")
    assert out.startswith("error") and "refused the saved key" in out
