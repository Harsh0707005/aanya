"""Pin deploy/setup.sh + aanya-server.service wiring for coding-agent CLIs.

Live Ubuntu installs aren't runnable in this suite, so these tests assert the
script and unit file actually contain the idempotent install / env / PATH
contracts — the same shape used by other deploy steering tests.
"""

from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_SETUP = (_ROOT / "deploy" / "setup.sh").read_text()
_SERVICE = (_ROOT / "deploy" / "aanya-server.service").read_text()


def test_setup_installs_nodejs_22_when_missing_or_old():
    assert "deb.nodesource.com/setup_22.x" in _SETUP
    assert "ensure_nodejs" in _SETUP
    assert "node_major_version" in _SETUP
    # Threshold is >= 20 (install Node 22 when absent or older).
    assert '[[ "$major" -ge 20 ]]' in _SETUP


def test_setup_installs_claude_code_idempotently():
    assert "ensure_claude_code" in _SETUP
    assert "https://claude.ai/install.sh" in _SETUP
    assert "npm install -g @anthropic-ai/claude-code" in _SETUP
    assert "already installed" in _SETUP
    assert "/usr/local/bin/claude" in _SETUP


def test_setup_installs_cursor_cli_and_links_all_names():
    assert "ensure_cursor_cli" in _SETUP
    assert "https://cursor.com/install" in _SETUP
    assert "link_agent_bins" in _SETUP
    # All three names the tools / humans may look up.
    assert 'link_agent_bins "$bin" cursor-agent agent cursor' in _SETUP
    assert "/usr/local/bin/cursor-agent" in _SETUP
    assert "/home/$APP_USER/.local/bin" in _SETUP


def test_cursor_api_key_is_in_known_keys_and_written_to_env():
    assert "CURSOR_API_KEY" in _SETUP
    # Inside the KNOWN_KEYS array (not just a stray mention in a comment).
    known_block = _SETUP.split("KNOWN_KEYS=(", 1)[1].split(")", 1)[0]
    assert "CURSOR_API_KEY" in known_block
    assert 'echo "CURSOR_API_KEY=${ENV_VALUES[CURSOR_API_KEY]}"' in _SETUP


def test_systemd_unit_puts_agent_bins_on_path():
    assert "Environment=PATH=" in _SERVICE
    assert "/home/__USER__/.local/bin" in _SERVICE
    assert "/usr/local/bin" in _SERVICE


def test_setup_rewrites_service_unit_from_template():
    # Still installs the unit via the template (PATH substitution for __USER__).
    assert "deploy/aanya-server.service" in _SETUP
    assert 's/__USER__/$APP_USER/g' in _SETUP
