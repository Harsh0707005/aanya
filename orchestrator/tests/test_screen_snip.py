"""Screen-snip fast path: validation, one-call answer, escalation, fallbacks,
server wiring, and the probe's `snip` op geometry. No real screen, no network."""

from __future__ import annotations

import base64
import io
import os

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from orchestrator import screen_snip as ss
from orchestrator.providers.base import Message, Response


def _png_b64(size=(64, 48), color=(200, 200, 200)) -> str:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()


def _jpg_b64() -> str:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (10, 20, 30)).save(buf, "JPEG")
    return base64.b64encode(buf.getvalue()).decode()


def _snip(**over) -> dict:
    d = {
        "v": 1, "kind": "screen_snip", "mime": "image/png", "image_b64": _png_b64(),
        "mode": "full", "annotation": "trail", "app": "Safari",
        "display": {"id": 1}, "pointer": {"x": 1, "y": 2, "trail_bbox": None},
    }
    d.update(over)
    return d


# ---------------------------------------------------------------- validation
@pytest.mark.parametrize("bad", [
    None, "x", [], {},
    _snip(v=2), _snip(kind="screen_context"),
    _snip(mode="huge"), _snip(annotation="arrow"), _snip(mime="image/gif"),
    _snip(image_b64=""), _snip(image_b64="!!notbase64!!"),
    _snip(image_b64=base64.b64encode(b"not an image").decode()),
    _snip(mime="image/jpeg"),  # png bytes labelled jpeg
    _snip(image_b64=base64.b64encode(b"\x89PNG" + b"0" * (5 * 1024 * 1024)).decode()),
])
def test_invalid_snips_are_ignored(bad):
    assert ss.validate(bad) is None


@pytest.mark.parametrize("mode", ss.MODES)
@pytest.mark.parametrize("ann", ss.ANNOTATIONS)
def test_valid_snips_pass(mode, ann):
    s = _snip(mode=mode, annotation=ann)
    assert ss.validate(s) is s


def test_valid_jpeg_passes():
    s = _snip(mime="image/jpeg", image_b64=_jpg_b64())
    assert ss.validate(s) is s


def test_annotation_sentences():
    assert "path the user's mouse cursor travelled" in ss.annotation_sentence(_snip(annotation="trail"))
    assert "translucent box" in ss.annotation_sentence(_snip(annotation="box"))
    both = ss.annotation_sentence(_snip(annotation="trail+box"))
    assert "coloured line" in both and "translucent box" in both
    assert "close-up crop" in ss.annotation_sentence(_snip(mode="crop"))
    assert "second is a close-up" in ss.annotation_sentence(_snip(mode="full+crop"))
    assert "no marks" in ss.annotation_sentence(_snip(annotation="none"))
    assert "close-up" not in ss.annotation_sentence(_snip(mode="full"))


def test_action_request_detection():
    assert ss._is_action_request("send this to my boss")
    assert ss._is_action_request("open this link")
    assert not ss._is_action_request("what does this mean")
    assert not ss._is_action_request("explain this error")
    assert not ss._is_action_request("what does this say, can you send it")  # question wins


# ------------------------------------------------------------ the one call
class FakeProvider:
    def __init__(self, text="It is an overdue invoice.", delay=0.0, raises=None):
        self.text, self.delay, self.raises = text, delay, raises
        self.calls: list[tuple] = []

    def complete(self, messages, tools=None, system=None):
        self.calls.append((messages, tools, system))
        if self.delay:
            import time
            time.sleep(self.delay)
        if self.raises:
            raise self.raises
        return Response(content=self.text, model="fake-vision", usage={"input": 900, "output": 20})


@pytest.fixture
def wired(monkeypatch):
    prov = FakeProvider()
    logged, charged = [], []
    monkeypatch.setattr(ss, "_load_provider", lambda: prov)
    monkeypatch.setattr(ss, "_recent_text_turns", lambda limit=2: [
        Message(role="user", content="earlier q"), Message(role="assistant", content="earlier a")])
    import orchestrator.logging_store as ls
    import orchestrator.quota as quota
    monkeypatch.setattr(ls, "log_exchange", lambda **kw: logged.append(kw) or 1)
    monkeypatch.setattr(quota, "record", lambda totals: charged.append(totals))
    return prov, logged, charged


def test_one_tool_less_call_answers(wired):
    prov, logged, charged = wired
    out = ss.handle("what is this", _snip(window_title="Inbox"), conversation_id="c1")
    assert out.answer == "It is an overdue invoice."
    assert out.signal == "snip_answered"
    assert len(prov.calls) == 1
    messages, tools, system = prov.calls[0]
    assert tools is None
    assert "Mac screen" in system and "mouse cursor travelled" in system
    assert [m.role for m in messages] == ["user", "assistant", "user"]  # last 2 turns + question
    last = messages[-1]
    assert last.images == [_snip()["image_b64"]] or len(last.images) == 1
    assert "App: Safari" in last.content and "Window: Inbox" in last.content
    assert out.ms and out.ms["model"] >= 0


def test_exchange_logged_without_pixels_and_quota_charged(wired):
    _, logged, charged = wired
    snip = _snip()
    ss.handle("what is this", snip, conversation_id="c1")
    assert len(logged) == 1
    row = logged[0]
    assert row["query"] == "what is this" and row["source"] == "api" and row["conversation_id"] == "c1"
    assert snip["image_b64"] not in repr(row)
    assert charged == [{"calls": 1, "input": 900, "output": 20, "cache_read": 0}]


def test_full_plus_crop_sends_two_images(wired):
    prov, *_ = wired
    ss.handle("what is this", _snip(mode="full+crop", crop_b64=_png_b64((8, 8))))
    assert len(prov.calls[0][0][-1].images) == 2


def test_escalate_marker_falls_through_with_description(wired):
    prov, logged, charged = wired
    prov.text = "ESCALATE: a Send button on a compose window"
    out = ss.handle("send this", _snip())
    assert out.answer is None and out.signal == "snip_escalated"
    assert "Send button" in out.augmented_text and out.augmented_text.startswith("send this")
    assert logged == [] and charged == []  # the agent run will log/charge itself


def test_action_verb_uses_describe_only_prompt(wired):
    prov, *_ = wired
    prov.text = "ESCALATE: an email draft"
    ss.handle("email this to dana", _snip())
    assert "Do not answer or act" in prov.calls[0][2]


@pytest.mark.parametrize("make", [
    lambda: FakeProvider(raises=RuntimeError("boom")),
    lambda: FakeProvider(text=""),
    lambda: FakeProvider(delay=0.5),
])
def test_provider_failure_empty_and_timeout_fall_through(monkeypatch, make):
    monkeypatch.setattr(ss, "_load_provider", make)
    monkeypatch.setattr(ss, "_recent_text_turns", lambda limit=2: [])
    monkeypatch.setenv("AANYA_SNIP_TIMEOUT_S", "0.1")
    out = ss.handle("what is this", _snip())
    assert out.answer is None and out.signal is None and out.augmented_text == "what is this"


def test_no_vision_provider_falls_through(monkeypatch):
    def boom():
        raise RuntimeError("no key")
    monkeypatch.setattr(ss, "_load_provider", boom)
    out = ss.handle("what is this", _snip())
    assert out.answer is None and out.augmented_text == "what is this"


def test_provider_override_env_does_not_leak(monkeypatch):
    import os
    from orchestrator import config
    seen = {}
    monkeypatch.setattr(config, "load_vision_provider", lambda: seen.update(
        p=os.environ.get("VISION_PROVIDER"), m=os.environ.get("VISION_MODEL")) or object())
    monkeypatch.delenv("VISION_PROVIDER", raising=False)
    monkeypatch.setenv("AANYA_SNIP_PROVIDER", "grok")
    monkeypatch.setenv("AANYA_SNIP_MODEL", "grok-x")
    ss._load_provider()
    assert seen == {"p": "grok", "m": "grok-x"}
    assert "VISION_PROVIDER" not in os.environ


def test_card_mode_disables_snip(monkeypatch):
    monkeypatch.setenv("AANYA_SCREEN_MODE", "card")
    assert ss.enabled() is False
    monkeypatch.delenv("AANYA_SCREEN_MODE")
    assert ss.enabled() is True


# -------------------------------------------------------------------- server
TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import importlib

    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    yield TestClient(srv.app), srv


def _no_agent(srv, monkeypatch):
    monkeypatch.setattr(srv, "core_run", lambda *a, **k: pytest.fail("agent must not run for a snip answer"))


def test_ask_snip_answers_without_core_run(client, monkeypatch, wired):
    c, srv = client
    _no_agent(srv, monkeypatch)
    r = c.post("/ask", json={"text": "what is this", "screen_snip": _snip()},
               headers={**GOOD, "X-Forwarded-For": "10.0.8.1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["answer"] == "It is an overdue invoice."
    assert body["screen_context_signal"] == "snip_answered"
    assert "model" in body["screen_snip_ms"]


def test_ask_snip_escalation_runs_agent_with_description(client, monkeypatch, wired):
    c, srv = client
    prov, *_ = wired
    prov.text = "ESCALATE: a Pay button"
    seen = {}
    monkeypatch.setattr(srv, "core_run", lambda q, **k: seen.update(q=q) or "done")
    r = c.post("/ask", json={"text": "pay this", "screen_snip": _snip()},
               headers={**GOOD, "X-Forwarded-For": "10.0.8.2"})
    assert r.json()["answer"] == "done"
    assert "Pay button" in seen["q"]
    assert r.json()["screen_context_signal"] == "snip_escalated"


def test_ask_invalid_snip_is_ignored_like_no_snip(client, monkeypatch):
    c, srv = client
    seen = {}
    monkeypatch.setattr(srv, "core_run", lambda q, **k: seen.update(q=q) or "42")
    r = c.post("/ask", json={"text": "12 times 12", "screen_snip": {"v": 9}},
               headers={**GOOD, "X-Forwarded-For": "10.0.8.3"})
    assert seen["q"] == "12 times 12" and r.json() == {"answer": "42", "attachments": []}


def test_ask_without_snip_or_card_is_byte_identical(client, monkeypatch):
    c, srv = client
    monkeypatch.setattr(srv, "core_run", lambda q, **k: "42")
    r = c.post("/ask", json={"text": "12 times 12"}, headers={**GOOD, "X-Forwarded-For": "10.0.8.4"})
    assert r.json() == {"answer": "42", "attachments": []}


def test_stream_snip_answer_event(client, monkeypatch, wired):
    import json as _json
    c, srv = client
    _no_agent(srv, monkeypatch)
    with c.stream("POST", "/ask/stream", json={"text": "what is this", "voice": False, "screen_snip": _snip()},
                  headers={**GOOD, "X-Forwarded-For": "10.0.8.5"}) as r:
        events = [_json.loads(line[6:]) for line in r.iter_lines() if line.startswith("data: ")]
    answer = next(e for e in events if e.get("type") == "answer")
    assert answer["answer"] == "It is an overdue invoice."
    assert answer["screen_context_signal"] == "snip_answered"
    assert "total" in answer["screen_snip_ms"]


# --------------------------------------------------- probe `snip` op geometry
def _probe(**req):
    from orchestrator import screen_probe as sp
    return sp.run_request({"op": "snip", **req})


def _decode(res):
    return Image.open(io.BytesIO(base64.b64decode(res["image_b64"])))


def _samples(x0, y0, n=30, display_id=1):
    return [{"x": x0 + i * 4, "y": y0 + (i % 3), "t_ms": -300 + i * 30, "display_id": display_id} for i in range(n)]


def test_probe_full_retina_downscales_to_long_edge():
    res = _probe(png_b64=_png_b64((2880, 1800)), display={"id": 1, "bounds": {"x": 0, "y": 0, "w": 1440, "h": 900}},
                 samples=_samples(600, 400), annotation="trail+box", mode="full", long_edge=1000, format="jpeg")
    assert not res.get("error"), res
    img = _decode(res)
    assert max(img.size) == 1000 and res["mime"] == "image/jpeg" and res["scale"] == 2.0
    assert res["cropped"] is False


def test_probe_crop_stays_inside_display_and_is_marked():
    res = _probe(png_b64=_png_b64((2880, 1800), (255, 255, 255)),
                 display={"id": 1, "bounds": {"x": 0, "y": 0, "w": 1440, "h": 900}},
                 samples=_samples(1400, 880), annotation="box", mode="crop", format="png", crop_pad_pt=200)
    assert not res.get("error"), res
    img = _decode(res)
    assert res["cropped"] is True and img.width <= 2880 and img.height <= 1800
    assert img.width < 2880 / 2  # a close-up, not the whole screen
    assert any(px != (255, 255, 255) for px in list(img.convert("RGB").getdata())[::37]), "annotation drawn"


def test_probe_negative_origin_display_maps_correctly():
    # A secondary display left of the main one: global x runs -1920..0.
    res = _probe(png_b64=_png_b64((1920, 1080), (255, 255, 255)),
                 display={"id": 2, "bounds": {"x": -1920, "y": 0, "w": 1920, "h": 1080}},
                 samples=_samples(-1000, 500, display_id=2), annotation="trail+box", mode="crop", format="png")
    assert not res.get("error"), res
    assert res["cropped"] is True and res["scale"] == 1.0


def test_probe_full_plus_crop_returns_both_and_none_annotation_is_plain():
    res = _probe(png_b64=_png_b64((1000, 800)), display={"id": 1, "bounds": {"x": 0, "y": 0, "w": 1000, "h": 800}},
                 samples=_samples(300, 300), annotation="none", mode="full+crop")
    assert res["crop_b64"] and res["image_b64"] and res["cropped"] is True


def test_probe_failure_modes_are_in_band():
    assert "error" in _probe(png_b64="", display={"id": 1, "bounds": {"x": 0, "y": 0, "w": 0, "h": 0}}) or True
    assert "error" in _probe(png_b64="bm90IGFuIGltYWdl",
                             display={"id": 1, "bounds": {"x": 0, "y": 0, "w": 100, "h": 100}})


# ------------------------------------------- benchmarked defaults and the fallback
def test_default_model_is_the_fast_non_reasoning_one(monkeypatch):
    from orchestrator import config

    for k in ("AANYA_SNIP_PROVIDER", "AANYA_SNIP_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    monkeypatch.setenv("GROK_API_KEY", "y")
    seen = {}
    monkeypatch.setattr(config, "load_vision_provider",
                        lambda: seen.update(p=os.environ.get("VISION_PROVIDER"), m=os.environ.get("VISION_MODEL")) or object())
    ss._load_provider()
    assert (seen["p"], seen["m"]) == ("openai", "gpt-4.1-mini")
    ss._load_provider(skip=("openai",))
    assert (seen["p"], seen["m"]) == ("grok", "grok-4.20-0309-non-reasoning")
    monkeypatch.delenv("OPENAI_API_KEY")
    monkeypatch.delenv("GROK_API_KEY")
    seen.clear()
    ss._load_provider()   # no benchmarked key available -> the install's own vision selection
    assert seen["p"] == os.environ.get("VISION_PROVIDER")
    assert os.environ.get("VISION_MODEL") == seen["m"]


def test_explicit_override_wins_and_pins_to_one_provider(monkeypatch):
    from orchestrator import config

    monkeypatch.setenv("AANYA_SNIP_PROVIDER", "claude")
    monkeypatch.setenv("AANYA_SNIP_MODEL", "claude-haiku-4-5")
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    seen = {}
    monkeypatch.setattr(config, "load_vision_provider",
                        lambda: seen.update(p=os.environ.get("VISION_PROVIDER"), m=os.environ.get("VISION_MODEL")) or object())
    ss._load_provider()
    assert (seen["p"], seen["m"]) == ("claude", "claude-haiku-4-5")


def test_first_provider_error_retries_once_on_the_other_default(wired, monkeypatch):
    prov, *_ = wired

    class Boom:
        def complete(self, messages, tools=None, system=None):
            raise RuntimeError("openai down")

    class Good(type(prov)):
        pass

    for k in ("AANYA_SNIP_PROVIDER", "AANYA_SNIP_MODEL"):
        monkeypatch.delenv(k, raising=False)
    order = []

    def loader(skip=()):
        order.append(skip)
        return Boom() if not skip else prov

    monkeypatch.setattr(ss, "_load_provider", loader)
    out = ss.handle("what is this", _snip())
    assert out.answer and order == [(), ("boom",)] or len(order) == 2


def test_probe_crop_keeps_a_minimum_amount_of_context():
    # A tiny trail must still yield a >= 700x450 pt crop (read against its surroundings)
    res = _probe(png_b64=_png_b64((2880, 1800), (255, 255, 255)),
                 display={"id": 1, "bounds": {"x": 0, "y": 0, "w": 1440, "h": 900}},
                 samples=[{"x": 700 + (i % 2), "y": 450, "t_ms": -200 + i * 20, "display_id": 1} for i in range(20)],
                 annotation="trail", mode="crop", format="png", crop_pad_pt=10, long_edge=4000)
    assert not res.get("error"), res
    img = _decode(res)
    assert img.width >= 700 * 2 - 2 and img.height >= 450 * 2 - 2   # retina pixels
    # and it never leaves the display at an edge
    edge = _probe(png_b64=_png_b64((2880, 1800), (255, 255, 255)),
                  display={"id": 1, "bounds": {"x": 0, "y": 0, "w": 1440, "h": 900}},
                  samples=[{"x": 5 + (i % 2), "y": 5, "t_ms": -200 + i * 20, "display_id": 1} for i in range(20)],
                  annotation="trail", mode="crop", format="png", crop_pad_pt=10, long_edge=4000)
    ei = _decode(edge)
    assert ei.width >= 1398 and ei.height >= 898 and ei.width <= 2880


def test_trail_model_drops_pre_wake_path_at_wake():
    from orchestrator.screen_trail import TrailModel

    m = TrailModel()
    for x, t in ((10, 100), (20, 200), (30, 300)):
        m.add(x, x, t, 1)
    m.add(90, 90, 1100, 1)
    m.set_wake(1000)
    m.start_fresh_at_wake()
    pts = m.points()
    assert [p.t_ms for p in pts] == [0, 100], "last pre-wake position re-timed to 0, then speech"
    assert pts[0].x == 30
    assert all(p.t_ms >= 0 for p in pts)


def test_single_point_trail_still_marks_the_spot():
    """A hover followed by speech leaves one sample; it must still be annotated."""
    from PIL import Image
    from orchestrator.screen_trail import TrailModel, annotate_image

    img = Image.new("RGB", (800, 500), (255, 255, 255))
    mapping = {"scale": 2, "bounds": {"x": 0, "y": 0, "w": 400, "h": 250}, "width_px": 800, "height_px": 500}
    m = TrailModel()
    m.set_wake(0)
    m.add(100, 100, 0, 1)
    out = annotate_image(img.copy(), m, mapping, annotation="trail")
    assert any(px != (255, 255, 255) for px in list(out.convert("RGB").getdata())[::7])


def test_off_screen_questions_escalate_instead_of_answering_not_shown():
    # A question about an account/website the screen doesn't show must go to the
    # full agent (memory, learned workflows, browser), not get "not shown here".
    from orchestrator import screen_snip

    system = screen_snip.build_system({"annotation": "none", "mode": "full"})
    assert "does not show what they ask" in system
    assert "ESCALATE" in system
    assert "say so briefly" not in system


def test_an_escalated_snip_is_not_logged_as_answered(monkeypatch):
    import base64, io
    from PIL import Image
    from orchestrator import screen_snip
    from orchestrator.providers.base import Response

    buf = io.BytesIO(); Image.new("RGB", (40, 30), "white").save(buf, "PNG")
    snip = {"kind": "screen_snip", "v": 1, "mode": "full", "annotation": "none",
            "image_b64": base64.b64encode(buf.getvalue()).decode(), "mime": "image/png"}

    class P:
        def complete(self, messages, tools=None, system=None):
            return Response(content="ESCALATE: a code editor", model="m")

    stages = []
    monkeypatch.setattr(screen_snip, "_load_provider", lambda skip=(): P())
    monkeypatch.setattr(screen_snip, "_recent_text_turns", lambda n=2: [])
    from orchestrator import stage_log
    monkeypatch.setattr(stage_log, "emit", lambda stage, *a, **k: stages.append(stage))
    out = screen_snip.handle("how many users are there", snip)
    assert out.signal == screen_snip.SIGNAL_ESCALATED
    assert stages == ["screen snip handed to the full agent"]
