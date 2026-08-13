"""Tests for utterance endpointing — deciding when the user has stopped talking.

The bug these exist for: with a single fixed energy threshold, a room whose own
noise floor sat above that threshold was NEVER "silent", so a recording could
only be ended by hand. So the property that matters is not "does it detect
speech" but "does it STOP, in a room that is never quiet" — while still not
cutting anyone off mid-sentence.

Audio is generated rather than recorded, so these run anywhere with no mic and
no macOS `say`.
"""

import numpy as np
import pytest

from orchestrator.tools.tests.audio_fixtures import room_noise, speech_like
from orchestrator.voice.audio import (
    SAMPLE_RATE,
    _Endpointer,
    _looks_like_speech,
    _rms,
)

BLOCK = 480  # 30ms at 16kHz, the size record_utterance uses


# ----------------------------------------------------------------- generators

def blocks(signal):
    a = np.clip(signal, -32768, 32767).astype(np.int16)
    return [a[i:i + BLOCK] for i in range(0, len(a) - BLOCK + 1, BLOCK)]


def replay_seeded(signal, speaker_level=0.0):
    """Run the endpointer over a signal; return (outcome, stop_block)."""
    ep = _Endpointer(block_ms=30, speaker_level=speaker_level)
    for i, b in enumerate(blocks(signal)):
        decision = ep.feed(b, _rms(b))
        if decision in (_Endpointer.STOP, _Endpointer.GAVE_UP):
            return decision, i
    return "ran_on", len(blocks(signal))


def replay(signal):
    return replay_seeded(signal)


def utterance(noise_kind, noise_level, speech_s=3.0, tail_s=8.0, speech_level=4000.0):
    """[speech + noise][noise only] — the shape of a real command."""
    n_speech, n_tail = int(speech_s * SAMPLE_RATE), int(tail_s * SAMPLE_RATE)
    total = n_speech + n_tail
    sig = np.zeros(total)
    sig[:n_speech] += speech_like(n_speech, speech_level)
    sig += room_noise(noise_kind, total, noise_level)
    return sig, n_speech // BLOCK


# ------------------------------------------------- the reported bug, per noise

@pytest.mark.parametrize("kind", ["white", "fan", "traffic"])
@pytest.mark.parametrize("level", [50, 400, 800, 1500])
def test_recording_ends_even_when_the_room_is_never_quiet(kind, level):
    """The actual reported failure: above the old fixed threshold of 300 this
    never ended on its own and had to be stopped by hand."""
    sig, speech_end = utterance(kind, level)
    outcome, at = replay(sig)
    assert outcome == _Endpointer.STOP, f"{kind}@{level} never stopped"
    # Tolerance of a few blocks: the generated signal stops abruptly, so its
    # final blocks can land in a syllable trough where there is genuinely
    # nothing to hear. Anything beyond this would be losing real words.
    lost_s = max(0, speech_end - at) * 0.03
    assert lost_s <= 0.15, f"{kind}@{level} cut off {lost_s:.2f}s of speech"


@pytest.mark.parametrize("kind", ["white", "fan", "traffic"])
@pytest.mark.parametrize("level", [400, 800, 1500])
def test_noise_alone_terminates_quickly(kind, level):
    """Noise with nobody speaking must never turn into a long recording.

    Deliberately NOT asserting that noise can never start one at all: an
    occasional noise block can look speech-shaped, and the guarantee that
    matters is that it ENDS promptly rather than running to the hard cap the
    way it used to. A short noise clip is then discarded downstream by the
    transcriber's non-speech filter.
    """
    sig = room_noise(kind, int(20 * SAMPLE_RATE), level)
    outcome, at = replay(sig)
    assert outcome in (_Endpointer.GAVE_UP, _Endpointer.STOP)
    assert at * 0.03 < 9.0, f"{kind}@{level} ran for {at * 0.03:.1f}s"


def test_speech_starting_immediately_is_not_lost():
    """The wake-word lead-in means the user is often ALREADY talking when the
    recording begins. An early version estimated the room's noise level from
    those first blocks — i.e. from the speaker's own voice — which raised the
    bar above them and dropped the whole command.
    """
    for level in (50, 400, 1500):
        n = int(3.0 * SAMPLE_RATE)
        sig = np.zeros(n + int(8 * SAMPLE_RATE))
        sig[:n] += speech_like(n)  # speech from the very first block
        sig += room_noise("fan", len(sig), level)
        outcome, at = replay(sig)
        assert outcome == _Endpointer.STOP, f"lost the command at noise {level}"
        assert at >= n // BLOCK, f"truncated at noise {level}"


def test_silence_gives_up_instead_of_hanging():
    """Saying only the wake word and then nothing used to loop forever: no
    frames are recorded before speech starts, and the loop was bounded by the
    number of recorded frames."""
    sig = room_noise("fan", int(30 * SAMPLE_RATE), 20)
    outcome, at = replay(sig)
    assert outcome == _Endpointer.GAVE_UP
    assert at * 0.03 < 12, "should give up promptly, not run for the hard cap"


# ------------------------------------------------------- must not cut people off

@pytest.mark.parametrize("fade_db", [0, 6, 12, 18])
def test_trailing_off_quietly_is_not_truncated(fade_db):
    """The speaker-level gate must not clip someone whose voice drops at the
    end of a sentence."""
    n = int(3.0 * SAMPLE_RATE)
    sp = speech_like(n)
    fade = int(1.2 * SAMPLE_RATE)
    sp[-fade:] *= np.linspace(1, 10 ** (-fade_db / 20), fade)
    sig = np.zeros(n + int(8 * SAMPLE_RATE))
    sig[:n] += sp
    sig += room_noise("fan", len(sig), 600)
    outcome, at = replay(sig)
    assert outcome == _Endpointer.STOP
    assert at >= n // BLOCK, f"lost {(n // BLOCK - at) * 0.03:.2f}s of trailing speech"


def test_one_loud_syllable_does_not_lock_the_speaker_out():
    """The regression that made it cut people off mid-sentence.

    The speaker level used to be a peak-follower seeded from a single block and
    updated ONLY by blocks that had already cleared the bar it computed — a
    ratchet. One emphatic opening syllable set the level to 10658, pinning the
    bar at 7461, above the speaker's entire normal-volume delivery (1380-6465).
    No block could then qualify, so the level never came back down and the
    recording ended 2.25s into a 3.22s command.
    """
    n = int(3.0 * SAMPLE_RATE)
    speech = speech_like(n)
    speech[: int(0.35 * SAMPLE_RATE)] *= 2.2  # an emphatic first word
    sig = np.zeros(n + int(8 * SAMPLE_RATE))
    sig[:n] += speech
    sig += room_noise("fan", len(sig), 300)

    outcome, at = replay_seeded(sig, speaker_level=3000.0)
    assert outcome == _Endpointer.STOP
    assert at >= n // BLOCK, f"cut off {(n // BLOCK - at) * 0.03:.2f}s after a loud onset"


def test_speaker_level_falls_when_the_speaker_gets_quieter():
    """A median over recent speech, not a peak — so it tracks down as well as
    up. Without this the bar can only ever rise."""
    ep = _Endpointer(30)
    for b in blocks(speech_like(int(1.5 * SAMPLE_RATE), level=8000.0)):
        ep.feed(b, _rms(b))
    loud = ep.speaker_level()
    for b in blocks(speech_like(int(3.0 * SAMPLE_RATE), level=2000.0, seed=5)):
        ep.feed(b, _rms(b))
    assert ep.speaker_level() < loud * 0.75, (
        f"level stayed at {ep.speaker_level():.0f} after the speaker dropped "
        f"from ~8000 to ~2000 (was {loud:.0f})"
    )


def test_halving_your_volume_midway_is_not_truncated():
    """People trail off. The second half must still be captured."""
    n = int(3.0 * SAMPLE_RATE)
    speech = speech_like(n)
    speech[n // 2:] *= 0.35
    sig = np.zeros(n + int(8 * SAMPLE_RATE))
    sig[:n] += speech
    sig += room_noise("fan", len(sig), 300)
    outcome, at = replay_seeded(sig, speaker_level=4000.0)
    assert outcome == _Endpointer.STOP
    assert at >= n // BLOCK, f"lost {(n // BLOCK - at) * 0.03:.2f}s once they got quieter"


def test_a_pause_mid_sentence_does_not_end_the_utterance():
    """Someone thinking mid-command must not be cut off."""
    part = int(1.5 * SAMPLE_RATE)
    gap = int(1.2 * SAMPLE_RATE)  # comfortably under the silence window
    sig = np.concatenate([
        speech_like(part), np.zeros(gap), speech_like(part, seed=3),
        np.zeros(int(8 * SAMPLE_RATE)),
    ])
    sig += room_noise("fan", len(sig), 300)
    outcome, at = replay(sig)
    assert outcome == _Endpointer.STOP
    assert at >= (2 * part + gap) // BLOCK, "ended during the mid-sentence pause"


# ---------------------------------------------------------- the spectral gate

@pytest.mark.parametrize("kind", ["white", "fan", "traffic"])
def test_loud_noise_is_not_mistaken_for_speech(kind):
    """Energy alone cannot tell a loud fan from a voice — this is the check
    that makes modulated noise (which re-crosses any energy threshold) stop."""
    noisy = blocks(room_noise(kind, SAMPLE_RATE * 3, 2000))
    passed = sum(_looks_like_speech(b) for b in noisy)
    assert passed / len(noisy) < 0.10, f"{kind} looked like speech {passed}/{len(noisy)}"


def test_speech_is_recognised_as_speech():
    voiced = blocks(speech_like(SAMPLE_RATE * 3))
    passed = sum(_looks_like_speech(b) for b in voiced)
    assert passed / len(voiced) > 0.60


# ------------------------------------------------- seeding from the wake word

def test_seeding_raises_the_bar_from_the_first_block():
    """The wake detector already measures how loud the user was. Without that,
    the speaker gate has nothing to compare against until it has heard someone,
    so another voice in the room can start and hold a recording."""
    cold, seeded = _Endpointer(30), _Endpointer(30, speaker_level=3000.0)
    assert seeded.threshold() > cold.threshold()
    assert cold.threshold() == pytest.approx(300, abs=1)


def test_quieter_voices_never_start_a_recording():
    """Another voice further from the mic must be ignored outright.

    Knowing how loud the user was when they said the wake word is what makes
    this possible — without that reference, the first speech-shaped sound in
    the room starts a recording and then keeps it alive.

    NOTE the boundary this deliberately does NOT claim: background speech at a
    level comparable to the user's is not separable by loudness or by spectrum,
    because it genuinely IS speech. Telling those apart needs speaker
    recognition. See the limitation recorded in CLAUDE.md.
    """
    others = speech_like(int(20 * SAMPLE_RATE), level=600.0, seed=7)
    outcome, at = replay_seeded(others, speaker_level=3200.0)
    assert outcome == _Endpointer.GAVE_UP, "a distant voice started a recording"
    assert at * 0.03 < 9.0, f"took {at * 0.03:.1f}s to give up"


@pytest.mark.parametrize("volume", [1.0, 0.7, 0.5, 0.35])
def test_a_quieter_command_after_a_loud_wake_word_is_still_captured(volume):
    """Seeding must not raise the bar above the user themselves: people say the
    wake word firmly and the command more casually."""
    n = int(3.0 * SAMPLE_RATE)
    sig = np.zeros(n + int(9 * SAMPLE_RATE))
    sig[:n] += speech_like(n, level=4000.0 * volume)
    sig += room_noise("fan", len(sig), 500)
    outcome, at = replay_seeded(sig, speaker_level=5300.0)  # a firm "aanya"
    assert outcome == _Endpointer.STOP, f"never ended at {volume:.0%} volume"
    assert at >= n // BLOCK, f"truncated at {volume:.0%} volume"


def test_threshold_rises_with_the_room():
    """The whole point: the bar is not a constant."""
    quiet, loud = _Endpointer(30), _Endpointer(30)
    for _ in range(60):
        quiet.feed(np.zeros(BLOCK, np.int16), 20.0)
    for b in blocks(room_noise("fan", SAMPLE_RATE * 2, 1200)):
        loud.feed(b, _rms(b))
    assert quiet.threshold() == pytest.approx(300, abs=1)  # untouched in a quiet room
    assert loud.threshold() > 600, "did not adapt to a loud room"


# ------------------------------------------- cut off while still speaking
# Reported from live use: dictating one long instruction ("in the cadsync
# codebase, in the admin panel, in the IPD section, now I want...") was cut at
# every clause boundary, four times in a row, each fragment answered as though
# it were a whole command. Two separate defects, one test each.

def test_a_quiet_speaker_in_a_noisy_room_is_not_cut_off_mid_sentence():
    """The bar is built from floors combined with max(), so a loud room could
    push it clean OVER the user's own voice — after which nothing they say
    registers and the recording ends mid-sentence with no pause at all.

    Measured before the audibility ceiling, replaying real speech: a quiet
    speaker (wake peak 520, block p90 308) in fan noise at RMS 300 had a pause
    tolerance of 0.00s — cut with no pause at all.

    The room noise here leads the speech, because that is what makes the bar
    dangerous: the room estimate needs a few blocks to build, so the bar is
    already elevated by the time a softly-spoken command arrives.
    """
    pre, speech = int(1.5 * SAMPLE_RATE), int(4.0 * SAMPLE_RATE)
    sig = np.zeros(pre + speech + int(10 * SAMPLE_RATE))
    sig[pre:pre + speech] += speech_like(speech, level=250.0)  # softly spoken
    sig += room_noise("fan", len(sig), 600.0)
    outcome, at = replay_seeded(sig, speaker_level=520.0)  # a quiet "aanya"
    assert outcome == _Endpointer.STOP, "never ended"
    assert at >= (pre + speech) // BLOCK, "cut off while they were still talking"


def test_the_bar_never_rises_above_what_the_speaker_can_reach():
    """The property behind the test above, checked directly: whatever the room
    is doing, a speaker we have evidence about must stay audible."""
    ep = _Endpointer(30, speaker_level=520.0)
    for b in blocks(room_noise("fan", SAMPLE_RATE * 3, 1500.0)):
        ep.feed(b, _rms(b))
    assert ep.threshold() <= 520.0 * 0.55 + 1, (
        f"bar {ep.threshold():.0f} is above the speaker's own level — they "
        "cannot be heard in their own recording"
    )


def test_a_long_thinking_pause_between_clauses_survives():
    """A person composing a multi-clause instruction pauses to formulate the
    next clause. 2s of that must not end the command."""
    part = int(1.5 * SAMPLE_RATE)
    gap = int(2.0 * SAMPLE_RATE)
    sig = np.concatenate([
        speech_like(part), np.zeros(gap), speech_like(part, seed=3),
        np.zeros(int(10 * SAMPLE_RATE)),
    ])
    sig += room_noise("fan", len(sig), 300)
    outcome, at = replay(sig)
    assert outcome == _Endpointer.STOP
    assert at >= (2 * part + gap) // BLOCK, "ended during a 2s thinking pause"


def test_patience_grows_once_the_user_has_shown_they_are_still_composing():
    """Having already paused and resumed, they are mid-thought, not finished —
    so a LONGER later pause is tolerated than the first one would be. This is
    what keeps the extra patience off every short command."""
    part = int(1.5 * SAMPLE_RATE)
    first, second = int(1.0 * SAMPLE_RATE), int(3.5 * SAMPLE_RATE)
    sig = np.concatenate([
        speech_like(part), np.zeros(first),
        speech_like(part, seed=3), np.zeros(second),
        speech_like(part, seed=5), np.zeros(int(10 * SAMPLE_RATE)),
    ])
    sig += room_noise("fan", len(sig), 300)
    outcome, at = replay(sig)
    assert outcome == _Endpointer.STOP
    assert at >= (3 * part + first + second) // BLOCK, (
        "ended during the second pause despite the user having already "
        "resumed once"
    )


def test_extra_patience_does_not_stop_a_noisy_room_from_ending_a_recording():
    """The counterweight: a more patient endpointer must still not hang. The
    energy bar is clamped to the speaker, so it is the SPECTRAL gate that has
    to end this — a fan is never speech-shaped however loud it is."""
    for kind in ("white", "fan", "traffic"):
        sig = room_noise(kind, int(SAMPLE_RATE * 20), 900.0)
        outcome, _at = replay_seeded(sig, speaker_level=520.0)
        assert outcome in (_Endpointer.STOP, _Endpointer.GAVE_UP), (
            f"{kind} noise at 900 ran on forever"
        )
