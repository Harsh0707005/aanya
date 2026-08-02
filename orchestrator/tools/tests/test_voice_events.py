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
