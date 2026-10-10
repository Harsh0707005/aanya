"""deploy/switch_to_production.sh, run end to end against a fake box.

Every external command (pg_dump, pg_restore, systemctl, curl, sudo, stat, pip)
is a stub on PATH, so this exercises the script's own logic: the backup check
gate, the .env edits (idempotent, vault key generated once and never printed),
the backfill step and the /health assertion.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "deploy" / "switch_to_production.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _stub(bindir: Path, name: str, body: str) -> None:
    p = bindir / name
    p.write_text("#!/usr/bin/env bash\n" + body + "\n")
    p.chmod(0o755)


@pytest.fixture
def box(tmp_path):
    app = tmp_path / "opt_aanya"
    (app / ".venv" / "bin").mkdir(parents=True)
    # A wrapper, not a symlink: a symlinked venv interpreter loses its venv.
    _stub(app / ".venv" / "bin", "python", f'exec "{sys.executable}" "$@"')
    _stub(app / ".venv" / "bin", "pip", 'echo "pip $*" >> "$STUB_LOG"')
    (app / ".env").write_text(
        "DATABASE_URL=postgresql://localhost:5432/agent_test\n"
        "AANYA_API_TOKEN=secret-token\n"
        "AANYA_DEPLOYMENT=dev\n"
    )
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "stub.log"
    _stub(bindir, "pg_dump", 'for a in "$@"; do case $a in --file=*) echo dump > "${a#--file=}";; esac; done; echo "pg_dump" >> "$STUB_LOG"')
    _stub(bindir, "pg_restore", 'printf "%s\\n" "1; 1259 1 TABLE public exchanges aanya" "2; 1259 2 TABLE public users aanya" "3; 1259 3 TABLE public sessions aanya"')
    _stub(bindir, "systemctl", 'echo "systemctl $*" >> "$STUB_LOG"')
    _stub(bindir, "curl", 'echo "{\\"status\\":\\"ok\\",\\"deployment\\":\\"${FAKE_HEALTH_MODE:-production}\\"}"')
    _stub(bindir, "sudo", 'while [ "$1" = "-u" ] || [ "$1" = "-H" ]; do if [ "$1" = "-u" ]; then shift 2; else shift; fi; done; exec "$@"')
    _stub(bindir, "stat", 'id -un')
    _stub(bindir, "sleep", ':')
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "STUB_LOG": str(log),
        "AANYA_SWITCH_ALLOW_NONROOT": "1",
        "PYTHONPATH": str(REPO),
        "HOME": str(home),
        "DATABASE_URL": "postgresql://localhost:5432/agent_test",
    }
    return app, env, log, tmp_path


def _run(box, *args, extra_env=None):
    app, env, _log, tmp = box
    if extra_env:
        env = {**env, **extra_env}
    return subprocess.run(
        ["bash", str(SCRIPT), "--app-dir", str(app), "--backup-dir", str(tmp / "backups"), *args],
        env=env, capture_output=True, text=True, timeout=180,
    )


def _env(app: Path) -> dict:
    from dotenv import dotenv_values

    return dotenv_values(app / ".env")


def test_requires_owner_emails(box):
    r = _run(box)
    assert r.returncode != 0
    assert "--owner-emails is required" in r.stderr


def test_full_switch_is_idempotent_and_never_prints_the_vault_key(box):
    app, _env_vars, log, tmp = box
    r = _run(box, "--owner-emails", "Owner@Example.com")
    assert r.returncode == 0, r.stdout + r.stderr
    values = _env(app)
    assert values["AANYA_DEPLOYMENT"] == "production"
    assert values["AANYA_OWNER_EMAILS"] == "owner@example.com"
    key = values["AANYA_VAULT_KEY"]
    assert key and key not in r.stdout and key not in r.stderr
    from cryptography.fernet import Fernet

    Fernet(key.encode())  # a real Fernet key
    assert values["AANYA_API_TOKEN"] == "secret-token"  # untouched
    dumps = list((tmp / "backups").glob("agent_*.dump"))
    assert len(dumps) == 1
    stub_log = log.read_text()
    assert "pip install" in stub_log and "systemctl restart aanya-server" in stub_log
    assert "deployment=production" in r.stdout

    # Second run: same vault key, still one key line, owner list replaced.
    r2 = _run(box, "--owner-emails", "a@x.com,b@y.com")
    assert r2.returncode == 0, r2.stdout + r2.stderr
    values2 = _env(app)
    assert values2["AANYA_VAULT_KEY"] == key
    assert values2["AANYA_OWNER_EMAILS"] == "a@x.com,b@y.com"
    text = (app / ".env").read_text()
    assert text.count("AANYA_VAULT_KEY=") == 1 and text.count("AANYA_DEPLOYMENT=") == 1


def test_fails_when_health_does_not_report_production(box):
    r = _run(box, "--owner-emails", "o@x.com", extra_env={"FAKE_HEALTH_MODE": "dev"})
    assert r.returncode != 0
    assert '"deployment":"production"' in r.stderr


def test_stops_when_the_backup_does_not_list(box):
    app, env, _log, tmp = box
    bindir = Path(env["PATH"].split(":", 1)[0])
    _stub(bindir, "pg_restore", "exit 0")
    r = _run(box, "--owner-emails", "o@x.com")
    assert r.returncode != 0
    assert "not continuing" in r.stderr
    assert _env(app)["AANYA_DEPLOYMENT"] == "dev"  # nothing changed after a bad backup
