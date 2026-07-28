"""Hermetic tests for github_integration (responses-mocked; no live GitHub calls)."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import responses
from nacl import encoding, public

from orchestrator.tools.github_integration import (
    _github_integration,
    encrypt_secret,
    generate_ed25519_keypair,
    list_accounts,
    resolve_credentials,
)
from orchestrator.tools.registry import get_schemas, registered_names


def _parse(result: str) -> dict:
    data = json.loads(result)
    assert isinstance(data, dict)
    return data


@pytest.fixture
def personal_env(monkeypatch):
    monkeypatch.setenv("GITHUB_PERSONAL_TOKEN", "ghp_test_token_personal_xxx")
    monkeypatch.delenv("GITHUB_PERSONAL_BASE_URL", raising=False)
    return "personal"


# ---------------------------------------------------------------------------
# Registration / schema discovery
# ---------------------------------------------------------------------------


def test_tool_is_registered_and_schema_lists_actions():
    assert "github_integration" in registered_names()
    schemas = get_schemas(["github_integration"])
    assert len(schemas) == 1
    schema = schemas[0]
    assert schema["name"] == "github_integration"
    action_enum = schema["parameters"]["properties"]["action"]["enum"]
    for needed in (
        "list_accounts",
        "create_repo",
        "add_collaborator",
        "generate_deploy_key_and_add",
        "set_repo_secret",
        "list_repos",
        "raw_request",
    ):
        assert needed in action_enum


# ---------------------------------------------------------------------------
# list_accounts / credentials
# ---------------------------------------------------------------------------


def test_list_accounts_discovers_env_vars(monkeypatch):
    monkeypatch.setenv("GITHUB_PERSONAL_TOKEN", "tok_a")
    monkeypatch.setenv("GITHUB_WORK_TOKEN", "tok_b")
    monkeypatch.setenv("GITHUB_WORK_BASE_URL", "https://github.example.com/api/v3")
    monkeypatch.setenv("UNRELATED", "nope")

    accounts = list_accounts()
    labels = {a["label"] for a in accounts}
    assert labels == {"PERSONAL", "WORK"}

    by_label = {a["label"]: a for a in accounts}
    assert by_label["PERSONAL"]["base_url_configured"] is False
    assert by_label["WORK"]["base_url_configured"] is True
    assert by_label["WORK"]["base_url_env"] == "GITHUB_WORK_BASE_URL"
    # Never leak tokens
    blob = json.dumps(accounts)
    assert "tok_a" not in blob
    assert "tok_b" not in blob


def test_list_accounts_action_via_handler(monkeypatch):
    monkeypatch.setenv("GITHUB_PERSONAL_TOKEN", "tok_a")
    result = _parse(_github_integration(action="list_accounts"))
    assert result["ok"] is True
    assert any(a["label"] == "PERSONAL" for a in result["data"]["accounts"])


def test_missing_account_name_errors(monkeypatch):
    monkeypatch.setenv("GITHUB_PERSONAL_TOKEN", "tok")
    result = _parse(_github_integration(action="get_user"))
    assert result["ok"] is False
    assert "account_name is required" in result["error"]


def test_missing_token_errors_without_leaking(monkeypatch):
    monkeypatch.delenv("GITHUB_BOGUS_TOKEN", raising=False)
    result = _parse(_github_integration(action="get_user", account_name="bogus"))
    assert result["ok"] is False
    assert "GITHUB_BOGUS_TOKEN" in result["error"]
    assert "ghp_" not in result["error"]


def test_resolve_credentials_custom_base_url(monkeypatch):
    monkeypatch.setenv("GITHUB_ENTERPRISE_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_ENTERPRISE_BASE_URL", "https://ghe.example/api/v3/")
    label, token, base = resolve_credentials("enterprise")
    assert label == "enterprise"
    assert token == "tok"
    assert base == "https://ghe.example/api/v3"


# ---------------------------------------------------------------------------
# create_repo (user + org)
# ---------------------------------------------------------------------------


@responses.activate
def test_create_repo_user(personal_env):
    responses.add(
        responses.POST,
        "https://api.github.com/user/repos",
        json={
            "id": 1,
            "name": "demo",
            "full_name": "alice/demo",
            "private": True,
            "owner": {"login": "alice"},
            "html_url": "https://github.com/alice/demo",
            "default_branch": "main",
            "archived": False,
            "fork": False,
            "description": "hi",
        },
        status=201,
    )
    result = _parse(
        _github_integration(
            action="create_repo",
            account_name=personal_env,
            name="demo",
            private=True,
            description="hi",
        )
    )
    assert result["ok"] is True
    assert result["data"]["full_name"] == "alice/demo"
    assert result["data"]["private"] is True
    assert len(responses.calls) == 1
    body = json.loads(responses.calls[0].request.body.decode())
    assert body["name"] == "demo"
    assert body["private"] is True
    assert body["auto_init"] is True
    # Auth header present but token value must not appear in our tool output
    assert "ghp_test_token_personal_xxx" not in json.dumps(result)


@responses.activate
def test_create_repo_org(personal_env):
    responses.add(
        responses.POST,
        "https://api.github.com/orgs/acme/repos",
        json={
            "id": 2,
            "name": "org-demo",
            "full_name": "acme/org-demo",
            "private": True,
            "owner": {"login": "acme"},
            "html_url": "https://github.com/acme/org-demo",
            "default_branch": "main",
        },
        status=201,
    )
    result = _parse(
        _github_integration(
            action="create_repo",
            account_name=personal_env,
            name="org-demo",
            org="acme",
            private=True,
        )
    )
    assert result["ok"] is True
    assert result["data"]["owner"] == "acme"
    assert responses.calls[0].request.url.endswith("/orgs/acme/repos")


# ---------------------------------------------------------------------------
# collaborators
# ---------------------------------------------------------------------------


@responses.activate
def test_add_and_remove_collaborator(personal_env):
    responses.add(
        responses.PUT,
        "https://api.github.com/repos/alice/demo/collaborators/bob",
        status=204,
    )
    responses.add(
        responses.DELETE,
        "https://api.github.com/repos/alice/demo/collaborators/bob",
        status=204,
    )
    added = _parse(
        _github_integration(
            action="add_collaborator",
            account_name=personal_env,
            owner="alice",
            repo="demo",
            username="bob",
            permission="push",
        )
    )
    assert added["ok"] is True
    assert added["data"]["added"] is True
    body = json.loads(responses.calls[0].request.body.decode())
    assert body == {"permission": "push"}

    removed = _parse(
        _github_integration(
            action="remove_collaborator",
            account_name=personal_env,
            owner="alice",
            repo="demo",
            username="bob",
        )
    )
    assert removed["ok"] is True
    assert removed["data"]["removed"] is True


# ---------------------------------------------------------------------------
# deploy key generation
# ---------------------------------------------------------------------------


def test_generate_deploy_key_and_add(personal_env, tmp_path, monkeypatch):
    key_path = tmp_path / "deploy-ed25519"
    pub_text = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKey material aanya-deploy-key\n"

    def fake_run(argv, check=True, capture_output=True, text=True):
        # Simulate ssh-keygen writing private + public files
        Path(argv[argv.index("-f") + 1]).write_text("PRIVATE KEY MATERIAL\n", encoding="utf-8")
        Path(str(argv[argv.index("-f") + 1]) + ".pub").write_text(pub_text, encoding="utf-8")
        return MagicMock(returncode=0)

    monkeypatch.setattr(
        "orchestrator.tools.github_integration.subprocess.run",
        fake_run,
    )

    with responses.RequestsMock() as rsps:
        rsps.add(
            responses.POST,
            "https://api.github.com/repos/alice/demo/keys",
            json={
                "id": 99,
                "title": "ci-deploy",
                "key": pub_text.strip(),
                "read_only": True,
                "verified": True,
                "created_at": "2026-01-01T00:00:00Z",
            },
            status=201,
        )
        result = _parse(
            _github_integration(
                action="generate_deploy_key_and_add",
                account_name=personal_env,
                owner="alice",
                repo="demo",
                title="ci-deploy",
                read_only=True,
                save_private_key_path=str(key_path),
            )
        )

    assert result["ok"] is True
    assert result["data"]["deploy_key_id"] == 99
    assert result["data"]["private_key_path"] == str(key_path)
    assert key_path.exists()
    assert oct(key_path.stat().st_mode & 0o777) == "0o600"
    # Request body used the public key
    # Re-run capture: responses context closed — check via result public_key
    assert "ssh-ed25519" in result["data"]["public_key"]


def test_generate_ed25519_keypair_helper(tmp_path, monkeypatch):
    dest = tmp_path / "keys" / "k-ed25519"

    def fake_run(argv, **_kw):
        p = Path(argv[argv.index("-f") + 1])
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("priv\n", encoding="utf-8")
        Path(str(p) + ".pub").write_text("ssh-ed25519 AAAA test\n", encoding="utf-8")
        return MagicMock(returncode=0)

    path, pub = generate_ed25519_keypair(dest, run_subprocess=fake_run)
    assert path == str(dest)
    assert pub.startswith("ssh-ed25519")
    assert oct(dest.stat().st_mode & 0o777) == "0o600"


# ---------------------------------------------------------------------------
# set_repo_secret encryption
# ---------------------------------------------------------------------------


@responses.activate
def test_set_repo_secret_encrypts(personal_env):
    # Generate a real X25519 keypair so encrypt_secret works end-to-end.
    priv = public.PrivateKey.generate()
    pub_b64 = priv.public_key.encode(encoder=encoding.Base64Encoder()).decode("utf-8")
    key_id = "0123456789abcdef0123"

    responses.add(
        responses.GET,
        "https://api.github.com/repos/alice/demo/actions/secrets/public-key",
        json={"key_id": key_id, "key": pub_b64},
        status=200,
    )

    captured: dict = {}

    def _on_put(request):
        captured["body"] = json.loads(request.body)
        return (201, {}, "")

    responses.add_callback(
        responses.PUT,
        "https://api.github.com/repos/alice/demo/actions/secrets/MY_SECRET",
        callback=_on_put,
    )

    plaintext = "super-secret-value-do-not-leak"
    result = _parse(
        _github_integration(
            action="set_repo_secret",
            account_name=personal_env,
            owner="alice",
            repo="demo",
            name="MY_SECRET",
            value=plaintext,
        )
    )
    assert result["ok"] is True
    assert result["data"]["set"] is True
    assert result["data"]["key_id"] == key_id
    assert captured["body"]["key_id"] == key_id
    assert captured["body"]["encrypted_value"] != plaintext
    assert plaintext not in captured["body"]["encrypted_value"]
    # Ciphertext is valid base64
    base64.b64decode(captured["body"]["encrypted_value"])
    # Tool output must not echo the secret
    assert plaintext not in json.dumps(result)


def test_encrypt_secret_roundtrip_differs_from_plaintext():
    priv = public.PrivateKey.generate()
    pub_b64 = priv.public_key.encode(encoder=encoding.Base64Encoder()).decode("utf-8")
    ct = encrypt_secret(pub_b64, "hello")
    assert ct != "hello"
    # Sealed box decrypts with private key
    box = public.SealedBox(priv)
    assert box.decrypt(base64.b64decode(ct)).decode() == "hello"


# ---------------------------------------------------------------------------
# pagination / list_repos
# ---------------------------------------------------------------------------


@responses.activate
def test_list_repos_pagination_max_pages(personal_env):
    page1 = [
        {
            "id": 1,
            "name": "r1",
            "full_name": "alice/r1",
            "owner": {"login": "alice"},
            "private": False,
            "html_url": "https://github.com/alice/r1",
        }
    ]
    page2 = [
        {
            "id": 2,
            "name": "r2",
            "full_name": "alice/r2",
            "owner": {"login": "alice"},
            "private": True,
            "html_url": "https://github.com/alice/r2",
        }
    ]
    page3 = [
        {
            "id": 3,
            "name": "r3",
            "full_name": "alice/r3",
            "owner": {"login": "alice"},
            "private": False,
            "html_url": "https://github.com/alice/r3",
        }
    ]

    responses.add(
        responses.GET,
        "https://api.github.com/user/repos",
        json=page1,
        status=200,
        match=[responses.matchers.query_param_matcher({"per_page": "1", "page": "1", "visibility": "all"}, strict_match=False)],
        headers={
            "Link": '<https://api.github.com/user/repos?per_page=1&page=2>; rel="next", '
            '<https://api.github.com/user/repos?per_page=1&page=3>; rel="last"'
        },
    )
    responses.add(
        responses.GET,
        "https://api.github.com/user/repos",
        json=page2,
        status=200,
        match=[responses.matchers.query_param_matcher({"per_page": "1", "page": "2"}, strict_match=False)],
        headers={
            "Link": '<https://api.github.com/user/repos?per_page=1&page=3>; rel="next"'
        },
    )
    responses.add(
        responses.GET,
        "https://api.github.com/user/repos",
        json=page3,
        status=200,
        match=[responses.matchers.query_param_matcher({"per_page": "1", "page": "3"}, strict_match=False)],
    )

    result = _parse(
        _github_integration(
            action="list_repos",
            account_name=personal_env,
            visibility="all",
            per_page=1,
            page=1,
            max_pages=2,
        )
    )
    assert result["ok"] is True
    assert result["data"]["count"] == 2
    names = [r["name"] for r in result["data"]["repos"]]
    assert names == ["r1", "r2"]
    # Only two pages fetched despite a third being available
    assert len(responses.calls) == 2


# ---------------------------------------------------------------------------
# raw_request
# ---------------------------------------------------------------------------


@responses.activate
def test_raw_request_passthrough(personal_env):
    responses.add(
        responses.GET,
        "https://api.github.com/rate_limit",
        json={"resources": {"core": {"limit": 5000, "remaining": 4999}}},
        status=200,
    )
    result = _parse(
        _github_integration(
            action="raw_request",
            account_name=personal_env,
            method="GET",
            path="/rate_limit",
        )
    )
    assert result["ok"] is True
    assert result["data"]["result"]["resources"]["core"]["limit"] == 5000


@responses.activate
def test_raw_request_post_with_body(personal_env):
    responses.add(
        responses.POST,
        "https://api.github.com/markdown",
        body="<p>hi</p>",
        status=200,
        content_type="text/html",
    )
    result = _parse(
        _github_integration(
            action="raw_request",
            account_name=personal_env,
            method="POST",
            path="/markdown",
            body={"text": "hi"},
        )
    )
    assert result["ok"] is True
    assert "<p>hi</p>" in str(result["data"]["result"])
    sent = json.loads(responses.calls[0].request.body.decode())
    assert sent == {"text": "hi"}


@responses.activate
def test_api_error_surfaces_github_message(personal_env):
    responses.add(
        responses.GET,
        "https://api.github.com/repos/alice/missing",
        json={"message": "Not Found", "errors": [{"message": "Repository not found"}]},
        status=404,
    )
    result = _parse(
        _github_integration(
            action="get_repo",
            account_name=personal_env,
            owner="alice",
            repo="missing",
        )
    )
    assert result["ok"] is False
    assert "404" in result["error"]
    assert "Not Found" in result["error"]
