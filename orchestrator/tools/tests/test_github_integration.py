"""Hermetic tests for github_integration (responses-mocked; no live GitHub calls, no real tokens)."""

from __future__ import annotations

import base64
import json

import pytest
import responses
from nacl import encoding, public

from orchestrator.tools.github_integration import (
    _encrypt_secret_value,
    _github_integration,
    _list_accounts,
    _resolve_account,
)
from orchestrator.tools.registry import execute, get_schemas, registered_names


def _parse(result: str) -> dict:
    data = json.loads(result)
    assert isinstance(data, dict)
    return data


@pytest.fixture
def work_env(monkeypatch):
    monkeypatch.setenv("GITHUB_WORK_TOKEN", "ghp_test_token_work_xxx")
    monkeypatch.delenv("GITHUB_WORK_API_URL", raising=False)
    return "work"


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    """No test should ever write to the real home directory."""
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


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
        "get_user",
        "list_repos",
        "create_repo",
        "update_repo",
        "delete_repo",
        "add_collaborator",
        "create_branch",
        "protect_branch",
        "open_pull_request",
        "merge_pull_request",
        "create_issue",
        "comment_issue",
        "create_webhook",
        "create_secret",
        "create_deploy_key",
        "create_release",
        "delete_release",
        "generic_call",
    ):
        assert needed in action_enum
    assert schema["parameters"]["required"] == ["action"]


def test_get_tool_schema_exposes_full_parameter_names():
    schema = get_schemas(["github_integration"])[0]
    props = schema["parameters"]["properties"]
    for needed in ("owner", "repo", "account_name", "branch", "tag_name", "method", "path"):
        assert needed in props


# ---------------------------------------------------------------------------
# 1. list_accounts env discovery
# ---------------------------------------------------------------------------


def test_list_accounts_discovers_env_vars(monkeypatch):
    monkeypatch.setenv("GITHUB_WORK_TOKEN", "ghp_work_xxx")
    monkeypatch.setenv("GITHUB_PERSONAL_TOKEN", "ghp_personal_xxx")
    monkeypatch.setenv("GITHUB_PERSONAL_API_URL", "https://github.example.com/api/v3")
    monkeypatch.delenv("GITHUB_WORK_API_URL", raising=False)

    result = _list_accounts()
    labels = {a["account_name"] for a in result["accounts"]}
    assert labels == {"work", "personal"}
    personal = next(a for a in result["accounts"] if a["account_name"] == "personal")
    assert personal["api_url"] == "https://github.example.com/api/v3"
    work = next(a for a in result["accounts"] if a["account_name"] == "work")
    assert work["api_url"] == "https://api.github.com"
    # Never includes the token value itself.
    assert "ghp_work_xxx" not in json.dumps(result)
    assert "ghp_personal_xxx" not in json.dumps(result)


def test_list_accounts_action_via_handler(monkeypatch):
    monkeypatch.setenv("GITHUB_DEFAULT_TOKEN", "ghp_default_xxx")
    body = _parse(_github_integration(action="list_accounts"))
    assert body["ok"] is True
    labels = {a["account_name"] for a in body["data"]["accounts"]}
    assert "default" in labels


def test_missing_account_defaults_to_default_and_errors_clearly(monkeypatch):
    monkeypatch.delenv("GITHUB_DEFAULT_TOKEN", raising=False)
    body = _parse(_github_integration(action="get_user"))
    assert body["ok"] is False
    assert "GITHUB_DEFAULT_TOKEN" in body["error"]
    assert body["account"] == "default"


def test_missing_token_error_never_leaks_other_tokens(monkeypatch):
    monkeypatch.setenv("GITHUB_WORK_TOKEN", "ghp_super_secret_value")
    body = _parse(_github_integration(action="get_user", account_name="other"))
    assert body["ok"] is False
    assert "GITHUB_OTHER_TOKEN" in body["error"]
    assert "ghp_super_secret_value" not in json.dumps(body)


def test_resolve_account_custom_api_url(monkeypatch):
    monkeypatch.setenv("GITHUB_ENT_TOKEN", "ghp_ent_xxx")
    monkeypatch.setenv("GITHUB_ENT_API_URL", "https://github.enterprise.local/api/v3/")
    label, token, api_base = _resolve_account("ent")
    assert label == "ent"
    assert token == "ghp_ent_xxx"
    assert api_base == "https://github.enterprise.local/api/v3"  # trailing slash normalized


# ---------------------------------------------------------------------------
# 2. list_repos pagination flow
# ---------------------------------------------------------------------------


@responses.activate
def test_list_repos_single_page(work_env):
    responses.add(
        responses.GET,
        "https://api.github.com/user/repos",
        json=[{"id": 1, "name": "repo-a"}, {"id": 2, "name": "repo-b"}],
        status=200,
    )
    body = _parse(_github_integration(action="list_repos", account_name="work", visibility="private"))
    assert body["ok"] is True
    assert body["data"]["count"] == 2
    assert [r["name"] for r in body["data"]["items"]] == ["repo-a", "repo-b"]
    sent_auth = responses.calls[0].request.headers["Authorization"]
    assert sent_auth == "Bearer ghp_test_token_work_xxx"


@responses.activate
def test_list_repos_pagination_all_follows_link_header(work_env):
    responses.add(
        responses.GET,
        "https://api.github.com/user/repos",
        json=[{"id": 1, "name": "repo-a"}],
        status=200,
        headers={"Link": '<https://api.github.com/user/repos?page=2>; rel="next"'},
    )
    responses.add(
        responses.GET,
        "https://api.github.com/user/repos?page=2",
        json=[{"id": 2, "name": "repo-b"}],
        status=200,
        headers={"Link": '<https://api.github.com/user/repos?page=3>; rel="next", <...>; rel="last"'},
    )
    responses.add(
        responses.GET,
        "https://api.github.com/user/repos?page=3",
        json=[{"id": 3, "name": "repo-c"}],
        status=200,
    )
    body = _parse(_github_integration(action="list_repos", account_name="work", all=True))
    assert body["ok"] is True
    assert body["data"]["count"] == 3
    assert [r["name"] for r in body["data"]["items"]] == ["repo-a", "repo-b", "repo-c"]
    assert len(responses.calls) == 3


# ---------------------------------------------------------------------------
# 3. create_branch constructs the correct ref
# ---------------------------------------------------------------------------


@responses.activate
def test_create_branch_resolves_from_ref_and_posts_correct_ref(work_env):
    responses.add(
        responses.GET,
        "https://api.github.com/repos/acme/widgets/git/ref/heads/main",
        json={"ref": "refs/heads/main", "object": {"sha": "abc123deadbeef"}},
        status=200,
    )
    responses.add(
        responses.POST,
        "https://api.github.com/repos/acme/widgets/git/refs",
        json={"ref": "refs/heads/feature/x", "object": {"sha": "abc123deadbeef"}},
        status=201,
    )
    body = _parse(
        _github_integration(
            action="create_branch", account_name="work", owner="acme", repo="widgets",
            branch="feature/x", from_ref="main",
        )
    )
    assert body["ok"] is True
    post_call = responses.calls[1]
    sent_body = json.loads(post_call.request.body)
    assert sent_body == {"ref": "refs/heads/feature/x", "sha": "abc123deadbeef"}


@responses.activate
def test_create_branch_uses_explicit_base_sha_without_lookup(work_env):
    responses.add(
        responses.POST,
        "https://api.github.com/repos/acme/widgets/git/refs",
        json={"ref": "refs/heads/hotfix", "object": {"sha": "deadbeef00"}},
        status=201,
    )
    body = _parse(
        _github_integration(
            action="create_branch", account_name="work", owner="acme", repo="widgets",
            branch="hotfix", base_sha="deadbeef00",
        )
    )
    assert body["ok"] is True
    assert len(responses.calls) == 1  # no ref-lookup GET performed
    sent_body = json.loads(responses.calls[0].request.body)
    assert sent_body == {"ref": "refs/heads/hotfix", "sha": "deadbeef00"}


# ---------------------------------------------------------------------------
# 4. protect_branch payload mapping
# ---------------------------------------------------------------------------


@responses.activate
def test_protect_branch_maps_simple_input_to_github_payload(work_env):
    responses.add(
        responses.PUT,
        "https://api.github.com/repos/acme/widgets/branches/main/protection",
        json={"url": "https://api.github.com/repos/acme/widgets/branches/main/protection"},
        status=200,
    )
    body = _parse(
        _github_integration(
            action="protect_branch",
            account_name="work",
            owner="acme",
            repo="widgets",
            branch="main",
            enforce_admins=True,
            required_status_checks={"strict": True, "contexts": ["ci/build"]},
            required_pull_request_reviews={"required_approving_review_count": 2},
        )
    )
    assert body["ok"] is True
    sent_body = json.loads(responses.calls[0].request.body)
    assert sent_body["enforce_admins"] is True
    assert sent_body["required_status_checks"] == {"strict": True, "contexts": ["ci/build"]}
    assert sent_body["required_pull_request_reviews"] == {"required_approving_review_count": 2}
    assert sent_body["restrictions"] is None  # explicitly disabled, not omitted


# ---------------------------------------------------------------------------
# 5. create_secret encrypt path (real PyNaCl round trip)
# ---------------------------------------------------------------------------


def test_encrypt_secret_value_can_be_decrypted_by_the_real_private_key():
    private_key = public.PrivateKey.generate()
    public_key_b64 = private_key.public_key.encode(encoding.Base64Encoder()).decode("utf-8")

    encrypted_b64 = _encrypt_secret_value(public_key_b64, "s3cr3t-value")
    assert encrypted_b64 != "s3cr3t-value"

    sealed_box = public.SealedBox(private_key)
    decrypted = sealed_box.decrypt(base64.b64decode(encrypted_b64))
    assert decrypted == b"s3cr3t-value"


@responses.activate
def test_create_secret_repo_scope_encrypts_and_puts(work_env):
    private_key = public.PrivateKey.generate()
    public_key_b64 = private_key.public_key.encode(encoding.Base64Encoder()).decode("utf-8")

    responses.add(
        responses.GET,
        "https://api.github.com/repos/acme/widgets/actions/secrets/public-key",
        json={"key_id": "key-id-123", "key": public_key_b64},
        status=200,
    )
    captured = {}

    def _put_callback(request):
        captured["body"] = json.loads(request.body)
        return (201, {}, "")

    responses.add_callback(
        responses.PUT,
        "https://api.github.com/repos/acme/widgets/actions/secrets/API_KEY",
        callback=_put_callback,
        content_type="application/json",
    )

    body = _parse(
        _github_integration(
            action="create_secret", account_name="work", owner="acme", repo="widgets",
            name="API_KEY", value="my-plaintext-secret",
        )
    )
    assert body["ok"] is True
    assert body["data"]["name"] == "API_KEY"
    assert "key_id" in captured["body"]
    assert captured["body"]["key_id"] == "key-id-123"

    sealed_box = public.SealedBox(private_key)
    decrypted = sealed_box.decrypt(base64.b64decode(captured["body"]["encrypted_value"]))
    assert decrypted == b"my-plaintext-secret"
    assert "my-plaintext-secret" not in json.dumps(captured["body"])


@responses.activate
def test_create_secret_org_scope_sets_visibility(work_env):
    private_key = public.PrivateKey.generate()
    public_key_b64 = private_key.public_key.encode(encoding.Base64Encoder()).decode("utf-8")
    responses.add(
        responses.GET,
        "https://api.github.com/orgs/acme/actions/secrets/public-key",
        json={"key_id": "org-key-1", "key": public_key_b64},
        status=200,
    )
    captured = {}

    def _put_callback(request):
        captured["body"] = json.loads(request.body)
        return (201, {}, "")

    responses.add_callback(
        responses.PUT,
        "https://api.github.com/orgs/acme/actions/secrets/TOKEN",
        callback=_put_callback,
        content_type="application/json",
    )
    body = _parse(
        _github_integration(
            action="create_secret", account_name="work", org="acme", name="TOKEN", value="v",
            visibility="all",
        )
    )
    assert body["ok"] is True
    assert captured["body"]["visibility"] == "all"


# ---------------------------------------------------------------------------
# 6. deploy key generation saves files under a temp home
# ---------------------------------------------------------------------------


@responses.activate
def test_create_deploy_key_generates_and_saves_under_temp_home(work_env, tmp_path):
    responses.add(
        responses.POST,
        "https://api.github.com/repos/acme/widgets/keys",
        json={"id": 999, "title": "aanya-ci", "read_only": True},
        status=201,
    )
    body = _parse(
        _github_integration(
            action="create_deploy_key", account_name="work", owner="acme", repo="widgets",
            generate=True, key_name="aanya-ci",
        )
    )
    assert body["ok"] is True
    data = body["data"]
    assert data["public_key"].startswith("ssh-ed25519 ")
    assert data["fingerprint"].startswith("SHA256:")
    key_path = data["key_path"]
    assert key_path.startswith(str(tmp_path))  # never the real home directory
    assert ".aanya/github_keys/work/widgets" in key_path

    from pathlib import Path

    priv = Path(key_path)
    pub = Path(key_path + ".pub")
    assert priv.is_file() and pub.is_file()
    assert oct(priv.stat().st_mode)[-3:] == "600"
    assert oct(pub.stat().st_mode)[-3:] == "600"
    assert pub.read_text().strip() == data["public_key"]

    sent_body = json.loads(responses.calls[0].request.body)
    assert sent_body["key"] == data["public_key"]
    assert sent_body["read_only"] is True


@responses.activate
def test_create_deploy_key_with_existing_public_key_does_not_generate(work_env, tmp_path):
    responses.add(
        responses.POST,
        "https://api.github.com/repos/acme/widgets/keys",
        json={"id": 1000, "title": "manual", "read_only": False},
        status=201,
    )
    body = _parse(
        _github_integration(
            action="create_deploy_key", account_name="work", owner="acme", repo="widgets",
            public_key="ssh-ed25519 AAAAexisting key-comment", read_only=False,
        )
    )
    assert body["ok"] is True
    assert "public_key" not in body["data"]  # nothing generated
    assert not (tmp_path / ".aanya").exists()


# ---------------------------------------------------------------------------
# 7. generic_call pagination
# ---------------------------------------------------------------------------


@responses.activate
def test_generic_call_paginates_with_all(work_env):
    responses.add(
        responses.GET,
        "https://api.github.com/repos/acme/widgets/commits",
        json=[{"sha": "111"}],
        status=200,
        headers={"Link": '<https://api.github.com/repos/acme/widgets/commits?page=2>; rel="next"'},
    )
    responses.add(
        responses.GET,
        "https://api.github.com/repos/acme/widgets/commits?page=2",
        json=[{"sha": "222"}],
        status=200,
    )
    body = _parse(
        _github_integration(
            action="generic_call", account_name="work", method="GET",
            path="/repos/acme/widgets/commits", all=True,
        )
    )
    assert body["ok"] is True
    assert body["data"]["count"] == 2
    assert [c["sha"] for c in body["data"]["result"]] == ["111", "222"]


@responses.activate
def test_generic_call_single_page_with_method_and_json_body(work_env):
    responses.add(
        responses.POST,
        "https://api.github.com/repos/acme/widgets/issues/5/labels",
        json={"labels": ["bug"]},
        status=200,
    )
    body = _parse(
        _github_integration(
            action="generic_call", account_name="work", method="post",
            path="/repos/acme/widgets/issues/5/labels", json={"labels": ["bug"]},
        )
    )
    assert body["ok"] is True
    sent_body = json.loads(responses.calls[0].request.body)
    assert sent_body == {"labels": ["bug"]}


# ---------------------------------------------------------------------------
# 8. clear error on 403 rate limit with reset header
# ---------------------------------------------------------------------------


@responses.activate
def test_rate_limit_403_surfaces_clear_error_with_reset(work_env):
    responses.add(
        responses.GET,
        "https://api.github.com/user",
        json={"message": "API rate limit exceeded"},
        status=403,
        headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1700000000"},
    )
    body = _parse(_github_integration(action="get_user", account_name="work"))
    assert body["ok"] is False
    assert body["status_code"] == 403
    assert "rate limit" in body["error"].lower()
    assert "2023-11-14" in body["error"]  # ISO date derived from the reset epoch


@responses.activate
def test_403_without_rate_limit_headers_is_a_plain_access_error(work_env):
    responses.add(
        responses.GET,
        "https://api.github.com/repos/acme/widgets",
        json={"message": "Must have admin rights to Repository."},
        status=403,
    )
    body = _parse(
        _github_integration(action="get_repo", account_name="work", owner="acme", repo="widgets")
    )
    assert body["ok"] is False
    assert body["status_code"] == 403
    assert "rate limit" not in body["error"].lower()
    assert "admin rights" in body["error"]


@responses.activate
def test_transient_502_is_retried_then_succeeds(work_env):
    responses.add(responses.GET, "https://api.github.com/user", json={"message": "bad gateway"}, status=502)
    responses.add(responses.GET, "https://api.github.com/user", json={"login": "octocat"}, status=200)
    body = _parse(_github_integration(action="get_user", account_name="work"))
    assert body["ok"] is True
    assert body["data"]["user"]["login"] == "octocat"
    assert len(responses.calls) == 2


# ---------------------------------------------------------------------------
# Executed through the registry (validates the JSON-schema contract end to end)
# ---------------------------------------------------------------------------


@responses.activate
def test_execute_through_registry_validates_and_dispatches(work_env):
    responses.add(responses.GET, "https://api.github.com/user", json={"login": "octocat"}, status=200)
    result = execute("github_integration", {"action": "get_user", "account_name": "work"})
    body = _parse(result)
    assert body["ok"] is True
    assert body["data"]["user"]["login"] == "octocat"


def test_execute_through_registry_rejects_unknown_parameter():
    result = execute("github_integration", {"action": "get_user", "bogus_param": "x"})
    assert result.startswith("error: invalid arguments")
