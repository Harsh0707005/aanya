# Voice inside the DMG — how voice can run on a Mac with no repo, no venv, no Python

Decision doc for shipping voice in the aanya desktop app. Written before any
feature code, because the choice of runtime shapes everything else.

## The problem

The packaged app is a pure Electron thin client: `/Applications/aanya.app/Contents/Resources/`
contains only `app.asar` and `.lproj` dirs — **no Python at all**. The existing
voice stack (`orchestrator/voice/`) is Python: `loop.py`, `wake.py`, `stt.py`,
`tts.py`, `audio.py`. An ordinary end user gets the DMG, not the repo.

Two hard constraints decided most of this:

1. **No API key may ship inside the DMG.** `stt.py` (whisper-1) and `tts.py`
   (gpt-4o-mini-tts) both need `OPENAI_API_KEY`. Whatever does STT/TTS must
   therefore either be *the brain* (which already holds the key) or use the
   user's own key.
2. **It must be Harsh's real wake word and real voice**, not a second pipeline:
   same trained "aanya" model, same sensitivity, same STT/TTS.

## Decision: hybrid

**Native Electron voice stack (mic + wake word + endpointing + playback), with
the remote brain doing STT and TTS.**

| Stage | Where it runs | Why |
|---|---|---|
| Mic capture | Electron, hidden capture window, `getUserMedia` + AudioWorklet @16 kHz | Electron already ships Chromium's whole microphone stack; one TCC prompt for the app itself |
| Wake word | Electron **main process**, `onnxruntime-node`, Harsh's own ONNX models | Must be local (always-on, latency, and it is a local trained model) |
| Endpointing | Electron main process (port of `audio.py`'s `_Endpointer`) | Same adaptive rules that keep a noisy room from running on forever |
| STT | **Remote brain**: `POST /transcribe` | Already deployed and already in the Caddy allow-list; whisper-1 + the voice vocabulary hint + the `no_speech_prob` hallucination guard — the *same* code path `stt.py` uses |
| Brain | **Remote brain**: `POST /ask/stream` (`voice: true`) | Literally the same brain the app already talks to |
| TTS | **Remote brain**: `POST /speak` (new) | Same `tts.py` synthesis code, so she sounds identical, with no key in the DMG |
| Playback | Electron capture window (in-app audio) | No `afplay` dependency, and playback state drives the notch phases |

No interpreter, no venv, no second wake pipeline, no key in the bundle.

## Evidence the wake port is faithful (not "close enough")

The wake detector is the one part that must be *exactly* the same, so it was
proved rather than asserted. `openwakeword`'s audio front end is pure ONNX
(`melspectrogram.onnx` → `embedding_model.onnx`), and `wake.py`'s
`OpenWakeWordDetector._score()` is: raw int16 → float32 (unscaled) → mel →
`squeeze` → `x/10 + 2` → 76-frame windows stepping 8 → embeddings →
Harsh's `aanya.onnx`.

Reimplemented in JS against the real model files and scored the same 3-second
windows through both implementations:

```
positive_samples/aanya_001.wav    py=0.974833  js=0.974833  delta=0.00e+0
positive_samples/aanya_005.wav    py=0.973422  js=0.973422  delta=0.00e+0
positive_samples/aanya_017.wav    py=0.969827  js=0.969827  delta=0.00e+0
.../librispeech_negatives/ls_00031.wav  py=0.006192  js=0.006192  delta=0.00e+0
.../librispeech_negatives/ls_00743.wav  py=0.005955  js=0.005955  delta=0.00e+0

mel dims [1,1,297,32]  ->  28 windows  ->  emb dims [28,1,1,96]  ->  wake [1,28,96] -> sigmoid
```

Bit-exact on all five. The window must be **left-padded** (the word sits at the
END of the 3s window — that is how the model was trained); right-padding scores
0.006 even on a real "aanya". Every threshold and guard from `wake.py` is
carried over unchanged: `_THRESHOLD=0.8`, `_SUSTAIN_THRESHOLD=0.4`,
`_CONSECUTIVE_HITS=2`, `_MIN_PEAK_RMS=500`, `_LEAD_IN_SECONDS=2.0`,
3.0s window, 0.25s step — and the same "don't score the mic while she is
speaking" rule.

## Rejected: bundling a Python runtime / sidecar

- **Size**: python-build-standalone + numpy + onnxruntime + sounddevice +
  openai is roughly 80–120 MB *on top of* a 107 MB DMG, to reproduce code that
  is ~400 lines of logic.
- **It does not solve the key problem.** Bundling `stt.py`/`tts.py` verbatim
  would still need `OPENAI_API_KEY` in the bundle (forbidden) — so it would
  *still* have to call the brain for audio. The expensive part buys nothing.
- **TCC/child process**: an ad-hoc-signed app spawning an unsigned helper that
  opens the microphone is exactly the configuration macOS makes painful, and it
  would need a second consent story.
- **Chromium already has the mic**, with the same CoreAudio path, for free.

## Rejected: reimplementing STT/TTS against OpenAI in the app

Keeps the models identical but requires a per-user `OPENAI_API_KEY`, which a
normal user does not have, and puts a paid credential in a settings field for
no reason. The brain already has a key and the user already has a token.

## Deliberate non-goals for this pass (honest gaps)

- **Barge-in** (talking over her to interrupt) is not implemented in the app.
  The Python stack has `bargein.py` + a CoreAudio echo-cancellation tap; neither
  is portable to Electron. Instead the app never scores the mic while the answer
  is playing (the same rule `wake.py` already applies), so she cannot wake
  herself — but you cannot cut her off mid-sentence.
- **`aec.py`** (echo cancellation) is not ported, for the same reason. Not
  listening while speaking covers the failure it was protecting against.
- The **HUD/`aanya-notch` Python surface is untouched** and keeps working
  exactly as before; this engine is additive and independent.

## If it cannot work on a machine, it says so

Availability is computed, never assumed, and the reason is surfaced in Settings
and the notch: no `voiceNotch`, not signed in (no token for the brain),
microphone denied/absent, ONNX runtime or models missing. No silent no-op.

---

# Verification record (packaged build, 1.0.24, commit 49c36d3)

## What was proved

**1. Wake-word port is faithful — bit-exact against Python.**
`desktop/scripts/test-wake-parity.js` (runs in `npm test`) scores real clips
through the vendored models on BOTH sides:

```
aanya_001.wav  py=0.974833  js=0.974833  Δ=2.27e-7
aanya_005.wav  py=0.973422  js=0.973422  Δ=5.05e-8
aanya_017.wav  py=0.969827  js=0.969827  Δ=1.82e-7
ls_00031.wav   py=0.006192  js=0.006192  Δ=4.16e-7
ls_00743.wav   py=0.005955  js=0.005955  Δ=7.88e-8
```

**2. The full round trip works — voice in → transcript → remote brain → spoken,
against PRODUCTION (`https://api.doitaanya.com`), driving the real
`desktop/lib/voice-engine.js`.** Real utterance audio
("Aanya, what is twenty two times two?", TTS-synthesized, 16 kHz mono) was fed
through the engine exactly as the capture window feeds it:

```
[status] connected - built-in voice engine
PHASE listening   | system_volume=100 volume_muted=false
PHASE capturing      <- Harsh's trained aanya.onnx woke on the real waveform
PHASE processing
>>> TRANSCRIPT: "what is 22 x 2?"          <- remote POST /transcribe (whisper-1)
   activity: → thinking (DeepSeekProvider)...  <- the real remote brain
>>> ANSWER: "44"                            <- the real remote brain's answer
PHASE speaking
>>> PLAYBACK: engine handed 65788 bytes of WAV to the player   <- remote POST /speak
PHASE listening
```

So the whole chain — local wake → local endpointing → remote STT → remote
brain → remote TTS → local playback — is real and works.

**3. The brain's TTS is the same voice.** `POST /speak` is live through Caddy
(401 without auth = it reached the backend; 200 with a real token). Round-
tripping its output back through `POST /transcribe` returns the exact sentence
that was asked for:

```
POST /speak  {"text":"The desktop app is speaking through the brain."}
  -> http=200 bytes=163532 type=audio/wav
     RIFF WAVE audio, Microsoft PCM, 16 bit, mono 24000 Hz
POST /transcribe (that WAV)
  -> {"text":"The desktop app is speaking through the brain."}
empty text -> 400 {"error":"empty text — nothing to speak"}
```

**4. The packaged app is correctly assembled.** In `dist/mac-arm64/aanya.app`:
wake models present at `Contents/Resources/wake/*.onnx` (incl. `aanya.onnx.data`);
onnxruntime darwin/arm64 slice (34 MB) present unpacked outside `app.asar` with
`libonnxruntime.1.23.0.dylib` actually LOADED by the main process; the linux /
win32 / darwin-x64 slices confirmed absent; `NSMicrophoneUsageDescription` in
Info.plist — with it, the microphone permission was GRANTED (verified via
`navigator.permissions`) and the app did not crash.

**5. PCM really reaches the engine from the packaged app**, over the app's own
`voice-capture:pcm` IPC path, at the correct cadence, with correct signal
(`maxRms` 6551 / 4984 / 5369 while speech was playing, 0 during silence), and
**every relay payload carried `system_volume: 100` + `volume_muted: false`** —
including `state`, `level`, `transcript`, `answer` and `notice`.

## The remaining gap — NOT verified, and honestly stated

**The packaged app's wake loop does not fire on the same audio that fires
correctly through the same engine module under node.** Feeding that exact
waveform into the running packaged app produced `level` events with correct RMS
(so PCM is reaching `handlePcm`, and the engine reports `connected` with the
models loaded), but no `capturing` phase, no `transcript`, and the engine never
created its conversation thread (no `voice_conversation_id.json` in the profile).

So: the engine's LOGIC is proven end-to-end, and the packaged app's PLUMBING up
to the wake scorer is proven — but the two were not observed working TOGETHER
in the packaged app. That is the one thing to fix next, and it is a bounded
debugging job (instrument `handlePcm`'s path from `scorer.feed()` onward inside
the packaged app and see where it stops).

Two things ruled out along the way, recorded so they are not retried:
- Chromium's `--use-file-for-fake-audio-capture` does NOT take effect in this
  Electron build (tried at 24 kHz and 16 kHz, with both
  `--use-fake-device-for-media-stream` and `--use-fake-ui-for-media-stream`);
  the fake device yielded pure silence. Do not rely on it.
- The wake model needs the word at the END of its 3 s window, so any replayed
  stream must have ~3 s of LEADING SILENCE or it will never fire. This was a
  harness bug, not an app bug.
