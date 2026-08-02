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


# ---------------- spectrum for the visualiser ----------------
# A single loudness number can only move every bar together; band energies let
# the display respond to the SHAPE of speech, which is what makes it look alive.

def test_spectrum_responds_to_pitch_not_just_loudness():
    import numpy as np

    from orchestrator.voice import audio

    n = int(audio.SAMPLE_RATE * 0.03)
    t = np.arange(n) / audio.SAMPLE_RATE

    def peak_band(freq):
        block = (np.sin(2 * np.pi * freq * t) * 8000).astype("int16")
        return int(np.argmax(audio._spectrum(block)))

    low, mid, high = peak_band(150), peak_band(800), peak_band(3000)
    # Geometric bands: a higher tone must land in a strictly higher band.
    assert low < mid < high, (low, mid, high)


def test_spectrum_is_silent_for_silence():
    import numpy as np

    from orchestrator.voice import audio

    n = int(audio.SAMPLE_RATE * 0.03)
    assert max(audio._spectrum(np.zeros(n, dtype="int16"))) == 0.0


def test_spectrum_band_count_is_stable():
    import numpy as np

    from orchestrator.voice import audio

    n = int(audio.SAMPLE_RATE * 0.03)
    block = (np.sin(np.arange(n) * 0.1) * 5000).astype("int16")
    assert len(audio._spectrum(block)) == audio._SPECTRUM_BANDS


def test_spectrum_only_computed_when_something_is_listening():
    """With no HUD attached the CLI path must not pay for the FFT."""
    import inspect

    from orchestrator.voice import audio

    src = inspect.getsource(audio.record_utterance)
    assert "has_subscribers()" in src
    assert "_spectrum(block)" in src
