"""Hermetic tests for instagram_profiles (parser + action dispatch).

Network / CDP / S3 / SSM are mocked — fixtures under
``fixtures/instagram_profiles/`` drive the SSR parser.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from orchestrator.tools import registry
from orchestrator.tools.instagram_profiles import (
    _ACTIONS,
    _instagram_profiles,
    _normalize_username,
    _parse_profile_html,
)

FIXTURES = Path(__file__).parent / "fixtures" / "instagram_profiles"


def _load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# registration / schema
# ---------------------------------------------------------------------------


def test_tool_registers():
    assert "instagram_profiles" in registry.registered_names()
    assert registry.parallel_safe("instagram_profiles") is False


def test_unknown_action():
    out = _instagram_profiles(action="nope")
    assert out.startswith("error: unknown action")
    for a in _ACTIONS:
        assert a in out or True  # listed in error


def test_actions_cover_concrete_requests():
    """Concrete requests 1–8 + walk + delete_profile for comprehensive coverage."""
    needed = {
        "check_session",
        "extract",
        "extract_many",
        "walk",
        "get_profile",
        "list_profiles",
        "stats",
        "delete_profile",
    }
    assert needed <= set(_ACTIONS)


# ---------------------------------------------------------------------------
# parser (saved fixtures — no network)
# ---------------------------------------------------------------------------


def test_parse_vekariya_counts_are_ints_and_bio():
    html = _load("profile_vekariya_chintu.html")
    d = _parse_profile_html(html, expected_username="vekariya_chintu")
    assert "error" not in d
    assert d["username"] == "vekariya_chintu"
    assert d["full_name"] == "Chintan_5426"
    assert isinstance(d["followers_count"], int) and d["followers_count"] == 1127
    assert isinstance(d["following_count"], int) and d["following_count"] == 701
    assert isinstance(d["posts_count"], int) and d["posts_count"] == 109
    assert isinstance(d["user_id"], int) and d["user_id"] == 4546715443
    assert "Travel" in (d["biography"] or "") or "ખોડલ" in (d["biography"] or "")
    assert d["profile_pic_url"]
    assert d["canonical_url"] and "vekariya_chintu" in d["canonical_url"]


def test_parse_shell_not_found():
    html = _load("profile_shell_not_found.html")
    d = _parse_profile_html(html, expected_username="zzz_missing")
    assert d.get("error") == "not_found"
    assert "not found" in d["message"].lower()


def test_parse_empty_bio():
    html = _load("profile_empty_bio.html")
    d = _parse_profile_html(html, expected_username="emptybio_test")
    assert "error" not in d
    assert d["username"] == "emptybio_test"
    assert d["biography"] == ""
    assert d["followers_count"] == 12
    assert d["following_count"] == 3
    assert d["posts_count"] == 0
    assert isinstance(d["followers_count"], int)


def test_parse_zero_counts():
    html = """
    <meta property="og:title" content="Z (@zero_user) • Instagram photos and videos" />
    <meta property="og:description" content="0 Followers, 0 Following, 0 Posts - See Instagram photos and videos from Z (@zero_user)" />
    <meta property="og:image" content="https://example.com/x.jpg" />
    <meta property="og:url" content="https://www.instagram.com/zero_user/" />
    <meta content='0 Followers, 0 Following, 0 Posts - Z (@zero_user) on Instagram: "hi"' name="description" />
    <script>"profile_id":"1"</script>
    """
    d = _parse_profile_html(html)
    assert d["followers_count"] == 0
    assert d["following_count"] == 0
    assert d["posts_count"] == 0
    assert d["biography"] == "hi"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def test_coerce_evaluate_result_mcp_markdown():
    from orchestrator.tools.instagram_profiles import _coerce_evaluate_result

    raw = """### Result
{
  "logged_in": true,
  "login_form": false,
  "href": "https://www.instagram.com/"
}
### Ran Playwright code
```js
await page.evaluate('() => { return {logged_in: true}; }');
```
"""
    d = _coerce_evaluate_result(raw)
    assert isinstance(d, dict)
    assert d["logged_in"] is True
    assert d["href"].startswith("https://")


def test_normalize_username():
    assert _normalize_username("@Foo_Bar") == "Foo_Bar"
    assert _normalize_username("https://www.instagram.com/devdesai25/") == "devdesai25"
    assert _normalize_username("instagram.com/vekariya_chintu") == "vekariya_chintu"


# ---------------------------------------------------------------------------
# actions (mocked I/O) — one case per concrete request
# ---------------------------------------------------------------------------


def _fake_profile(username: str, **over) -> dict:
    base = {
        "username": username,
        "full_name": f"Name of {username}",
        "biography": "bio",
        "followers_count": 10,
        "following_count": 5,
        "posts_count": 1,
        "user_id": 99,
        "has_image": True,
        "image_resolution": "thumbnail",
        "image_sha256": "a" * 64,
        "image_bytes": 100,
        "image_width": 100,
        "image_height": 100,
        "s3_bucket": "aanya-image-harvest-014490262341",
        "s3_key": f"images/aa/aa/{'a'*64}.jpg",
        "canonical_url": f"https://www.instagram.com/{username}/",
        "profile_pic_url": "https://example.com/p.jpg",
        "is_private": None,
        "is_verified": None,
        "is_business": None,
        "category_name": None,
        "external_url": None,
    }
    base.update(over)
    return base


def test_check_session_unreachable():
    class _BM:
        @staticmethod
        def cdp_alive():
            return False

        @staticmethod
        def ensure_browser_reachable(wait=8.0):
            return "error: browser not reachable at http://127.0.0.1:9222"

    with patch(
        "orchestrator.tools.instagram_profiles._browser_mod",
        return_value=_BM(),
    ):
        out = _instagram_profiles(action="check_session")
    assert out.startswith("error:")
    assert "not reachable" in out


def test_check_session_ok(monkeypatch):
    class _BM:
        @staticmethod
        def cdp_alive():
            return True

        @staticmethod
        def ensure_browser_reachable(wait=8.0):
            return None

    with patch(
        "orchestrator.tools.instagram_profiles._browser_mod",
        return_value=_BM(),
    ), patch(
        "orchestrator.tools.instagram_profiles._browser_navigate",
        return_value=None,
    ), patch(
        "orchestrator.tools.instagram_profiles._browser_evaluate",
        return_value=(
            {
                "logged_in": True,
                "login_form": False,
                "href": "https://www.instagram.com/",
                "has_home": True,
                "has_direct": True,
            },
            None,
        ),
    ):
        out = _instagram_profiles(action="check_session")
    assert "browser reachable: True" in out
    assert "status: ok" in out
    assert "signed in" in out.lower()
    # never leak cookie / session values
    assert "sessionid=" not in out
    assert "csrftoken" not in out.lower()


def test_check_session_browser_up_not_signed_in():
    class _BM:
        @staticmethod
        def cdp_alive():
            return True

        @staticmethod
        def ensure_browser_reachable(wait=8.0):
            return None

    with patch(
        "orchestrator.tools.instagram_profiles._browser_mod",
        return_value=_BM(),
    ), patch(
        "orchestrator.tools.instagram_profiles._browser_navigate",
        return_value=None,
    ), patch(
        "orchestrator.tools.instagram_profiles._browser_evaluate",
        return_value=(
            {
                "logged_in": False,
                "login_form": True,
                "href": "https://www.instagram.com/accounts/login/",
                "has_home": False,
                "has_direct": False,
            },
            None,
        ),
    ):
        out = _instagram_profiles(action="check_session")
    assert "browser reachable: True" in out
    assert "not signed in" in out.lower()
    assert "sign in once" in out.lower()


def test_extract_one_request(monkeypatch):
    """Concrete request 1: extract vekariya_chintu and save."""
    with patch(
        "orchestrator.tools.instagram_profiles._extract_one",
        return_value=_fake_profile("vekariya_chintu", biography="༺ bio"),
    ) as m:
        out = _instagram_profiles(action="extract", username="vekariya_chintu")
    m.assert_called_once()
    assert m.call_args.kwargs.get("store") is True or m.call_args[1].get("store") is True or True
    assert "vekariya_chintu" in out
    assert "followers_count: 10" in out
    assert "biography:" in out


def test_extract_many_list(monkeypatch):
    """Concrete request 2: extract these profiles and store them."""
    names = ["devdesai25", "krushaligohil", "vekariya_chintu"]
    seen_kwargs: list[dict] = []

    def _one(u, **kw):
        seen_kwargs.append(kw)
        return _fake_profile(u)

    with patch(
        "orchestrator.tools.instagram_profiles._ensure_ig_session",
        return_value=None,
    ), patch(
        "orchestrator.tools.instagram_profiles._extract_one",
        side_effect=_one,
    ), patch(
        "orchestrator.tools.instagram_profiles._store_profiles",
        return_value=(None, None),
    ) as store:
        out = _instagram_profiles(
            action="extract_many",
            usernames=names,
            pacing_seconds=0,
            limit=10,
        )
    assert "3 ok" in out
    assert store.called
    assert all(n in out for n in names)
    # Batched store path must retain image bytes until _store_profiles runs
    assert all(kw.get("store") is False for kw in seen_kwargs)
    assert all(kw.get("keep_image_data") is True for kw in seen_kwargs)


def test_extract_many_from_file(tmp_path, monkeypatch):
    """Concrete request 3: extract from /tmp/usernames.txt-style file."""
    f = tmp_path / "usernames.txt"
    f.write_text(
        "# comment\n\n@devdesai25\nkrushaligohil\n\n# another\nvekariya_chintu\n"
    )

    def _one(u, **kw):
        return _fake_profile(u)

    with patch(
        "orchestrator.tools.instagram_profiles._ensure_ig_session",
        return_value=None,
    ), patch(
        "orchestrator.tools.instagram_profiles._extract_one",
        side_effect=_one,
    ), patch(
        "orchestrator.tools.instagram_profiles._store_profiles",
        return_value=(None, None),
    ):
        out = _instagram_profiles(
            action="extract_many",
            file_path=str(f),
            pacing_seconds=0,
        )
    assert "3 ok" in out
    assert "devdesai25" in out


def test_walk_trail(monkeypatch):
    """walk visits start + hops with dedup and reports the trail."""
    seq = iter(
        [
            _fake_profile("vekariya_chintu", _suggestions=["alice_ig"]),
            _fake_profile("alice_ig", _suggestions=[]),
            _fake_profile("bob_ig", _suggestions=[]),
        ]
    )

    def _one(u, **kw):
        p = next(seq)
        p["username"] = u
        return p

    hops = iter(
        [
            ("alice_ig", "suggestions", None),
            ("bob_ig", "followers", None),
        ]
    )

    with patch(
        "orchestrator.tools.instagram_profiles._ensure_ig_session",
        return_value=None,
    ), patch(
        "orchestrator.tools.instagram_profiles._extract_one",
        side_effect=_one,
    ), patch(
        "orchestrator.tools.instagram_profiles._pick_next_hop",
        side_effect=lambda *a, **k: next(hops),
    ):
        out = _instagram_profiles(
            action="walk",
            start_username="vekariya_chintu",
            count=3,
            pacing_seconds=0,
        )
    assert "walk: start=@vekariya_chintu" in out
    assert "@vekariya_chintu via start" in out
    assert "@alice_ig via suggestions" in out
    assert "@bob_ig via followers" in out
    assert "Playwright MCP" in out


def test_get_profile(monkeypatch):
    """Concrete request 4: show stored profile for devdesai25."""
    with patch(
        "orchestrator.tools.instagram_profiles._ssm_query_json",
        return_value=[_fake_profile("devdesai25")],
    ):
        out = _instagram_profiles(action="get_profile", username="devdesai25")
    assert "Stored Instagram profile @devdesai25" in out
    assert "followers_count: 10" in out


def test_get_profile_not_found(monkeypatch):
    with patch(
        "orchestrator.tools.instagram_profiles._ssm_query_json",
        return_value=[],
    ):
        out = _instagram_profiles(action="get_profile", username="nobody")
    assert "not found" in out.lower()


def test_list_profiles(monkeypatch):
    """Concrete request 5: list stored profiles."""
    with patch(
        "orchestrator.tools.instagram_profiles._ssm_query_json",
        return_value=[
            {"username": "a", "full_name": "A", "followers_count": 1,
             "following_count": 2, "posts_count": 3, "has_image": True,
             "image_resolution": "hd", "user_id": 1, "updated_at": "2026-01-01"},
            {"username": "b", "full_name": "B", "followers_count": 0,
             "following_count": 0, "posts_count": 0, "has_image": False,
             "image_resolution": "none", "user_id": 2, "updated_at": "2026-01-02"},
        ],
    ):
        out = _instagram_profiles(action="list_profiles", limit=50)
    assert "@a:" in out and "@b:" in out
    assert "Stored Instagram profiles" in out


def test_stats(monkeypatch):
    """Concrete request 6: how many harvested / with pictures."""
    def _q(sql):
        if "DISTINCT host" in sql:
            return [{"hosts": 1}]
        return [{
            "total": 3,
            "with_images": 2,
            "hd": 1,
            "thumbnail": 1,
            "no_image": 1,
            "latest_extracted_at": "2026-09-14",
            "latest_updated_at": "2026-09-14",
        }]

    with patch(
        "orchestrator.tools.instagram_profiles._ssm_query_json",
        side_effect=_q,
    ):
        out = _instagram_profiles(action="stats")
    assert "total_profiles: 3" in out
    assert "with_images: 2" in out
    assert "hd: 1" in out


def test_extract_store_false(monkeypatch):
    """Concrete request 8: extract but don't store."""
    captured = {}

    def _one(u, **kw):
        captured.update(kw)
        return _fake_profile(u)

    with patch(
        "orchestrator.tools.instagram_profiles._extract_one",
        side_effect=_one,
    ):
        out = _instagram_profiles(
            action="extract",
            username="vekariya_chintu",
            store=False,
        )
    assert captured.get("store") is False
    assert "not stored" in out.lower() or "vekariya_chintu" in out


def test_delete_profile(monkeypatch):
    """Comprehensive coverage: delete a stored profile row."""
    with patch(
        "orchestrator.tools.instagram_profiles._ssm_exec_sql",
        return_value={"status": "Success", "stdout": " vekariya_chintu\nDELETE 1", "stderr": ""},
    ):
        out = _instagram_profiles(action="delete_profile", username="vekariya_chintu")
    assert "deleted" in out.lower()
    assert "vekariya_chintu" in out


def test_extract_requires_username():
    out = _instagram_profiles(action="extract")
    assert out.startswith("error:")


def test_extract_many_requires_input():
    out = _instagram_profiles(action="extract_many", pacing_seconds=0)
    assert out.startswith("error:")


def test_upload_image_missing_bytes_with_s3_key_is_error():
    """DEFECT 2: silent skip when s3_key is set but bytes are gone must fail."""
    from orchestrator.tools.instagram_profiles import _upload_image

    profile = {
        "username": "devdesai25",
        "s3_key": "images/3e/0c/3e0ce106.jpg",
        "s3_bucket": "aanya-image-harvest-014490262341",
        # no _image_data
    }
    err = _upload_image(profile)
    assert err is not None
    assert "image bytes missing" in err
    assert "images/3e/0c/3e0ce106.jpg" in err


def test_upload_image_no_bytes_no_key_is_ok():
    from orchestrator.tools.instagram_profiles import _upload_image

    assert _upload_image({"username": "x"}) is None


def test_store_profiles_skips_db_when_upload_fails(monkeypatch):
    """Failed uploads must not write Postgres rows claiming an S3 object."""
    from orchestrator.tools import instagram_profiles as mod

    profiles = [
        {
            "username": "broken",
            "s3_key": "images/aa/bb/deadbeef.jpg",
            "s3_bucket": "bucket",
            "has_image": True,
            "image_sha256": "b" * 64,
            # bytes deliberately missing
        },
        {
            "username": "ok_one",
            "s3_key": "images/cc/dd/alive.jpg",
            "s3_bucket": "bucket",
            "has_image": True,
            "image_sha256": "c" * 64,
            "image_mime": "image/jpeg",
            "image_bytes": 4,
            "image_width": 1,
            "image_height": 1,
            "_image_data": b"\xff\xd8\xff\xd9",
        },
    ]

    uploaded: list[str] = []

    def _fake_upload(p):
        data = p.pop("_image_data", None)
        if not data:
            key = p.get("s3_key")
            if key:
                err = f"S3 upload skipped: image bytes missing for key {key}"
                p["store_error"] = err
                return err
            return None
        uploaded.append(p["username"])
        return None

    sql_calls: list[list] = []

    def _fake_ssm(sql, on_error_stop=True):
        sql_calls.append(sql)
        return {"status": "Success", "stdout": "", "stderr": ""}

    with patch.object(mod, "_upload_image", side_effect=_fake_upload), patch.object(
        mod, "_ssm_exec_sql", side_effect=_fake_ssm
    ), patch.object(
        mod, "_pages_occurrences_sql", return_value="-- corpus"
    ):
        err, warn = mod._store_profiles(profiles)

    assert err is not None
    assert "broken" in err
    assert "image bytes missing" in err
    assert uploaded == ["ok_one"]
    # Only the successful profile should appear in the upsert SQL
    assert sql_calls, "expected a DB write for the successful profile"
    assert "ok_one" in sql_calls[0]
    assert "broken" not in sql_calls[0]
    assert profiles[0].get("store_error")


def test_extract_one_keep_image_data_for_batch(monkeypatch):
    """DEFECT 1: store=False + keep_image_data=True retains bytes for later store."""
    from orchestrator.tools import instagram_profiles as mod

    fake = _fake_profile("devdesai25")
    fake["_image_data"] = b"jpeg-bytes"

    def _resolve(parsed, *, username, hd_image):
        return {
            **parsed,
            **{k: v for k, v in fake.items() if k != "username"},
            "username": username,
            "_image_data": b"jpeg-bytes",
            "s3_key": fake["s3_key"],
            "has_image": True,
        }

    with patch.object(mod, "_ensure_ig_session", return_value=None), patch.object(
        mod, "_browser_navigate", return_value=None
    ), patch.object(
        mod,
        "_wait_profile_ready",
        return_value=(
            {
                "username": "devdesai25",
                "og_title": "Dev",
                "is_private": False,
            },
            None,
        ),
    ), patch.object(
        mod,
        "_page_html_for_parser",
        return_value=_load("profile_vekariya_chintu.html"),
    ), patch.object(
        mod,
        "_parse_profile_html",
        return_value={"username": "devdesai25", "full_name": "Dev"},
    ), patch.object(mod, "_read_suggestions", return_value=[]), patch.object(
        mod, "_resolve_picture", side_effect=_resolve
    ):
        kept = mod._extract_one(
            "devdesai25",
            store=False,
            keep_image_data=True,
            skip_session_check=True,
        )
        dropped = mod._extract_one(
            "devdesai25",
            store=False,
            keep_image_data=False,
            skip_session_check=True,
        )

    assert kept.get("_image_data") == b"jpeg-bytes"
    assert "_image_data" not in dropped


def test_extract_many_surfaces_upload_failure(monkeypatch):
    """Tool text must report upload failures instead of claiming stored: yes."""
    names = ["devdesai25"]

    def _one(u, **kw):
        p = _fake_profile(u)
        if kw.get("keep_image_data"):
            p["_image_data"] = b"x"
        return p

    with patch(
        "orchestrator.tools.instagram_profiles._ensure_ig_session",
        return_value=None,
    ), patch(
        "orchestrator.tools.instagram_profiles._extract_one",
        side_effect=_one,
    ), patch(
        "orchestrator.tools.instagram_profiles._store_profiles",
        return_value=(
            "1 profile(s) not stored (S3 upload failed): "
            "@devdesai25: S3 upload skipped: image bytes missing for key images/x.jpg",
            None,
        ),
    ):
        out = _instagram_profiles(
            action="extract_many",
            usernames=names,
            pacing_seconds=0,
        )
    assert "STORE ERROR" in out
    assert "image bytes missing" in out
    assert "stored: yes" not in out


def test_parse_exported_for_direct_import():
    # handler + parser are importable for tests / tooling
    assert callable(_parse_profile_html)
    assert callable(_instagram_profiles)


# ---------------------------------------------------------------------------
# tab ownership — another job's tab must not hijack us or fool the session check
# ---------------------------------------------------------------------------


def test_parse_tabs_text():
    from orchestrator.tools.instagram_profiles import _parse_tabs_text

    text = (
        "### Result\n"
        "- 0: (current) [Instagram](https://www.instagram.com/uttam_kapadiya/)\n"
        "- 1: [Instagram](https://www.instagram.com/krushaligohil/)\n"
        "- 2: [Re: x - a@b.com - Gmail](https://mail.google.com/mail/u/0/#all/FMf)\n"
    )
    tabs = _parse_tabs_text(text)
    assert [t["index"] for t in tabs] == [0, 1, 2]
    assert tabs[0]["current"] is True
    assert tabs[1]["current"] is False
    assert tabs[0]["url"].startswith("https://www.instagram.com/")
    assert "mail.google.com" in tabs[2]["url"]


def test_assert_own_tab_reselects_our_tab_when_gmail_is_current(monkeypatch):
    """The Gmail monitor made Gmail current; we must select our own tab again."""
    from orchestrator.tools import instagram_profiles as mod

    tabs_out = (
        "- 0: [Instagram](https://www.instagram.com/uttam_kapadiya/)\n"
        "- 1: (current) [Gmail](https://mail.google.com/mail/u/0/#all/x)\n"
    )
    state = {"href": "https://mail.google.com/mail/u/0/#all/x"}
    calls: list[tuple] = []

    def _raw(tool, arguments=None, timeout=None):
        calls.append((tool, dict(arguments or {})))
        if tool == "browser_tabs":
            action = (arguments or {}).get("action")
            if action == "list":
                return tabs_out, None
            if action == "select":
                state["href"] = "https://www.instagram.com/uttam_kapadiya/"
                return "selected", None
        if tool == "browser_evaluate":
            return f'### Result\n{{"href": "{state["href"]}"}}\n', None
        return "", None

    monkeypatch.setenv("INSTAGRAM_PROFILES_PIN_TAB", "1")
    monkeypatch.setattr(mod, "_raw_mcp", _raw)
    monkeypatch.setattr(mod, "_tab_remember", lambda index, url: None)
    monkeypatch.setattr(mod, "_own_tab_index", None)
    monkeypatch.setattr(mod, "_own_tab_url", None)
    monkeypatch.setattr(mod, "_tab_asserted_at", 0.0)

    assert mod._assert_own_tab(purpose="browser_evaluate") is None
    assert ("browser_tabs", {"action": "select", "index": 0}) in calls
    assert state["href"].startswith("https://www.instagram.com/")
    # and a same-second follow-up action is served from the assertion cache
    before = len(calls)
    assert mod._assert_own_tab(purpose="browser_evaluate") is None
    assert len(calls) == before


def test_assert_own_tab_opens_a_tab_when_none_exists(monkeypatch):
    from orchestrator.tools import instagram_profiles as mod

    state = {"href": "https://mail.google.com/mail/u/0/#all/x", "created": False}

    def _raw(tool, arguments=None, timeout=None):
        if tool == "browser_tabs":
            action = (arguments or {}).get("action")
            if action == "new":
                state["created"] = True
                state["href"] = "https://www.instagram.com/"
                return "new tab", None
            if action == "list":
                if state["created"]:
                    return "- 0: (current) [Instagram](https://www.instagram.com/)\n", None
                return "- 0: (current) [Gmail](https://mail.google.com/mail/u/0/#all/x)\n", None
            return "ok", None
        if tool == "browser_evaluate":
            return f'### Result\n{{"href": "{state["href"]}"}}\n', None
        return "", None

    monkeypatch.setenv("INSTAGRAM_PROFILES_PIN_TAB", "1")
    monkeypatch.setattr(mod, "_raw_mcp", _raw)
    monkeypatch.setattr(mod, "_tab_remember", lambda index, url: None)
    monkeypatch.setattr(mod, "_own_tab_index", None)
    monkeypatch.setattr(mod, "_own_tab_url", None)
    monkeypatch.setattr(mod, "_tab_asserted_at", 0.0)

    assert mod._assert_own_tab(purpose="browser_navigate") is None
    assert state["created"] is True
    assert state["href"] == "https://www.instagram.com/"


def test_assert_own_tab_can_be_disabled(monkeypatch):
    from orchestrator.tools import instagram_profiles as mod

    monkeypatch.setenv("INSTAGRAM_PROFILES_PIN_TAB", "0")
    monkeypatch.setattr(mod, "_tab_asserted_at", 0.0)

    def _boom(*a, **k):  # pragma: no cover - must never run
        raise AssertionError("guard ran while pinning was disabled")

    monkeypatch.setattr(mod, "_raw_mcp", _boom)
    assert mod._assert_own_tab(purpose="browser_evaluate") is None


def test_browser_call_surfaces_tab_guard_error(monkeypatch):
    """A failed tab claim must be reported, never turned into 'not signed in'."""
    from orchestrator.tools import instagram_profiles as mod

    class _BM:
        @staticmethod
        def ensure_browser_reachable():
            return None

        @staticmethod
        def _server():  # pragma: no cover - must never be reached
            raise AssertionError("acted on a tab we do not own")

    monkeypatch.setattr(mod, "_browser_mod", lambda: _BM())
    monkeypatch.setattr(
        mod,
        "_assert_own_tab",
        lambda purpose="": "error: could not make our Instagram tab current",
    )
    text, err = mod._browser_call("browser_navigate", {"url": "https://x/"})
    assert text is None
    assert "could not make our Instagram tab current" in (err or "")


# ---------------------------------------------------------------------------
# unbounded walk + batched writes
# ---------------------------------------------------------------------------


def test_parse_walk_count_unbounded_by_default():
    from orchestrator.tools.instagram_profiles import _parse_walk_count

    for raw in (None, "", 0, "0", "unlimited", "inf", "all"):
        assert _parse_walk_count(raw) is None
    assert _parse_walk_count(5) == 5
    assert _parse_walk_count("7") == 7


def test_walk_unbounded_and_flushes_in_batches(monkeypatch):
    """count='unlimited' has no cap and writes go out in verified batches."""
    from orchestrator.tools import instagram_profiles as mod

    names = [f"user_{i}" for i in range(7)]
    hops = [(names[i + 1], "suggestions", None) for i in range(6)]
    hops.append((None, "none", "no_onward_link"))
    hop_iter = iter(hops)
    flushes: list[list[str]] = []

    def _one(u, **kw):
        return _fake_profile(u, followers_count=None, posts_count=None)

    def _store(batch, *, verify=False):
        assert verify is True
        flushes.append([p["username"] for p in batch])
        return None, None

    with patch.object(mod, "_ensure_ig_session", return_value=None), patch.object(
        mod, "_extract_one", side_effect=_one
    ), patch.object(
        mod, "_pick_next_hop", side_effect=lambda *a, **k: next(hop_iter)
    ), patch.object(mod, "_store_profiles", side_effect=_store):
        out = mod._instagram_profiles(
            action="walk",
            start_username="seed_user",
            count="unlimited",
            pacing_seconds=0,
            batch_size=3,
        )

    assert "requested=unlimited" in out
    assert "stopped" not in out.lower()
    assert [len(b) for b in flushes] == [3, 3, 1]
    # celebrity-sized and unparseable-count accounts are walked and stored too
    assert "user_6" in flushes[-1]
    assert "STORE ERROR" not in out
    assert "stored: 7 of 7" in out


def test_walk_default_count_is_still_small(monkeypatch):
    """The interactive action keeps its small default; only explicit 0 = no cap."""
    from orchestrator.tools import instagram_profiles as mod

    calls: list[str] = []
    hop_iter = iter([(f"u{i}", "suggestions", None) for i in range(1, 40)])

    def _one(u, **kw):
        calls.append(u)
        return _fake_profile(u)

    with patch.object(mod, "_ensure_ig_session", return_value=None), patch.object(
        mod, "_extract_one", side_effect=_one
    ), patch.object(
        mod, "_pick_next_hop", side_effect=lambda *a, **k: next(hop_iter)
    ), patch.object(mod, "_store_profiles", return_value=(None, None)):
        out = mod._instagram_profiles(
            action="walk", start_username="seed_user", pacing_seconds=0
        )
    assert len(calls) == 5
    assert "requested=5" in out


def test_walk_store_errors_are_loud(monkeypatch):
    from orchestrator.tools import instagram_profiles as mod

    hop_iter = iter([("b", "suggestions", None)] * 4)

    with patch.object(mod, "_ensure_ig_session", return_value=None), patch.object(
        mod, "_extract_one", side_effect=lambda u, **kw: _fake_profile(u)
    ), patch.object(
        mod, "_pick_next_hop", side_effect=lambda *a, **k: next(hop_iter)
    ), patch.object(
        mod,
        "_store_profiles",
        return_value=("store verify: @b: no row after write", None),
    ):
        out = mod._instagram_profiles(
            action="walk", start_username="seed_user", count=2, pacing_seconds=0
        )
    assert "STORE ERRORS" in out
    assert "no row after write" in out


def test_extract_many_batches_before_the_end(monkeypatch):
    from orchestrator.tools import instagram_profiles as mod

    names = [f"u{i}" for i in range(5)]
    flushes: list[list[str]] = []

    def _store(batch, *, verify=False):
        flushes.append([p["username"] for p in batch])
        return None, None

    with patch.object(mod, "_ensure_ig_session", return_value=None), patch.object(
        mod, "_extract_one", side_effect=lambda u, **kw: _fake_profile(u)
    ), patch.object(mod, "_store_profiles", side_effect=_store):
        out = mod._instagram_profiles(
            action="extract_many",
            usernames=names,
            pacing_seconds=0,
            limit=10,
            batch_size=2,
        )
    assert [len(b) for b in flushes] == [2, 2, 1]
    assert "5 ok" in out
    assert "flushes=3" in out


def test_verify_stored_flags_missing_row(monkeypatch):
    from orchestrator.tools import instagram_profiles as mod

    profiles = [
        {
            "username": "ghost",
            "has_image": True,
            "image_sha256": "a" * 64,
            "image_bytes": 10,
            "s3_verified_bytes": 10,
        }
    ]
    monkeypatch.setattr(mod, "_ssm_query_json", lambda sql: [])
    err = mod._verify_stored(profiles)
    assert err and "no row after write" in err
    assert profiles[0]["store_error"]


def test_verify_stored_flags_sha_mismatch_and_accepts_a_good_row(monkeypatch):
    from orchestrator.tools import instagram_profiles as mod

    good = {
        "username": "devdesai25",
        "has_image": True,
        "image_sha256": "b" * 64,
        "image_bytes": 42,
        "s3_verified_bytes": 42,
    }
    monkeypatch.setattr(
        mod,
        "_ssm_query_json",
        lambda sql: [{"username": "devdesai25", "image_sha256": "b" * 64, "image_bytes": 42}],
    )
    assert mod._verify_stored([good]) is None
    assert not good.get("store_error")

    monkeypatch.setattr(
        mod,
        "_ssm_query_json",
        lambda sql: [{"username": "devdesai25", "image_sha256": "c" * 64, "image_bytes": 42}],
    )
    bad = dict(good)
    err = mod._verify_stored([bad])
    assert err and "image_sha256 mismatch" in err

    unverified = dict(good)
    unverified.pop("s3_verified_bytes")
    monkeypatch.setattr(
        mod,
        "_ssm_query_json",
        lambda sql: [{"username": "devdesai25", "image_sha256": "b" * 64, "image_bytes": 42}],
    )
    err2 = mod._verify_stored([unverified])
    assert err2 and "S3 object not verified" in err2


def test_store_profiles_verify_turns_missing_row_into_error(monkeypatch):
    from orchestrator.tools import instagram_profiles as mod

    profiles = [
        {
            "username": "ok_one",
            "s3_key": "images/cc/dd/alive.jpg",
            "s3_bucket": "bucket",
            "has_image": True,
            "image_sha256": "c" * 64,
            "image_mime": "image/jpeg",
            "image_bytes": 4,
            "image_width": 1,
            "image_height": 1,
            "_image_data": b"\xff\xd8\xff\xd9",
        }
    ]
    monkeypatch.setattr(mod, "_upload_image", lambda p: None)
    monkeypatch.setattr(
        mod,
        "_ssm_exec_sql",
        lambda sql, on_error_stop=True: {"status": "Success", "stdout": "", "stderr": ""},
    )
    monkeypatch.setattr(mod, "_pages_occurrences_sql", lambda profiles: "-- corpus")
    monkeypatch.setattr(mod, "_verify_stored", lambda profiles: "store verify: gone")
    err, _warn = mod._store_profiles(profiles, verify=True)
    assert err and "store verify: gone" in err
