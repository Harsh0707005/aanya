"""Per-user credentials and environment isolation (orchestrator/credentials.py).

Real Postgres (the scratch DB — set DATABASE_URL), fake credential values only,
two throwaway users. Every test that installs the isolation uninstalls it.
"""
from __future__ import annotations

import concurrent.futures
import contextvars
import os
import stat
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from orchestrator import connectors, credentials, deployment, user_scope

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL not set")

OWNER_SECRET = "owner-google-secret-0123456789"
OWNER_AWS = "AKIA-OWNER-FAKE-0123456789"
PLATFORM_KEY = "sk-platform-fake-llm-key-0123"
MASTER = "master-api-token-fake-0123456789"


@pytest.fixture
def users():
    a, b = uuid.uuid4(), uuid.uuid4()
    yield a, b
    conn = credentials._connect()
    if conn is not None:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM user_credentials WHERE user_id = ANY(%s)", ([a, b],))
        conn.commit()
        conn.close()
    credentials._invalidate()


@pytest.fixture
def prod(monkeypatch, tmp_path):
    """Production mode with a vault key, a temp HOME, and the owner's secrets in
    the REAL environment — isolation not yet installed."""
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    monkeypatch.setenv("AANYA_VAULT_KEY", credentials.generate_key())
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GOOGLE_REFRESH_TOKEN", OWNER_SECRET)
    monkeypatch.setenv("AWS_PERSONAL_ACCESS_KEY_ID", OWNER_AWS)
    monkeypatch.setenv("ANTHROPIC_API_KEY", PLATFORM_KEY)
    monkeypatch.setenv("AANYA_API_TOKEN", MASTER)
    for leaked in ("TRELLO_API_KEY", "TRELLO_API_TOKEN", "OUTLOOK_WORK_CLIENT_ID"):  # other tests may leak these
        monkeypatch.delenv(leaked, raising=False)
    credentials._invalidate()
    yield
    credentials.uninstall_isolation()
    credentials._invalidate()


@pytest.fixture
def isolated(prod):
    assert credentials.install_isolation() is True
    return None


# ------------------------------------------------------------ classification
@pytest.mark.parametrize("name,kind", [
    ("GOOGLE_REFRESH_TOKEN", "integration"), ("GOOGLE_API_TOKEN", "integration"),
    ("TRELLO_API_KEY", "integration"), ("AWS_PERSONAL_ACCESS_KEY_ID", "integration"),
    ("AWS_ACCESS_KEY_ID", "integration"), ("OUTLOOK_ZENTRA_CLIENT_SECRET", "integration"),
    ("NOTION_DEFAULT_TOKEN", "integration"), ("GITHUB_DEFAULT_TOKEN", "integration"),
    ("ZERODHA_AANYA_API_SECRET", "integration"), ("RENDER_DEFAULT_API_KEY", "integration"),
    ("HIBP_API_KEY", "integration"), ("IMAGE_HARVEST_FLICKR_API_KEY", "integration"),
    ("SOME_NEW_SERVICE_API_KEY", "integration"),          # unknown but secret-shaped: fail closed
    ("ANTHROPIC_API_KEY", "platform"), ("OPENAI_API_KEY", "platform"),
    ("DEEPSEEK_API_KEY", "platform"), ("GEMINI_API_KEY", "platform"),
    ("SERP_API_KEY", "platform"), ("SERPAPI_API_KEY", "platform"), ("DATABASE_URL", "platform"),
    ("AANYA_API_TOKEN", "platform"), ("GITHUB_WEBHOOK_SECRET", "platform"),
    ("AWS_REGION", "platform"), ("PICOVOICE_ACCESS_KEY", "platform"),
    ("PATH", "plain"), ("HOME", "plain"), ("LANG", "plain"),
])
def test_classification_table(name, kind):
    assert credentials.classify(name) == kind


def test_vault_key_is_never_visible_to_non_owners():
    assert credentials.classify("AANYA_VAULT_KEY") == credentials.INTEGRATION


def test_every_connector_catalog_name_is_classified_deliberately():
    """A new connector field must not silently fall through: each is either a
    masked integration credential, a platform name, or plainly non-secret."""
    for spec in connectors._catalog():
        for f in spec.fields:
            kind = credentials.classify(f.env)
            if f.kind == "secret":
                assert kind in (credentials.INTEGRATION, credentials.PLATFORM), (spec.id, f.env)
            assert kind in (credentials.INTEGRATION, credentials.PLATFORM, credentials.PLAIN)
    # per-account patterns are covered whatever the account is called
    for n in ("OUTLOOK_WORK_TENANT_ID", "AWS_STAGING_SECRET_ACCESS_KEY", "GITHUB_ACME_TOKEN",
              "NOTION_TEAM_TOKEN", "ZERODHA_ME_API_KEY", "GODADDY_MAIN_API_SECRET"):
        assert credentials.classify(n) == credentials.INTEGRATION, n


# ------------------------------------------------------------ the vault
def test_vault_roundtrip_encrypted_at_rest(prod, users):
    a, _ = users
    credentials.set("TRELLO_API_KEY", "trello-key-value-fake-1234", user_id=a)
    assert credentials.get("TRELLO_API_KEY", user_id=a) == "trello-key-value-fake-1234"
    assert credentials.names(user_id=a) == ["TRELLO_API_KEY"]
    conn = credentials._connect()
    with conn.cursor() as cur:
        cur.execute("SELECT value_enc FROM user_credentials WHERE user_id = %s", (a,))
        blob = bytes(cur.fetchone()[0])
    conn.close()
    assert b"trello-key-value-fake-1234" not in blob and b"TRELLO" not in blob


def test_vault_wrong_key_and_missing_key_fail_closed(prod, users, monkeypatch):
    a, _ = users
    credentials.set("TRELLO_API_KEY", "trello-key-value-fake-1234", user_id=a)
    credentials._invalidate()
    monkeypatch.setenv("AANYA_VAULT_KEY", credentials.generate_key())  # a different key
    assert credentials.get("TRELLO_API_KEY", user_id=a) is None
    monkeypatch.delenv("AANYA_VAULT_KEY")
    credentials._invalidate()
    assert credentials.get("TRELLO_API_KEY", user_id=a) is None
    with pytest.raises(credentials.VaultError):
        credentials.set("TRELLO_API_KEY", "x" * 16, user_id=a)


def test_a_ciphertext_moved_between_users_does_not_decrypt(prod, users):
    a, b = users
    credentials.set("TRELLO_API_KEY", "a-secret-value-fake-1234", user_id=a)
    credentials.set("TRELLO_API_KEY", "b-secret-value-fake-1234", user_id=b)
    conn = credentials._connect()
    with conn.cursor() as cur:  # swap A's blob into B's row (a DB-level attacker)
        cur.execute("SELECT value_enc FROM user_credentials WHERE user_id = %s", (a,))
        blob = cur.fetchone()[0]
        cur.execute("UPDATE user_credentials SET value_enc = %s WHERE user_id = %s", (blob, b))
    conn.commit()
    conn.close()
    credentials._invalidate()
    assert credentials.get("TRELLO_API_KEY", user_id=b) is None
    assert credentials.get("TRELLO_API_KEY", user_id=a) == "a-secret-value-fake-1234"


def test_platform_names_cannot_be_stored_per_user(prod, users):
    a, _ = users
    with pytest.raises(credentials.VaultError):
        credentials.set("ANTHROPIC_API_KEY", "x" * 20, user_id=a)
    with pytest.raises(credentials.VaultError):
        credentials.set("not a name", "x" * 20, user_id=a)


def test_rotate_key_reencrypts(prod, users, monkeypatch):
    a, _ = users
    old = os.environ["AANYA_VAULT_KEY"]
    credentials.set("TRELLO_API_KEY", "rotate-me-value-fake-123", user_id=a)
    new = credentials.generate_key()
    assert credentials.rotate_key(old, new) >= 1
    monkeypatch.setenv("AANYA_VAULT_KEY", new)
    credentials._invalidate()
    assert credentials.get("TRELLO_API_KEY", user_id=a) == "rotate-me-value-fake-123"


# ------------------------------------------------------------ environment isolation
def test_owner_and_unbound_contexts_see_the_real_environment(isolated):
    assert os.environ.get("GOOGLE_REFRESH_TOKEN") == OWNER_SECRET           # nothing bound
    assert os.getenv("AWS_PERSONAL_ACCESS_KEY_ID") == OWNER_AWS
    with user_scope.acting_as(user_scope.OWNER_USER_ID):
        assert os.environ["GOOGLE_REFRESH_TOKEN"] == OWNER_SECRET
        assert "GOOGLE_REFRESH_TOKEN" in os.environ


def test_other_users_never_see_the_owners_integration_secrets(isolated, users):
    a, b = users
    with user_scope.acting_as(a):
        assert os.environ.get("GOOGLE_REFRESH_TOKEN") is None
        assert os.getenv("AWS_PERSONAL_ACCESS_KEY_ID") is None
        assert "GOOGLE_REFRESH_TOKEN" not in os.environ
        with pytest.raises(KeyError):
            os.environ["GOOGLE_REFRESH_TOKEN"]
        assert OWNER_SECRET not in os.environ.copy().values()
        assert OWNER_SECRET not in dict(os.environ).values()
        assert OWNER_SECRET not in list(os.environ.values())
        assert "GOOGLE_REFRESH_TOKEN" not in list(os.environ)
        assert OWNER_SECRET not in repr(os.environ)
        # case-insensitive scans (connectors._env_value) see nothing either
        assert connectors._env_value("GOOGLE_REFRESH_TOKEN") == ""
    with user_scope.acting_as(b):
        assert os.environ.get("GOOGLE_REFRESH_TOKEN") is None


def test_platform_and_plain_names_are_never_masked(isolated, users):
    a, _ = users
    with user_scope.acting_as(a):
        assert os.environ["ANTHROPIC_API_KEY"] == PLATFORM_KEY
        assert os.environ["DATABASE_URL"] == os.environ.get("DATABASE_URL")
        assert os.environ.get("PATH")
        assert os.environ["AANYA_API_TOKEN"] == MASTER  # server code needs it; children are stripped (below)


def test_each_user_sees_only_their_own_vault_value(isolated, users):
    a, b = users
    credentials.set("GOOGLE_REFRESH_TOKEN", "a-google-secret-fake-123", user_id=a)
    credentials.set("OUTLOOK_WORK_CLIENT_ID", "a-outlook-id-fake-12345", user_id=a)
    with user_scope.acting_as(a):
        assert os.environ.get("GOOGLE_REFRESH_TOKEN") == "a-google-secret-fake-123"
        assert os.getenv("OUTLOOK_WORK_CLIENT_ID") == "a-outlook-id-fake-12345"  # per-account pattern
        assert "GOOGLE_REFRESH_TOKEN" in os.environ
        assert os.environ.get("AWS_PERSONAL_ACCESS_KEY_ID") is None
    with user_scope.acting_as(b):
        assert os.environ.get("GOOGLE_REFRESH_TOKEN") is None
    assert os.environ.get("GOOGLE_REFRESH_TOKEN") == OWNER_SECRET  # owner unchanged


def test_a_non_owner_write_never_reaches_the_shared_environment(isolated, users):
    a, b = users
    with user_scope.acting_as(a):
        os.environ["TRELLO_API_KEY"] = "a-session-only-fake-12345"
        assert os.environ["TRELLO_API_KEY"] == "a-session-only-fake-12345"
    with user_scope.acting_as(b):
        assert os.environ.get("TRELLO_API_KEY") is None
    assert os.environ.get("TRELLO_API_KEY") is None  # not the owner's either


def test_identity_follows_work_into_pool_threads(isolated, users):
    a, b = users
    credentials.set("GOOGLE_REFRESH_TOKEN", "a-google-secret-fake-123", user_id=a)

    def read():
        return os.environ.get("GOOGLE_REFRESH_TOKEN")

    with user_scope.acting_as(a):
        ctx = contextvars.copy_context()
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            explicit = pool.submit(ctx.run, read).result()   # core._run_parallel's way
            implicit = pool.submit(read).result()            # the patched submit
    assert explicit == implicit == "a-google-secret-fake-123"
    with user_scope.acting_as(b), concurrent.futures.ThreadPoolExecutor(1) as pool:
        assert pool.submit(read).result() is None
    with concurrent.futures.ThreadPoolExecutor(1) as pool:   # no user bound -> owner
        assert pool.submit(read).result() == OWNER_SECRET


_CHILD = (
    "import os;"
    "print(os.environ.get('GOOGLE_REFRESH_TOKEN'), os.environ.get('AWS_PERSONAL_ACCESS_KEY_ID'),"
    " os.environ.get('AANYA_API_TOKEN'), os.environ.get('ANTHROPIC_API_KEY'))"
)


def test_child_processes_inherit_the_callers_view_not_the_owners(isolated, users):
    a, _ = users
    credentials.set("GOOGLE_REFRESH_TOKEN", "a-google-secret-fake-123", user_id=a)
    with user_scope.acting_as(a):
        out = subprocess.run([sys.executable, "-c", _CHILD], capture_output=True, text=True).stdout.split()
        explicit = subprocess.run(  # an explicit env=os.environ.copy() is the masked view too
            [sys.executable, "-c", _CHILD], capture_output=True, text=True, env=os.environ.copy()
        ).stdout.split()
    assert out[0] == "a-google-secret-fake-123"            # their own vault value
    assert out[1] == "None"                                # the owner's AWS key: absent
    assert out[2] == "None"                                # the server master token: stripped
    assert out[3] == PLATFORM_KEY                          # platform keys flow through
    assert explicit[:2] == ["a-google-secret-fake-123", "None"]
    owner = subprocess.run([sys.executable, "-c", _CHILD], capture_output=True, text=True).stdout.split()
    assert owner == [OWNER_SECRET, OWNER_AWS, MASTER, PLATFORM_KEY]  # owner: unchanged


def test_the_raw_backing_store_is_not_exposed(isolated, users):
    a, _ = users
    with user_scope.acting_as(a):
        with pytest.raises(AttributeError):
            os.environ.data
        with pytest.raises(AttributeError):
            os.environ._data


def test_environ_for_builds_an_explicit_view(isolated, users):
    a, _ = users
    credentials.set("TRELLO_API_KEY", "a-trello-key-fake-12345", user_id=a)
    view = credentials.environ_for(a)
    assert view["TRELLO_API_KEY"] == "a-trello-key-fake-12345"
    assert "GOOGLE_REFRESH_TOKEN" not in view and view["ANTHROPIC_API_KEY"] == PLATFORM_KEY
    assert credentials.environ_for(user_scope.OWNER_USER_ID)["GOOGLE_REFRESH_TOKEN"] == OWNER_SECRET


# ------------------------------------------------------------ per-user files and caches
def test_user_data_dir_paths(prod, users, tmp_path):
    a, b = users
    owner = credentials.user_data_dir("google_tokens", user_scope.OWNER_USER_ID)
    assert owner == tmp_path / ".aanya" / "google_tokens"          # unchanged path
    da, db_ = credentials.user_data_dir("google_tokens", a), credentials.user_data_dir("google_tokens", b)
    assert da == tmp_path / ".aanya" / "users" / str(a) / "google_tokens" and da != db_
    assert stat.S_IMODE(os.stat(da.parent).st_mode) == 0o700
    assert credentials.user_data_dir("", a) == tmp_path / ".aanya" / "users" / str(a)


def test_userdatadir_resolves_per_caller_and_acts_like_a_path(prod, users, tmp_path):
    a, _ = users
    d = credentials.UserDataDir("notion_tokens")
    assert d == d and d.name == "notion_tokens"
    with user_scope.acting_as(user_scope.OWNER_USER_ID):
        assert Path(d) == tmp_path / ".aanya" / "notion_tokens"
    with user_scope.acting_as(a):
        target = d / "x.json"
        assert target == tmp_path / ".aanya" / "users" / str(a) / "notion_tokens" / "x.json"
        d.mkdir(parents=True, exist_ok=True)
        target.write_text("{}")
        assert [p.name for p in d.glob("*.json")] == ["x.json"] and d.is_dir()
    with user_scope.acting_as(user_scope.OWNER_USER_ID):
        assert not (tmp_path / ".aanya" / "notion_tokens" / "x.json").exists()


def test_oauth_tools_use_per_user_token_dirs_and_caches(prod, users, tmp_path):
    from orchestrator.tools import google_integration, notion_integration, outlook_integration

    a, b = users
    for mod in (google_integration, outlook_integration, notion_integration):
        assert isinstance(mod._token_cache, credentials.UserScopedCache), mod.__name__
        assert isinstance(mod._TOKEN_DIR, credentials.UserDataDir), mod.__name__
        with user_scope.acting_as(a):
            pa = str(mod._TOKEN_DIR)
        with user_scope.acting_as(b):
            pb = str(mod._TOKEN_DIR)
        assert pa != pb and str(a) in pa and str(b) in pb


def test_token_cache_is_private_per_user(prod, users):
    """The coordinator's case: two users naming an account the same thing must
    not be served each other's cached access token."""
    from orchestrator.tools import google_integration as g

    a, b = users
    g._token_cache.clear()
    with user_scope.acting_as(a):
        g._token_cache["x"] = {"access_token": "token-of-A"}
        assert g._token_cache["x"]["access_token"] == "token-of-A"
        assert list(g._token_cache.keys()) == ["x"]
    with user_scope.acting_as(b):
        assert "x" not in g._token_cache
        assert g._token_cache.get("x") is None
        assert list(g._token_cache.keys()) == []
        g._token_cache["x"] = {"access_token": "token-of-B"}
    with user_scope.acting_as(a):
        assert g._token_cache["x"]["access_token"] == "token-of-A"
        g._token_cache.pop("x", None)
        assert "x" not in g._token_cache
    with user_scope.acting_as(b):
        assert g._token_cache["x"]["access_token"] == "token-of-B"
    with user_scope.acting_as(user_scope.OWNER_USER_ID):
        assert "x" not in g._token_cache                     # the owner's keyspace is separate too
    g._token_cache.clear()


def test_every_credential_cache_in_the_oauth_tools_and_openverse_is_user_scoped():
    from orchestrator.image_harvest import sources
    assert isinstance(sources._OPENVERSE_TOKEN_CACHE, credentials.UserScopedCache)


# ------------------------------------------------------------ connectors
def _env_file(monkeypatch, tmp_path):
    f = tmp_path / ".env"
    f.write_text("GOOGLE_REFRESH_TOKEN=owner-keeps-this\n")
    monkeypatch.setenv("AANYA_CONNECTORS_ENV_FILE", str(f))
    return f


def test_non_owner_connect_goes_to_the_vault_not_env_or_process(isolated, users, monkeypatch, tmp_path):
    a, b = users
    env_file = _env_file(monkeypatch, tmp_path)
    before = env_file.read_text()
    with user_scope.acting_as(a):
        res = connectors.set_credentials("trello", {"TRELLO_API_KEY": "a-trello-key-fake-12345",
                                                    "TRELLO_API_TOKEN": "a-trello-token-fake-12345"})
        assert res["ok"] and sorted(res["set"]) == ["TRELLO_API_KEY", "TRELLO_API_TOKEN"]
        assert "a-trello-key-fake-12345" not in repr(res)             # values never echoed
        assert connectors._is_set("TRELLO_API_KEY")
    assert env_file.read_text() == before                              # the server .env untouched
    assert os.environ.get("TRELLO_API_KEY") is None                    # the shared env untouched
    with user_scope.acting_as(b):
        assert not connectors._is_set("TRELLO_API_KEY")                # B sees "disconnected"
    assert credentials.get("TRELLO_API_KEY", user_id=a) == "a-trello-key-fake-12345"


def test_non_owner_cannot_set_platform_credentials_or_use_a_missing_vault(prod, users, monkeypatch, tmp_path):
    a, _ = users
    _env_file(monkeypatch, tmp_path)
    credentials.install_isolation()
    with user_scope.acting_as(a):
        # The platform's model keys are not a connector at all any more (404),
        # and the vault itself still refuses a platform name outright.
        with pytest.raises(connectors.ConnectorError) as e:
            connectors.set_credentials("models", {"OPENAI_API_KEY": "sk-user-supplied-fake-123456"})
        assert e.value.status == 404
        with pytest.raises(credentials.VaultError):
            credentials.set("OPENAI_API_KEY", "sk-user-supplied-fake-123456")
    monkeypatch.delenv("AANYA_VAULT_KEY")   # operator action, outside the user's context
    credentials._invalidate()
    with user_scope.acting_as(a):
        with pytest.raises(connectors.ConnectorError) as e:
            connectors.set_credentials("trello", {"TRELLO_API_KEY": "k" * 20, "TRELLO_API_TOKEN": "t" * 20})
        assert e.value.status == 503


def test_non_owner_status_does_not_show_the_owners_accounts(isolated, users):
    a, _ = users
    owner_view = connectors.connector_view("trello")
    with user_scope.acting_as(a):
        mine = connectors.connector_view("trello")
    assert mine["status"] in ("disconnected", "partial", "unavailable")
    assert OWNER_SECRET not in repr(mine) and OWNER_AWS not in repr(mine)
    assert owner_view is not None


def test_connector_probes_run_in_the_callers_context(isolated, users):
    a, _ = users
    credentials.set("TRELLO_API_KEY", "a-trello-key-fake-12345", user_id=a)
    seen = {}

    def fake(spec):
        seen["is_set"] = connectors._is_set("TRELLO_API_KEY")
        return connectors._assemble(spec, accounts=[], status="disconnected", detail="")

    orig = connectors._safe_view
    connectors._safe_view = lambda spec: fake(spec) if spec.id == "trello" else orig(spec)
    try:
        with user_scope.acting_as(a):
            connectors.list_connectors()
    finally:
        connectors._safe_view = orig
    assert seen.get("is_set") is True            # the pool thread ran as A, not the owner


def test_non_owner_disconnect_removes_their_vault_entries_only(isolated, users, monkeypatch, tmp_path):
    a, b = users
    _env_file(monkeypatch, tmp_path)
    credentials.set("TRELLO_API_KEY", "a-trello-key-fake-12345", user_id=a)
    credentials.set("TRELLO_API_TOKEN", "a-trello-token-fake-12345", user_id=a)
    credentials.set("TRELLO_API_KEY", "b-trello-key-fake-12345", user_id=b)
    with user_scope.acting_as(a):
        res = connectors.disconnect("trello", None)
    assert res["ok"] and sorted(res["removed"]) == ["TRELLO_API_KEY", "TRELLO_API_TOKEN"]
    assert credentials.names(user_id=a) == [] and credentials.names(user_id=b) == ["TRELLO_API_KEY"]


def test_responses_to_non_owners_are_scrubbed_of_the_servers_secrets_too(isolated, users):
    a, _ = users
    with user_scope.acting_as(a):
        text = f"upstream said: {OWNER_SECRET} and {OWNER_AWS}"
        scrubbed = connectors._scrub_text(text)
    assert OWNER_SECRET not in scrubbed and OWNER_AWS not in scrubbed and "[redacted]" in scrubbed


# ------------------------------------------------------------ dev mode regression
def test_dev_mode_is_untouched(monkeypatch, tmp_path, users):
    monkeypatch.delenv("AANYA_DEPLOYMENT", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GOOGLE_REFRESH_TOKEN", OWNER_SECRET)
    a, _ = users
    stock = os.environ
    assert deployment.is_production() is False
    assert credentials.install_isolation() is False
    assert os.environ is stock and not isinstance(os.environ, credentials.IsolatedEnviron)
    assert not credentials.isolation_active()
    with user_scope.acting_as(a):                                   # even "another user" in dev
        assert os.environ.get("GOOGLE_REFRESH_TOKEN") == OWNER_SECRET
        assert credentials.user_data_dir("google_tokens") == tmp_path / ".aanya" / "google_tokens"
        cache = credentials.UserScopedCache()
        cache["x"] = 1
    assert cache["x"] == 1 and list(cache) == ["x"]                 # plain key shape
    assert credentials._child_env_for_current() is None
    f = tmp_path / ".env"
    f.write_text("")
    monkeypatch.setenv("AANYA_CONNECTORS_ENV_FILE", str(f))
    monkeypatch.setattr(connectors, "connector_view", lambda cid: {"id": cid})
    connectors.set_credentials("trello", {"TRELLO_API_KEY": "dev-key-fake-1234567", "TRELLO_API_TOKEN": "dev-token-fake-1234567"})
    assert "TRELLO_API_KEY=dev-key-fake-1234567" in f.read_text()    # dev: .env is still the store
    os.environ.pop("TRELLO_API_KEY", None)
    os.environ.pop("TRELLO_API_TOKEN", None)


def test_install_twice_and_uninstall_restore_the_stdlib(prod):
    orig_init = subprocess.Popen.__init__
    orig_submit = concurrent.futures.ThreadPoolExecutor.submit
    real = os.environ
    assert credentials.install_isolation() and credentials.install_isolation()
    assert os.environ is not real
    credentials.uninstall_isolation()
    assert os.environ is real
    assert subprocess.Popen.__init__ is orig_init
    assert concurrent.futures.ThreadPoolExecutor.submit is orig_submit
