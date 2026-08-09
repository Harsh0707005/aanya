"""Tests for the voice event bus and the HUD's availability gating.

The bus is what lets an on-screen HUD exist without disturbing the terminal, so
the properties that matter most are the negative ones: costs nothing when
nobody is listening, and a broken renderer can never take the voice loop down.

The AppKit panel itself isn't unit-tested here — it needs a window server, so
it's verified by launching it for real (see the commit for what was checked).
"""

import sys

import pytest

from orchestrator.voice import events


@pytest.fixture(autouse=True)
def clean_bus():
    """Each test starts with no subscribers; module state is global."""
    saved = list(events._subscribers)
    events._subscribers.clear()
    yield
    events._subscribers.clear()
    events._subscribers.extend(saved)


def test_publish_is_a_noop_with_no_subscribers():
    """The CLI-only path must be untouched — no work, no error."""
    assert not events.has_subscribers()
    events.publish("state", phase="listening")  # must not raise


def test_event_reaches_every_subscriber():
    a, b = [], []
    events.subscribe(lambda k, d: a.append((k, d)))
    events.subscribe(lambda k, d: b.append((k, d)))
    events.publish("transcript", text="hello")
    assert a == [("transcript", {"text": "hello"})]
    assert b == a


def test_subscribing_twice_does_not_duplicate_delivery():
    seen = []

    def sub(k, d):
        seen.append(k)

    events.subscribe(sub)
    events.subscribe(sub)
    events.publish("state", phase="idle")
    assert seen == ["state"]


def test_unsubscribe_stops_delivery():
    seen = []

    def sub(k, d):
        seen.append(k)

    events.subscribe(sub)
    events.unsubscribe(sub)
    events.publish("state", phase="idle")
    assert seen == []


def test_broken_subscriber_is_dropped_and_never_breaks_the_loop():
    """A renderer that raises must not propagate into the voice loop, and must
    not keep raising on every subsequent audio block."""
    good = []

    def boom(k, d):
        raise RuntimeError("renderer exploded")

    events.subscribe(boom)
    events.subscribe(lambda k, d: good.append(k))

    events.publish("level", rms=100)  # must not raise
    assert boom not in events._subscribers
    assert good == ["level"], "healthy renderer still got the event"

    events.publish("level", rms=200)
    assert good == ["level", "level"], "bus keeps working after dropping one"


def test_audio_publishes_levels_for_the_waveform():
    """The waveform is fed by the RMS the endpointer already computes, so this
    wiring is what makes an on-screen meter free."""
    import inspect

    from orchestrator.voice import audio

    src = inspect.getsource(audio.record_utterance)
    assert 'events.publish("level"' in src


# ---------------- HUD gating ----------------

def test_hud_unavailable_off_macos(monkeypatch):
    import importlib

    monkeypatch.setattr(sys, "platform", "linux")
    import orchestrator.hud as hud

    importlib.reload(hud)
    ok, reason = hud.available()
    assert ok is False and "macOS" in reason
    importlib.reload(hud)  # restore for other tests


def test_hud_opt_out_via_env(monkeypatch):
    import orchestrator.voice_cli as vc

    for value in ("0", "false", "no", "off", "OFF"):
        monkeypatch.setenv("AANYA_HUD", value)
        assert vc._hud_wanted() is False, value

    monkeypatch.delenv("AANYA_HUD", raising=False)
    assert vc._hud_wanted() is True  # default on where it can work


def test_server_and_cli_do_not_import_the_gui():
    """The Linux server must never pull in AppKit — it isn't installable there."""
    import orchestrator.cli  # noqa: F401
    import orchestrator.server  # noqa: F401

    assert not any(m.startswith("orchestrator.hud.panel") for m in sys.modules)


# ---------------- scrolling waveform ----------------
# The Voice Memos look: each bar is one moment's loudness, newest at the RIGHT,
# history travelling LEFT, mirrored about the centre line.

def _wave():
    """A WaveView without a window server — only the pure list logic is used."""
    from orchestrator.hud import panel

    view = panel.WaveView.alloc().initWithFrame_(panel.NSMakeRect(0, 0, 300, 34))
    view._active = True
    return view, panel


def test_new_sample_enters_at_the_right():
    view, panel = _wave()
    for _ in range(panel._WAVE_BARS):
        view.pushLevel_(0.0)
    view.pushLevel_(9000.0)
    peak = max(range(len(view._levels)), key=lambda i: view._levels[i])
    assert peak == len(view._levels) - 1


def test_history_scrolls_leftwards():
    view, panel = _wave()
    for _ in range(panel._WAVE_BARS):
        view.pushLevel_(0.0)
    view.pushLevel_(9000.0)
    before = max(range(len(view._levels)), key=lambda i: view._levels[i])
    for _ in range(3):
        view.pushLevel_(0.0)
    after = max(range(len(view._levels)), key=lambda i: view._levels[i])
    assert after == before - 3, "the loud slice must travel left as time passes"


def test_history_length_is_fixed():
    view, panel = _wave()
    for _ in range(panel._WAVE_BARS * 3):
        view.pushLevel_(1000.0)
    assert len(view._levels) == panel._WAVE_BARS


def test_auto_gain_makes_quiet_and_loud_speech_both_visible():
    """Self-calibrating, so it doesn't depend on a full-scale constant that
    would be wrong on a different mic."""
    from orchestrator.hud import panel

    quiet, _ = _wave()
    for _ in range(40):
        quiet.pushLevel_(400.0)
    loud, _ = _wave()
    for _ in range(40):
        loud.pushLevel_(9000.0)
    # Both settle into a usable part of the range rather than one being flat.
    assert quiet._levels[-1] > 0.4
    assert loud._levels[-1] > 0.4


def test_going_inactive_clears_the_trace():
    view, _ = _wave()
    for _ in range(10):
        view.pushLevel_(5000.0)
    view.setActive_(False)
    assert max(view._levels) == 0.0


def test_level_events_carry_amplitude_not_spectrum():
    """The waveform is loudness-over-time; no FFT is computed any more."""
    import inspect

    from orchestrator.voice import audio

    src = inspect.getsource(audio.record_utterance)
    assert 'events.publish("level", rms=energy)' in src
    assert "has_subscribers()" in src, "CLI path must not pay for the visualiser"
    assert not hasattr(audio, "_spectrum"), "spectrum machinery should be gone"


# ---------------- HUD mute (shared flag + loop choke point) ----------------

def test_muted_flag_defaults_clear_like_speaking():
    """Fail-safe: default unmuted, same threading.Event shape as speaking."""
    import threading

    from orchestrator.voice import audio

    assert isinstance(audio.muted, threading.Event)
    assert not audio.muted.is_set(), "default must be unmuted so a missing HUD is safe"
    assert isinstance(audio.speaking, type(audio.muted))


def test_wait_while_muted_is_noop_when_unmuted():
    from orchestrator.voice.loop import _wait_while_muted
    from orchestrator.voice import audio

    audio.muted.clear()
    _wait_while_muted()  # must return immediately, not block


def test_wait_while_muted_blocks_until_flag_clears():
    """The listen choke point must not call listen_for_command while muted."""
    import threading
    import time

    from orchestrator.voice import audio, events
    from orchestrator.voice.loop import _wait_while_muted

    seen = []
    events.subscribe(lambda k, d: seen.append((k, d.get("phase"))))
    audio.muted.set()
    done = threading.Event()

    def _wait():
        try:
            _wait_while_muted()
        finally:
            done.set()

    t = threading.Thread(target=_wait, daemon=True)
    t.start()
    time.sleep(0.25)
    assert not done.is_set(), "must stay in warm standby while muted"
    assert ("state", "muted") in seen
    audio.muted.clear()
    assert done.wait(timeout=2.0), "unmute must release the choke point promptly"
    t.join(timeout=1.0)


def test_loop_checks_mute_before_listen_for_command():
    """Structural: the single choke point sits ahead of listen_for_command."""
    import inspect

    from orchestrator.voice import loop

    src = inspect.getsource(loop.run_forever)
    listen_at = src.index("detector.listen_for_command()")
    wait_at = src.index("_wait_while_muted()")
    assert wait_at < listen_at


def test_hud_idle_fade_respects_muted_pill():
    """While muted, finishing an idle fade must not order the panel out."""
    import inspect

    from orchestrator.hud import panel

    src = inspect.getsource(panel.HudPanel._finish_idle_fade)
    assert "_muted()" in src and "set_compact(True)" in src
    assert "_apply_alpha(0.0)" in src  # unmuted path still hides


def test_pill_drag_threshold_ignores_small_jitter():
    """A few px of mouse travel must stay a click; further travel is a drag."""
    from orchestrator.hud import panel

    assert not panel._movement_is_drag(0, 0)
    assert not panel._movement_is_drag(2, 2)  # ~2.8 < 4px threshold
    assert panel._movement_is_drag(4, 0)
    assert panel._movement_is_drag(0, 4)
    assert panel._movement_is_drag(3, 3)  # ~4.24


def test_hud_pill_click_waits_for_mouse_up_not_mouse_down():
    """Dragging must never unmute: pill unmute is deferred past the threshold.

    PyObjC turns NSView methods into selectors, so inspect.getsource on the
    bound method fails — read the module text instead (same pattern as other
    HUD structural checks that can't instantiate AppKit in CI).
    """
    import inspect

    from orchestrator.hud import panel

    src = inspect.getsource(panel)
    # Mic press starts a gesture; unmute only runs after mouseUp if not dragged.
    assert 'begin_pill_gesture(event, "unmute")' in src
    assert 'action == "unmute"' in src and "pill_clicked()" in src
    assert 'g["dragging"]' in src
    assert "_pill_origin" in src and "_PILL_GRAB" in src
    # Immediate unmute on mouseDown would be the old bug — the pill branch
    # must route through the gesture, not call pill_clicked inline.
    pill_down = src.split("class ControlButton")[1].split("def drawRect_")[0]
    assert "pill_clicked" not in pill_down
