"""Hermetic tests for browser_vision — no live browser or vision API."""

from __future__ import annotations

import base64
import os
import time
from pathlib import Path

import pytest

from orchestrator import mcp_client
from orchestrator.tools import browser_mcp, browser_vision as bv
from orchestrator.tools.registry import all_schemas, parallel_safe


# Tiny valid 1x1 PNG
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


class _FakeServer:
    def __init__(self, *, screenshot_outcome=None, evaluate_text=None, raise_on=None):
        self.screenshot_outcome = screenshot_outcome
        self.evaluate_text = evaluate_text or (
            '### Result\n{"url": "https://example.com/app", "title": "Demo App"}'
        )
        self.raise_on = raise_on
        self.calls: list[tuple[str, dict]] = []

    def call(self, name, arguments=None, timeout=None):
        arguments = arguments or {}
        self.calls.append((name, dict(arguments)))
        if self.raise_on == name:
            raise mcp_client.MCPServerError("mcp down")
        if name == "browser_take_screenshot":
            if self.screenshot_outcome is not None:
                return self.screenshot_outcome
            return mcp_client.CallOutcome(text="ok", is_error=False)
        if name == "browser_evaluate":
            return mcp_client.CallOutcome(text=self.evaluate_text, is_error=False)
        raise AssertionError(f"unexpected tool: {name}")


# ------------------------------------------------------------- pure helpers


def test_default_question_when_blank():
    assert bv._resolve_question("") == bv._DEFAULT_QUESTION
    assert bv._resolve_question("   ") == bv._DEFAULT_QUESTION
    assert bv._resolve_question(None) == bv._DEFAULT_QUESTION  # type: ignore[arg-type]


def test_custom_question_preserved():
    q = "what does this error dialog say and what should I do?"
    assert bv._resolve_question(q) == q


def test_screenshot_filename_is_absolute_under_output_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_mcp, "_OUTPUT_DIR", tmp_path)
    name = bv._screenshot_filename()
    assert os.path.isabs(name)
    p = Path(name)
    assert p.parent == tmp_path
    assert p.name.startswith("browser_vision_")
    assert p.name.endswith(".png")
    # timestamp integer in the middle
    mid = p.name[len("browser_vision_") : -len(".png")]
    assert mid.isdigit()
    assert abs(int(mid) - int(time.time())) < 5


def test_screenshot_args_viewport_default():
    args = bv._screenshot_args("browser_vision_1.png", full_page=False)
    assert args == {"filename": "browser_vision_1.png", "scale": "css"}
    assert "fullPage" not in args


def test_screenshot_args_full_page():
    args = bv._screenshot_args("browser_vision_1.png", full_page=True)
    assert args == {
        "filename": "browser_vision_1.png",
        "scale": "css",
        "fullPage": True,
    }


def test_screenshot_args_passes_absolute_filename_through(tmp_path):
    abs_name = str(tmp_path / "browser_vision_1.png")
    args = bv._screenshot_args(abs_name, full_page=False)
    assert args["filename"] == abs_name
    assert args["scale"] == "css"


def test_find_screenshot_resolves_relative_path_in_text(tmp_path, monkeypatch):
    """Playwright MCP prints cwd-relative markdown links; resolve against cwd."""
    monkeypatch.setattr(browser_mcp, "_OUTPUT_DIR", tmp_path / "unused_primary")
    # Mimic Playwright's "../../../.aanya/browser/x.png" form, but entirely
    # under tmp_path so the test never writes outside the fixture.
    cwd = tmp_path / "a" / "b" / "c"
    cwd.mkdir(parents=True)
    monkeypatch.chdir(cwd)
    target = tmp_path / ".aanya" / "browser" / "browser_vision_rel_test.png"
    target.parent.mkdir(parents=True)
    target.write_bytes(_PNG)
    rel = Path("../../../.aanya/browser/browser_vision_rel_test.png")
    assert (cwd / rel).resolve() == target.resolve()
    outcome = mcp_client.CallOutcome(
        text=f"[Screenshot of viewport]({rel.as_posix()})",
        is_error=False,
        files=[],
    )
    found = bv._find_screenshot("browser_vision_missing.png", outcome)
    assert found is not None
    assert found.resolve() == target.resolve()
    assert found.is_file()


def test_parse_page_meta_from_wrapped_json():
    url, title = bv._parse_page_meta(
        '### Result\n{"url": "https://x.test/y", "title": "Hello"}'
    )
    assert url == "https://x.test/y"
    assert title == "Hello"


def test_parse_page_meta_garbage():
    assert bv._parse_page_meta("not json") == (None, None)


# ------------------------------------------------------------- registration


def test_registered_in_browser_family():
    from orchestrator.tools.registry import families

    schemas = {s["name"]: s for s in all_schemas()}
    assert "browser_vision" in schemas
    assert parallel_safe("browser_vision") is False
    assert families().get("browser_vision") == "browser"
    props = schemas["browser_vision"]["parameters"]["properties"]
    assert set(props) == {"question", "full_page", "device"}  # device: any connected machine by name
    assert schemas["browser_vision"]["parameters"]["required"] == []


# ------------------------------------------------------------- end-to-end (mocked)


@pytest.fixture
def out_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_mcp, "_OUTPUT_DIR", tmp_path)
    return tmp_path


def _stub_reachable(monkeypatch, err=None):
    monkeypatch.setattr(browser_mcp, "ensure_browser_reachable", lambda wait=20.0: err)


def test_browser_not_reachable_returns_connect_error(monkeypatch):
    """Concrete request 1 edge: browser down → browser_connect guidance."""
    msg = (
        "error: the automation browser (Google Chrome) is running but "
        "http://127.0.0.1:9222 is not answering. Call browser_connect with relaunch=true "
        "to restart it."
    )
    _stub_reachable(monkeypatch, msg)
    out = bv._browser_vision()
    assert out == msg
    assert "browser_connect" in out


def test_describe_rendered_ui(monkeypatch, out_dir):
    """Concrete request 2: what does the page look like / dialogs & popups."""
    _stub_reachable(monkeypatch)
    server = _FakeServer()

    def _call(name, arguments=None, timeout=None):
        outcome = server.call(name, arguments, timeout)
        if name == "browser_take_screenshot":
            (out_dir / arguments["filename"]).write_bytes(_PNG)
        return outcome

    monkeypatch.setattr(browser_mcp, "_server", lambda: type("S", (), {"call": staticmethod(_call)})())

    captured = {}

    def _fake_analyze(image_b64, question, context=None):
        captured["question"] = question
        captured["context"] = context
        captured["image_b64"] = image_b64
        return (
            "The page shows a blue header, a login form with email/password fields, "
            "and a cookie-consent dialog overlaying the bottom of the viewport."
        )

    monkeypatch.setattr(bv, "analyze", _fake_analyze)

    q = (
        "describe the rendered UI including any dialogs or popups I can't see "
        "in the snapshot"
    )
    out = bv._browser_vision(question=q)
    assert "cookie-consent" in out.lower() or "login form" in out.lower()
    assert captured["question"] == q
    assert "automation browser" in (captured["context"] or "").lower()
    assert "https://example.com/app" in (captured["context"] or "")
    # screenshot cleaned up
    leftovers = list(out_dir.glob("browser_vision_*.png"))
    assert leftovers == []


def test_error_dialog_question(monkeypatch, out_dir):
    """Concrete request 3: accessibility snapshot misses the error — ask vision."""
    _stub_reachable(monkeypatch)
    server = _FakeServer()

    def _call(name, arguments=None, timeout=None):
        outcome = server.call(name, arguments, timeout)
        if name == "browser_take_screenshot":
            (out_dir / arguments["filename"]).write_bytes(_PNG)
            assert arguments["scale"] == "css"
            assert "fullPage" not in arguments
        return outcome

    monkeypatch.setattr(browser_mcp, "_server", lambda: type("S", (), {"call": staticmethod(_call)})())
    monkeypatch.setattr(
        bv,
        "analyze",
        lambda *a, **k: (
            "The red error dialog says 'Session expired — please sign in again'. "
            "Click the Sign in button to continue."
        ),
    )
    out = bv._browser_vision(
        question="what does this error dialog say and what should I do?"
    )
    assert "Session expired" in out
    assert "Sign in" in out


def test_cookie_consent_or_captcha(monkeypatch, out_dir):
    """Concrete request 4: is a cookie-consent / captcha actually rendering?"""
    _stub_reachable(monkeypatch)

    def _call(name, arguments=None, timeout=None):
        if name == "browser_take_screenshot":
            (out_dir / arguments["filename"]).write_bytes(_PNG)
            return mcp_client.CallOutcome(text="ok", is_error=False)
        if name == "browser_evaluate":
            return mcp_client.CallOutcome(
                text='{"url":"https://jobs.example/apply","title":"Apply"}',
                is_error=False,
            )
        raise AssertionError(name)

    monkeypatch.setattr(browser_mcp, "_server", lambda: type("S", (), {"call": staticmethod(_call)})())
    monkeypatch.setattr(
        bv,
        "analyze",
        lambda *a, **k: (
            "Yes — a cookie consent banner is visible at the bottom with Accept All / "
            "Reject buttons. No captcha is currently rendered."
        ),
    )
    out = bv._browser_vision(
        question="Is there a cookie-consent popup or a captcha actually rendering on this page right now?"
    )
    assert "cookie" in out.lower()
    assert "captcha" in out.lower()


def test_full_page_passes_fullPage_flag(monkeypatch, out_dir):
    _stub_reachable(monkeypatch)
    seen = {}

    def _call(name, arguments=None, timeout=None):
        if name == "browser_take_screenshot":
            seen.update(arguments or {})
            (out_dir / arguments["filename"]).write_bytes(_PNG)
            return mcp_client.CallOutcome(text="ok", is_error=False)
        return mcp_client.CallOutcome(text="{}", is_error=False)

    monkeypatch.setattr(browser_mcp, "_server", lambda: type("S", (), {"call": staticmethod(_call)})())
    monkeypatch.setattr(bv, "analyze", lambda *a, **k: "full page layout described")
    out = bv._browser_vision(full_page=True)
    assert out == "full page layout described"
    assert seen.get("fullPage") is True
    assert seen.get("scale") == "css"


def test_screenshot_mcp_error(monkeypatch):
    _stub_reachable(monkeypatch)
    server = _FakeServer(
        screenshot_outcome=mcp_client.CallOutcome(
            text="error: page closed", is_error=True
        )
    )
    monkeypatch.setattr(browser_mcp, "_server", lambda: server)
    out = bv._browser_vision()
    assert out.startswith("error:")
    assert "page closed" in out


def test_mcp_server_unavailable(monkeypatch):
    _stub_reachable(monkeypatch)
    server = _FakeServer(raise_on="browser_take_screenshot")
    monkeypatch.setattr(browser_mcp, "_server", lambda: server)
    out = bv._browser_vision()
    assert out.startswith("error: browser automation unavailable:")


def test_missing_screenshot_file(monkeypatch, out_dir):
    _stub_reachable(monkeypatch)

    def _call(name, arguments=None, timeout=None):
        # Deliberately do NOT write the PNG
        if name == "browser_take_screenshot":
            return mcp_client.CallOutcome(text="ok", is_error=False, files=[])
        return mcp_client.CallOutcome(text="{}", is_error=False)

    monkeypatch.setattr(browser_mcp, "_server", lambda: type("S", (), {"call": staticmethod(_call)})())
    out = bv._browser_vision()
    assert out.startswith("error: screenshot file missing")
    assert str(out_dir) in out


def test_finds_screenshot_via_outcome_files(monkeypatch, out_dir, tmp_path):
    _stub_reachable(monkeypatch)
    alt = tmp_path / "mcp_saved.png"
    alt.write_bytes(_PNG)

    def _call(name, arguments=None, timeout=None):
        if name == "browser_take_screenshot":
            return mcp_client.CallOutcome(
                text=f"[image saved to {alt}]",
                is_error=False,
                files=[str(alt)],
            )
        return mcp_client.CallOutcome(text="{}", is_error=False)

    monkeypatch.setattr(browser_mcp, "_server", lambda: type("S", (), {"call": staticmethod(_call)})())
    monkeypatch.setattr(bv, "analyze", lambda *a, **k: "found via files list")
    out = bv._browser_vision()
    assert out == "found via files list"
    assert not alt.exists()  # cleaned up


def test_analyze_error_passed_through(monkeypatch, out_dir):
    _stub_reachable(monkeypatch)

    def _call(name, arguments=None, timeout=None):
        if name == "browser_take_screenshot":
            (out_dir / arguments["filename"]).write_bytes(_PNG)
            return mcp_client.CallOutcome(text="ok", is_error=False)
        return mcp_client.CallOutcome(text="{}", is_error=False)

    monkeypatch.setattr(browser_mcp, "_server", lambda: type("S", (), {"call": staticmethod(_call)})())
    err = (
        "error: couldn't analyze the screenshot (no key). This usually means no "
        "vision-capable provider is available — set VISION_PROVIDER/VISION_MODEL."
    )
    monkeypatch.setattr(bv, "analyze", lambda *a, **k: err)
    out = bv._browser_vision(question="describe the page")
    assert out == err


def test_default_question_used_when_omitted(monkeypatch, out_dir):
    """Concrete request 1/2 with no question → detailed default description prompt."""
    _stub_reachable(monkeypatch)
    seen_q = {}

    def _call(name, arguments=None, timeout=None):
        if name == "browser_take_screenshot":
            (out_dir / arguments["filename"]).write_bytes(_PNG)
            return mcp_client.CallOutcome(text="ok", is_error=False)
        return mcp_client.CallOutcome(text="{}", is_error=False)

    monkeypatch.setattr(browser_mcp, "_server", lambda: type("S", (), {"call": staticmethod(_call)})())

    def _fake_analyze(image_b64, question, context=None):
        seen_q["q"] = question
        return "A blank white page with a centered logo."

    monkeypatch.setattr(bv, "analyze", _fake_analyze)
    out = bv._browser_vision()
    assert seen_q["q"] == bv._DEFAULT_QUESTION
    assert "logo" in out.lower()
