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
