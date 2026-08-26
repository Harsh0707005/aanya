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


def test_loop_rechecks_mute_after_listen_for_command():
    """Mute while already inside listen_for_command must not be treated as an
    empty command — the loop must jump straight back to the choke point."""
    import inspect

    from orchestrator.voice import loop

    src = inspect.getsource(loop.run_forever)
    assert "if muted.is_set():" in src
    # The re-check must sit between listen_for_command and the empty-command
    # "heard the wake word but no command" path.
    listen_at = src.index("detector.listen_for_command()")
    recheck_at = src.index("if muted.is_set():", listen_at)
    empty_at = src.index("heard the wake word but no command")
    assert listen_at < recheck_at < empty_at


def test_detectors_abort_listen_when_muted():
    """Every wake detector must check muted mid-listen, not only the outer loop.

    Idle is spent INSIDE listen_for_command, so a pre-call choke point alone
    leaves the mic live while the HUD looks muted.
    """
    import inspect

    from orchestrator.voice import wake

    for cls in (
        wake.PorcupineWakeDetector,
        wake.OpenWakeWordDetector,
        wake.FallbackWakeDetector,
    ):
        src = inspect.getsource(cls.listen_for_command)
        assert "muted.is_set()" in src, f"{cls.__name__} must check muted"
        assert 'return ""' in src, f"{cls.__name__} must abort with empty string"


def test_openwakeword_wait_returns_none_when_muted():
    """_wait_for_wake_word must abort with None (not fire) when muted mid-scan."""
    import inspect

    from orchestrator.voice.wake import OpenWakeWordDetector

    src = inspect.getsource(OpenWakeWordDetector._wait_for_wake_word)
    assert "muted.is_set()" in src
    assert "return None" in src


def test_openwakeword_listen_aborts_when_wait_returns_none(monkeypatch):
    """Muted mid-wait must not proceed to record_utterance or STT."""
    from orchestrator.voice import audio
    from orchestrator.voice.wake import OpenWakeWordDetector

    audio.muted.clear()
    det = object.__new__(OpenWakeWordDetector)
    det.last_wake_peak = 0.0
    recorded = []

    monkeypatch.setattr(det, "_wait_for_wake_word", lambda: None)
    monkeypatch.setattr(
        "orchestrator.voice.wake.record_utterance",
        lambda *a, **k: recorded.append("recorded") or b"\x00\x00",
    )
    monkeypatch.setattr(
        "orchestrator.voice.wake.transcribe_pcm16",
        lambda *_: (_ for _ in ()).throw(AssertionError("must not transcribe")),
    )

    assert det.listen_for_command() == ""
    assert recorded == [], "must not open a capture after a muted abort"


def test_fallback_listen_aborts_immediately_when_muted(monkeypatch):
    from orchestrator.voice import audio
    from orchestrator.voice.wake import FallbackWakeDetector

    audio.muted.set()
    try:
        called = []
        monkeypatch.setattr(
            "orchestrator.voice.wake.record_utterance",
            lambda *a, **k: called.append(1) or b"\x00\x00",
        )
        assert FallbackWakeDetector().listen_for_command() == ""
        assert called == [], "must not record while muted"
    finally:
        audio.muted.clear()


def test_record_utterance_returns_empty_when_muted_mid_capture(monkeypatch):
    """Partial audio captured before mute must be discarded, not transcribed."""
    import time
    import types

    from orchestrator.tools.tests.audio_fixtures import speech_like
    from orchestrator.voice import audio

    class _LoudThenMute:
        def __init__(self):
            self.i = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n):
            self.i += 1
            time.sleep(0.001)
            if self.i == 15:
                audio.muted.set()
            return speech_like(n, level=5000.0).astype("int16"), False

    audio.muted.clear()
    monkeypatch.setattr(
        audio, "sd", types.SimpleNamespace(InputStream=lambda **kw: _LoudThenMute())
    )
    try:
        pcm = audio.record_utterance()
        assert pcm == b"", "muted mid-capture must discard the partial utterance"
    finally:
        audio.muted.clear()


def test_record_utterance_skips_entirely_when_already_muted(monkeypatch):
    import types

    from orchestrator.voice import audio

    class _ShouldNotOpen:
        def __init__(self):
            raise AssertionError("must not open the mic while already muted")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n):
            raise AssertionError("must not read the mic while muted")

    audio.muted.set()
    monkeypatch.setattr(
        audio, "sd", types.SimpleNamespace(InputStream=lambda **kw: _ShouldNotOpen())
    )
    try:
        assert audio.record_utterance() == b""
    finally:
        audio.muted.clear()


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


# ---------------- barge-in master toggle (default OFF) ----------------

def test_barge_in_disabled_by_default():
    """Fail-safe default: cleared Event = interruption off out of the box."""
    import threading

    from orchestrator.voice import audio

    assert isinstance(audio.barge_in_enabled, threading.Event)
    assert not audio.barge_in_enabled.is_set(), "default must be OFF so TTS is uninterruptible"
    assert audio.is_barge_in_enabled() is False
    assert isinstance(audio.speaking, type(audio.barge_in_enabled))
    assert isinstance(audio.muted, type(audio.barge_in_enabled))


def test_set_barge_in_enabled_toggles_the_flag():
    from orchestrator.voice import audio

    try:
        audio.set_barge_in_enabled(True)
        assert audio.barge_in_enabled.is_set()
        assert audio.is_barge_in_enabled() is True
        audio.set_barge_in_enabled(False)
        assert not audio.barge_in_enabled.is_set()
        assert audio.is_barge_in_enabled() is False
    finally:
        audio.set_barge_in_enabled(False)


def test_is_barge_in_enabled_fails_safe_on_read_error(monkeypatch):
    """If anything goes wrong reading the flag, treat barge-in as disabled."""
    from orchestrator.voice import audio

    def boom():
        raise RuntimeError("flag unreadable")

    monkeypatch.setattr(audio.barge_in_enabled, "is_set", boom)
    assert audio.is_barge_in_enabled() is False


def test_barge_in_monitor_is_noop_when_disabled():
    """With the toggle off, barge-in never interrupts — even if a wake word
    would otherwise fire during TTS."""
    from orchestrator.voice import audio, bargein

    class WouldFire:
        def scorer(self, min_peak=None):
            raise AssertionError("must not open the mic while barge-in is off")

    audio.set_barge_in_enabled(False)
    try:
        m = bargein.BargeInMonitor("hello there, how are you?", detector=WouldFire())
        m.start()
        m.stop()
        assert not m.triggered.is_set()
    finally:
        audio.set_barge_in_enabled(False)


def test_barge_in_monitor_reaches_detector_when_enabled():
    """With the toggle on, normal barge-in behaviour returns — the monitor
    proceeds past the master gate into the existing detector logic."""
    import threading

    from orchestrator.voice import audio, bargein

    saw = threading.Event()

    class Spy:
        def scorer(self, min_peak=None):
            saw.set()
            raise RuntimeError("stop after proving we passed the toggle gate")

    audio.set_barge_in_enabled(True)
    try:
        m = bargein.BargeInMonitor("hello there, how are you?", detector=Spy())
        # Call _watch synchronously so the spy exception stays in this thread
        # (proves we passed the toggle without opening a real mic stream).
        try:
            m._watch()
        except RuntimeError as exc:
            assert "passed the toggle gate" in str(exc)
        assert saw.is_set(), "enabled barge-in must reach the detector"
        assert not m.triggered.is_set()
    finally:
        audio.set_barge_in_enabled(False)


def test_speak_locked_skips_monitor_when_barge_in_disabled():
    """Structural: _speak_locked must not create a monitor while the toggle is off."""
    import inspect

    from orchestrator.voice import loop

    src = inspect.getsource(loop._speak_locked)
    assert "is_barge_in_enabled()" in src


# ---------------- HUD skip-speaking button + file trigger ----------------

def test_hud_skip_button_uses_shared_stop_playback():
    """Skip must call tts.stop_playback — the same path barge-in uses — and
    suppress re-show until speaking clears (avoids a one-tick flash)."""
    import inspect

    from orchestrator.hud import panel

    src = inspect.getsource(panel)
    assert 'kind == "skip"' in src or '_kind == "skip"' in src
    assert "skip_speech" in src
    assert "tts.stop_playback()" in src
    assert "_skip_suppressed" in src
    assert "self._skip_timer" in src  # timer must be retained on self
    # Hidden in compact / pill mode.
    skip_compact = src[src.index("def set_compact") : src.index("def toggle_compact")]
    assert "_skip_btn.setHidden_(True)" in skip_compact


def test_loop_skip_watcher_mirrors_snip_and_stops_playback():
    """File trigger ~/.aanya/skip must call the same stop_playback()."""
    import inspect

    from orchestrator.voice import loop

    src = inspect.getsource(loop)
    assert "_SKIP_TRIGGER" in src and '_SNIP_DIR / "skip"' in src
    assert "def _skip_watcher" in src
    assert "stop_playback()" in inspect.getsource(loop._skip_watcher)
    assert "target=_skip_watcher" in inspect.getsource(loop.run_forever)


# ---------------- HUD keyboard-input mode ----------------

def test_keyboard_input_flag_defaults_clear_like_muted():
    """Fail-safe: default off, same threading.Event shape as muted/speaking."""
    import queue
    import threading

    from orchestrator.voice import audio

    assert isinstance(audio.keyboard_input, threading.Event)
    assert not audio.keyboard_input.is_set()
    assert isinstance(audio.keyboard_input, type(audio.muted))
    assert isinstance(audio.typed_commands, queue.Queue)


def test_submit_typed_command_enqueues_and_clears_mode():
    """Enter must put text on the queue THEN clear the flag (race-safe)."""
    import queue

    from orchestrator.voice import audio

    # Drain any leftover from earlier tests.
    while True:
        try:
            audio.typed_commands.get_nowait()
        except queue.Empty:
            break
    audio.keyboard_input.set()
    audio.submit_typed_command("  count my files  ")
    assert not audio.keyboard_input.is_set()
    assert audio.typed_commands.get_nowait() == "count my files"


def test_submit_typed_command_blank_exits_without_enqueue():
    import queue

    from orchestrator.voice import audio

    while True:
        try:
            audio.typed_commands.get_nowait()
        except queue.Empty:
            break
    audio.keyboard_input.set()
    audio.submit_typed_command("   ")
    assert not audio.keyboard_input.is_set()
    try:
        audio.typed_commands.get_nowait()
        raise AssertionError("blank submit must not enqueue")
    except queue.Empty:
        pass


def test_cancel_keyboard_input_clears_without_enqueue():
    import queue

    from orchestrator.voice import audio

    while True:
        try:
            audio.typed_commands.get_nowait()
        except queue.Empty:
            break
    audio.keyboard_input.set()
    audio.cancel_keyboard_input()
    assert not audio.keyboard_input.is_set()
    try:
        audio.typed_commands.get_nowait()
        raise AssertionError("cancel must not enqueue")
    except queue.Empty:
        pass


def test_await_typed_command_returns_submitted_text():
    """The loop choke point must deliver Enter'd text the same way barge does."""
    import threading
    import time

    from orchestrator.voice import audio
    from orchestrator.voice.loop import _await_typed_command

    while True:
        try:
            audio.typed_commands.get_nowait()
        except Exception:
            break
    audio.keyboard_input.set()
    result: list[str | None] = []

    def _wait():
        result.append(_await_typed_command())

    t = threading.Thread(target=_wait, daemon=True)
    t.start()
    time.sleep(0.2)
    assert t.is_alive(), "must park while keyboard mode is active with no text"
    audio.submit_typed_command("what time is it")
    t.join(timeout=2.0)
    assert result == ["what time is it"]


def test_await_typed_command_returns_none_on_cancel():
    import threading
    import time

    from orchestrator.voice import audio
    from orchestrator.voice.loop import _await_typed_command

    audio.keyboard_input.set()
    result: list[str | None] = []

    def _wait():
        result.append(_await_typed_command())

    t = threading.Thread(target=_wait, daemon=True)
    t.start()
    time.sleep(0.15)
    audio.cancel_keyboard_input()
    t.join(timeout=2.0)
    assert result == [None]


def test_loop_checks_keyboard_before_listen_for_command():
    """Structural: typed-command choke sits ahead of listen_for_command."""
    import inspect

    from orchestrator.voice import loop

    src = inspect.getsource(loop.run_forever)
    listen_at = src.index("detector.listen_for_command()")
    await_at = src.index("_await_typed_command()")
    assert await_at < listen_at
    assert "typed_commands.get_nowait()" in src


def test_wait_while_muted_yields_to_keyboard_input():
    """Muted + keyboard mode must not park forever — typing is the fallback."""
    import threading
    import time

    from orchestrator.voice import audio
    from orchestrator.voice.loop import _wait_while_muted

    audio.muted.set()
    audio.keyboard_input.clear()
    done = threading.Event()

    def _wait():
        try:
            _wait_while_muted()
        finally:
            done.set()

    t = threading.Thread(target=_wait, daemon=True)
    t.start()
    time.sleep(0.2)
    assert not done.is_set()
    audio.keyboard_input.set()
    assert done.wait(timeout=2.0), "keyboard mode must release mute standby"
    t.join(timeout=1.0)
    audio.muted.clear()
    audio.keyboard_input.clear()


def test_hud_keyboard_button_wires_shared_flag_and_submit():
    """HUD must toggle audio.keyboard_input and submit via the shared helper."""
    import inspect

    from orchestrator.hud import panel

    src = inspect.getsource(panel)
    assert 'kind == "keyboard"' in src or '_kind == "keyboard"' in src
    assert "toggle_keyboard_input" in src
    assert "submit_keyboard_input" in src
    assert "cancel_keyboard_input" in src
    assert "audio.keyboard_input.set()" in src
    assert "audio.submit_typed_command" in src
    assert "audio.cancel_keyboard_input" in src
    assert "_draw_keyboard_icon" in src
    # Bottom-right placement (footer y ≈ _PAD).
    assert "_kb_btn" in src and "_kb_field" in src
    # Hidden in compact / pill mode.
    compact = src[src.index("def set_compact") : src.index("def toggle_compact")]
    assert "_kb_btn.setHidden_(compact)" in compact
    # Auto-focus on icon click (deferred past the button mouse-up).
    assert "_focus_keyboard_field" in src
    assert "AppHelper.callAfter(self._focus_keyboard_field)" in src
    assert "makeFirstResponder_(self._kb_field)" in src
    assert "selectText_(None)" in src
    # Borderless NSPanel must allow key status or focus silently fails.
    assert "canBecomeKeyWindow" in src
    assert "KeyableHudPanel" in src
    # Accessory policy has no Edit menu — Cmd+V must be wired on the field.
    assert "KeyboardInputField" in src
    assert "performKeyEquivalent_" in src
    assert '"paste:"' in src or "'paste:'" in src
    # Clicks must re-key the accessory panel and not start a window drag
    # (movable-by-background + bezel-less field otherwise eats refocus /
    # click-to-caret). Chrome dragging is handed off in PanelView while
    # keyboard mode disables movableByWindowBackground.
    assert "acceptsFirstMouse_" in src
    assert "mouseDownCanMoveWindow" in src
    assert "performWindowDragWithEvent_" in src
    assert "setMovableByWindowBackground_(False)" in src
    # Minimal field chrome — not a boxed bezel.
    assert "setBezeled_(False)" in src
    assert "setBordered_(False)" in src
    assert "setDrawsBackground_(False)" in src
    assert "setFocusRingType_(_FOCUS_RING_NONE)" in src
    # Typed text still joins the same voice-loop path (no separate brain).
    submit = inspect.getsource(panel.HudPanel.submit_keyboard_input)
    assert "audio.submit_typed_command" in submit


def test_detectors_abort_listen_when_keyboard_input():
    """Same mid-listen abort as mute — idle is spent inside listen_for_command."""
    import inspect

    from orchestrator.voice import wake

    for cls in (
        wake.PorcupineWakeDetector,
        wake.OpenWakeWordDetector,
        wake.FallbackWakeDetector,
    ):
        src = inspect.getsource(cls)
        assert "keyboard_input.is_set()" in src, (
            f"{cls.__name__} must abort on keyboard_input"
        )


def test_hud_browser_projection_is_true_16x9_pip():
    """Projection thumbnail must be a real, correctly-shaped PiP that reserves
    transcript space and never shows black letterbox bars.

    Guards the regressions that made the live HUD look broken across several
    fix commits: stretched JPEG scaling, a full-width squat frame, a
    height-sizable scroll view that could redraw under the thumbnail,
    right-alignment instead of centering, and a hardcoded 16:9 box height
    that letterboxed real captured frames whose actual aspect ratio differs.
    """
    import inspect

    from AppKit import NSImageScaleAxesIndependently, NSImageScaleProportionallyUpOrDown

    from orchestrator.hud import panel

    # `_PROJ_H` is only the FALLBACK used before frame 1 — still 16:9 at the
    # fixed width, but the real box height now tracks each frame's actual
    # aspect ratio (see below) instead of assuming this forever.
    assert panel._PROJ_W > 0
    assert abs(panel._PROJ_H / panel._PROJ_W - 9.0 / 16.0) < 1e-9
    assert panel._PROJ_W < panel._PANEL_W - 2 * panel._PAD  # not full-width
    assert panel._PROJ_H_MIN < panel._PROJ_H < panel._PROJ_H_MAX  # fallback is sane

    # Horizontally centered in the panel, not right-aligned.
    assert panel._PROJ_X == (panel._PANEL_W - panel._PROJ_W) / 2.0
    assert 0 <= panel._PROJ_X <= panel._PANEL_W - panel._PROJ_W

    # Must letterbox-fit, never stretch-to-fill (AxesIndependently was the bug) —
    # safe now that the box is sized to the frame's own ratio, so fit and fill
    # produce the same result and there is nothing left to letterbox.
    assert panel._IMAGE_SCALE_PROPORTIONAL == NSImageScaleProportionallyUpOrDown
    assert panel._IMAGE_SCALE_PROPORTIONAL != NSImageScaleAxesIndependently

    resize = inspect.getsource(panel.HudPanel._resize_to_fit)
    assert "self._proj_h" in resize  # dynamic height, not a fixed constant
    assert "_FOOTER_H + proj_h" in resize  # scroll raised above the PiP band
    assert "animate" in resize

    apply = inspect.getsource(panel.HudPanel._apply_projection)
    # Reserve space before the thumbnail is shown on first frame.
    assert "animate=False" in apply
    # Adopts the real frame's aspect ratio rather than trusting a fixed one.
    assert "natural_height" in apply
    assert "self._proj_h = natural_h" in apply

    build = inspect.getsource(panel.HudPanel._build)
    # Manual layout only — AppKit must not expand the scroll into the PiP band.
    assert "self._scroll.setAutoresizingMask_(0)" in build
    assert "self._proj_view.setAutoresizingMask_(0)" in build
    assert "_PROJ_X" in build  # centered placement, not _PANEL_W - _PAD - _PROJ_W

    view_src = inspect.getsource(panel.BrowserProjectionView)
    assert "setImageScaling_(_IMAGE_SCALE_PROPORTIONAL)" in view_src
    assert "_layout_subviews" in view_src
    assert "_label_bg" in view_src  # overlay bar, not a cramped external strip
    assert "_compute_natural_height" in view_src


def test_hud_browser_projection_natural_height_matches_real_aspect_ratio():
    """The box height computed for a captured frame must match that frame's
    OWN pixel aspect ratio at the fixed width — not the 16:9 fallback — so a
    browser window shaped differently than 16:9 never letterboxes."""
    from AppKit import NSBitmapImageFileTypeJPEG, NSBitmapImageRep, NSMakeRect

    from orchestrator.hud.panel import (
        _PROJ_H_MAX,
        _PROJ_H_MIN,
        _PROJ_W,
        BrowserProjectionView,
    )

    view = BrowserProjectionView.alloc().initWithFrame_(NSMakeRect(0, 0, _PROJ_W, 100))
    assert view.natural_height is None  # nothing seen yet

    # Build a real, tiny JPEG at a DELIBERATELY non-16:9 ratio (4:3) via
    # AppKit itself (no extra dependency) so a regression back to a
    # hardcoded 16:9 box would be caught.
    w, h = 400, 300
    rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
        None, w, h, 8, 3, False, False, "NSCalibratedRGBColorSpace", 0, 0
    )
    jpeg_data = rep.representationUsingType_properties_(NSBitmapImageFileTypeJPEG, {})
    jpeg_bytes = bytes(jpeg_data)
    assert jpeg_bytes[:2] == b"\xff\xd8"  # real JPEG, not a placeholder

    view.setJpeg_url_(jpeg_bytes, "https://example.com")

    assert view.natural_height is not None
    expected = _PROJ_W * h / w  # 4:3, not 16:9
    assert abs(view.natural_height - expected) < 1.0
    assert _PROJ_H_MIN <= view.natural_height <= _PROJ_H_MAX
