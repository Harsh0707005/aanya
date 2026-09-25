# Notch voice surface (`aanya-notch`)

**Status: working on this machine (mode a — notched Mac) as of 2026-09-26. Additive; nothing existing changed.**
No release was cut: `desktop/package.json` is untouched and stays at 1.0.24.

## What it is

A second, separate voice **surface**: a borderless non-activating panel that sits exactly inside the
physical notch band and, on the wake word, animates **downward** out of the notch, shows the live mic
level, then thinking, then aanya's spoken answer, then collapses back to nothing.

It is *not* a rewrite of the voice loop and *not* a website in a window. It is **a new renderer subscribed
to the existing bus** — structurally the same thing `orchestrator/hud/panel.py` already is.

## Architecture

* **Wake + voice are the real ones.** The surface runs `orchestrator.voice.loop.run_forever()` unchanged,
  which builds its detector through `orchestrator/voice/wake.py:create_detector()`. No new detector, no new
  keyword, no changed threshold, no new TTS/STT path. Same STT, same TTS, same barge-in.
  (`wake.py` and the trained models in `orchestrator/voice/models/` are untouched.)
* **States come from the real bus.** `orchestrator/voice/events.py` — `state`/`level`/`transcript`/`tool`/
  `answer`/`notice`/`task`. One `install(surface)` that marshals events onto the AppKit main thread.
* **Idle is free.** With nothing happening the window is `orderOut_` and no timer is running; the bus is a
  list check. There is no polling loop. The only timer is the level-meter decay and it is invalidated the
  instant the state leaves `capturing`.
* **Never steals focus.** `NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel`,
  `canBecomeKey`/`canBecomeMain` = `False`, `ignoresMouseEvents = True`, activation policy `Accessory`
  (no Dock icon, absent from Cmd-Tab), level `NSMainMenuWindowLevel + 3`, `hasShadow = False`,
  `collectionBehavior = canJoinAllSpaces | fullScreenAuxiliary | stationary | ignoresCycle`.

### Mic safety — one wake listener, structurally guaranteed

Only one process may own the microphone. This is enforced with a real lock, not a convention:

* `orchestrator/voice/mic_lock.py` — `fcntl.flock` (non-blocking) on `~/.aanya/voice_mic.lock`, owner pid
  written into it; `owner()` validates liveness.
* `aanya-notch` has two modes:
  * **owner** — it took the lock: it runs the real voice loop *in its own process* with the notch as the
    renderer, and serves an event relay. There is exactly one microphone consumer on the machine.
  * **attach** — the lock was already held by another voice loop: it **opens no audio device at all**
    (the wake module is not even imported in that path), connects to the owner's relay socket
    (`orchestrator/voice/relay.py`) and re-publishes those real events onto its local bus so the surface
    renders the *existing* loop's state. Logged explicitly:
    `[notch] attach mode — microphone NOT opened (owner: …)`.
* `aanya-voice` participates only opt-in: `AANYA_MIC_LOCK=1`. Default `aanya-voice` behaviour is unchanged.

## Files

New:
* `orchestrator/hud/notch/__init__.py` — `available()`, mode re-export
* `orchestrator/hud/notch/geometry.py` — mode detection + the notch rect (all window frames derive from it)
* `orchestrator/hud/notch/shape.py` — `notch_path()`: square top corners, rounded bottom (`BOTTOM_RADIUS = 14.0`)
* `orchestrator/hud/notch/surface.py` — `NotchPanel` + `NotchSurface` + `install()`
* `orchestrator/hud/notch/app.py` — `run()`: owns the main thread, voice loop on a daemon thread
* `orchestrator/notch_cli.py` — the `aanya-notch` entry point (owner/attach, `--status`)
* `orchestrator/voice/mic_lock.py` — the microphone lock
* `orchestrator/voice/relay.py` — unix-socket fan-out of the real bus (`~/.aanya/voice_events.sock`)
* `orchestrator/tests/test_notch_geometry.py` — geometry + text-layout + level-mapping tests (9 pass)
* `scripts/notch_wake_probe.py` — feeds real wake clips through the real detector offline
* `scripts/notch_drive_shots.py`, `scripts/notch_mic_evidence.py` — screenshot drive + mic evidence

Changed (both opt-in, defaults untouched):
* `pyproject.toml` — one added line: `aanya-notch = "orchestrator.notch_cli:main"`
* `orchestrator/voice_cli.py` — `AANYA_VOICE_SURFACE=notch` selects the notch app; `AANYA_VOICE_RELAY=1`
  starts the relay. With neither env var set the code path is bit-for-bit today's behaviour.

**Unchanged:** `orchestrator/hud/panel.py` — `git diff --stat -- orchestrator/hud/panel.py` is empty.

## Commands

```bash
# the notch surface (owner mode if the mic is free)
.venv/bin/aanya-notch                 # or: python -m orchestrator.notch_cli
.venv/bin/aanya-notch --status        # mode + exact geometry + who owns the mic
AANYA_NOTCH_DEBUG=1 .venv/bin/aanya-notch   # log every state transition + window frame
.venv/bin/aanya-notch --voice         # stubbed mode: fall through to terminal-only voice
# have the existing aanya-voice render the notch instead of the floating panel:
AANYA_VOICE_SURFACE=notch AANYA_VOICE_RELAY=1 .venv/bin/aanya-voice
```
`aanya-voice` and `aanya-notch` are mutually safe: whichever starts second either attaches
(no microphone) or reports the current owner — they can never both grab the input device.

## Modes

| mode | detection | state |
|---|---|---|
| (a) notched Mac | `safeAreaInsets.top > 0` + usable `auxiliaryTopLeftArea`/`auxiliaryTopRightArea` | **implemented** |
| (b) non-notched Mac | `safeAreaInsets.top == 0` on the main screen | detected, **stubbed** — clear message, optional terminal-only voice |
| (c) external display | main/chosen screen has no notch, or insets inconsistent | detected, **stubbed** |

Stubs print e.g. `[notch] detected mode=external. mode (c) not implemented in this build — main screen has
no notch …`. Nothing is faked.

## Geometry

Measured on this machine (MacBook Air M2, macOS 26.5.2 / 25F84, 1470×956 pt @2x) and used verbatim:
`NSScreen.safeAreaInsets.top = 32.0`, `auxiliaryTopLeftArea = (0,924,646,32)`,
`auxiliaryTopRightArea = (825,924,645,32)` ⇒ notch **x 646→825, 179 pt wide, 32 pt tall**, centre x 735.5.

The window always keeps its top edge at the screen top and grows downward
(`origin=(646, 956−H)`, `size=(179, H)`), so the top 32 pt sits behind the physical hardware notch and is
invisible. Collapsed H=32, compact H=46, expanded H=94.

## What I verified — with literal evidence

**1. Real wake, end-to-end, through the microphone.** Real wake clips were played out of the speakers and
picked up by the mic, and the **real** detector fired, driving the surface through the real bus. From the
live debug log of an owner-mode run (real `run_forever`, detector `OpenWakeWordDetector` — the same class
`create_detector()` builds on this machine, since no `aanya.ppn` is present):
```
[notch] owner mode — wake detector: OpenWakeWordDetector, mic held by pid 54944
[voice] listening for wake word 'aanya' (custom-trained (local) mode, manager).
● listening — say "aanya"
● capturing — go ahead, I'm listening...
[notch 39438.459] state listening -> capturing height=46.0 frame=(646.0, 910.0, 179.0, 46.0)
[voice] heard: how are you anya tell me a short fun fact about the moon
→ thinking (DeepSeekProvider)...
[voice] answer: Doing good! Here's one: the Moon always shows us the same face because it rotates
exactly once per orbit around Earth, so it's tidally locked, we never see the far side from home.
[notch 39509.017] state processing -> speaking height=46.0 frame=(646.0, 910.0, 179.0, 46.0)
[notch 39524.626] state speaking -> idle height=94.0 frame=(646.0, 862.0, 179.0, 94.0)
```
That is real audio → real detector → real STT → real DeepSeek → real TTS answer, with the surface tracking
it. (The `… -> speaking height=46.0` line reports the height at transition *start*, i.e. before the spring
to 94 — it is not the rendered speaking height; the frame in the following line is.)

**2. Real screenshots at 2x, measured, not eyeballed.** Captured with
`screencapture -x -R 616,0,238,200` (points, top-left origin → 476×400 px). Because this Mac's wallpaper is
near-black, every measurement is a **difference against an idle frame** or a search for the panel's pure
black (`max channel ≤ 6`), never a darkness threshold.

| shot | panel height | width @ top | top flush | accent shaping | answer text |
|---|---|---|---|---|---|
| `final_01_listening.png` | 45.5 pt | 179.0 pt | yes (y=0) | 1 group (breathing pill) | — |
| `final_02_capturing.png` | 45.5 pt | 179.0 pt | yes | 6 bars (spread 1.0 pt — see below) | — |
| `final_03_thinking.png` | 45.5 pt | 179.0 pt | yes | 3 groups (indeterminate dots) | — |
| `final_04_speaking.png` / `final_05_speaking2.png` | 93.5 pt | 179.0 pt | yes | — | 2 lines, y 45–55 & 58–68 |
| `final_06_capturing_fixed.png` | 45.5 pt | 179.0 pt | yes | **6 bars, heights [2,2,4,5,7,9] pt, spread 7.0** | — |
| `01_idle.png` == `05_collapsed.png` (md5 `76f694dfde7e95b4c02b815adb3351dd`) | 0 pt | — | — | nothing on screen | — |

Alignment is exact, not approximate: width `646.0 … 824.5` = **179.0 pt** (the notch band is 646→825) on
every state, top edge flush at y=0 with **square** top corners, bottom corners rounded with widths tapering
`177 @ d=11 → 168 @ d=4 → 159 @ d=1.5` pt, which back-solves to r ≈ 13–14 pt — consistent with the
`BOTTOM_RADIUS = 14.0` constant under antialiasing.

**The top-edge seam is clean.** Sampling the panel centre column across the notch's own bottom edge
(pt 32) in the listening state: values are pure black `(0,0,0)` continuously from pt 0 to pt 45.9 with a
max channel of 1 — no hairline, no gradient, no step where the drawn surface meets the hardware notch.
Below pt 46 it is the desktop `(14,13,11)`. There is no seam.

Visual judgement (vision pass on the 2x shots): the listening afforance reads as restrained amber, the
speaking panel as two well-spaced centred lines; the fill is pure black matching the notch, and the only
accent colour is aanya's warm amber (measured accent mean RGB ≈ **205,163,103**, the `#d9a35c` family).
No purple/blue/cyan/neon anywhere.

**3. State separation.** `listening` (pill), `capturing` (6-bar live meter), `thinking` (3 dots) are
measured as 1 / 6 / 3 distinct accent groups respectively — they are no longer confusable. During
`listening` (the wake-word wait) the loop publishes **no** `level` events at all — levels only exist in
`record_utterance` — so the meter is correctly reserved for `capturing`, where real rms actually flows.

**4. Two defects I found and had fixed** (both from looking at the real screenshots):
* the answer rendered as **4 cramped lines** filling the panel and running into the bottom corner curve
  (measured y 34.0→88.0 pt on a 93.5 pt panel) instead of the intended 2 — now capped at 2 lines with tail
  truncation, centred in the visible band with 25 pt clearance to the panel bottom;
* the level meter was **dead**: an auto-gain peak-hold (`_AUTO_GAIN_FLOOR = 250`) meant one loud first
  block pinned every later bar to its 2 pt floor (measured heights `[2,2,2,2,2,3]`, spread 1.0 pt). Replaced
  with a fixed dB map (−60 dBFS → 0, −12 dBFS → 1). Live re-measure: `[2,2,4,5,7,9]`, spread 7.0 pt.

**5. Existing behaviour intact.**
* `git diff --stat -- orchestrator/hud/panel.py` → **empty**.
* `.venv/bin/pytest orchestrator/tests/test_notch_geometry.py -q` → **9 passed**.
* `.venv/bin/pytest orchestrator/tests -q -k "voice or event or hud or wake or bus"` → **54 passed, 4 failed**.
  The 4 failures are in `test_browser_projector.py` / `test_hud_keyboard_mode.py` and assert on
  `panel.py`, which is byte-identical to HEAD — they are pre-existing and unrelated to this work.
* `aanya-notch --status` → `mode: notched` with the exact rect above; `mic owner: (none)`.
* The macOS microphone lock is released cleanly on exit (`mic_lock.owner()` → `None` after the run).
* `aanya-server` (pid 46551, 127.0.0.1:8010) and the dev Electron were left running throughout.

## What I could NOT verify

* **No human said "aanya" into the machine.** The wake proof above is a real detector firing on real audio
  captured by the real microphone — but the audio was the project's own recorded wake clips played out of
  the speakers, not a live human voice in the room.
* **AEC actively cancels speaker playback from the mic stream**, so a plain `afplay` cannot wake it. The
  tests above used a `/tmp` launcher that monkeypatches `aec.cancel_echo` to a pass-through **for that test
  process only** (no repo file touched). With AEC live, a wake must come from a real voice in the room.
  That is by design, but it means the E2E test above is a loopback, not an unmodified-path run.
* **Raw Porcupine path not exercised.** There is no `aanya.ppn` in `orchestrator/voice/models/`, so
  `create_detector()` returns `OpenWakeWordDetector` here. The Porcupine branch is the same shared code path
  but was not run.
* **Detector sensitivity is unchanged and imperfect**: on the real clips the `OpenWakeWordDetector` fired
  **5/30** times offline while silence never fired (`scripts/notch_wake_probe.py`). This is the *existing*
  tuned configuration — two consecutive frames above 0.8 plus a loudness gate — and was deliberately **not**
  changed. Reported as-is rather than tuned to make the demo look better.
* **The `attach` mode path was exercised structurally but not with a long live soak.** Attach mode opens no
  audio device (verified by code path and the absence of the wake import, plus the lock refusing a second
  `acquire`), but I did not run a two-process session for an extended period.
* **Idle is verified as geometrically absent** (byte-identical idle/collapsed frames, no timer), not by
  profiling CPU over hours.

## Research note (what real notch apps actually do)

Taken from Boring Notch's shipped source (`BoringNotchWindow.swift`, `BoringNotchSkyLightWindow.swift`,
`NotchShape.swift`, `boringNotchApp.swift`), then verified on macOS 26 here:
the surface is an `NSPanel` with `isFloatingPanel`, `isOpaque = false`, clear `backgroundColor`,
`isMovable = false`, `hasShadow = false`, `isReleasedWhenClosed = false`, `level = .mainMenu + 3`, and
`collectionBehavior = [.fullScreenAuxiliary, .stationary, .canJoinAllSpaces, .ignoresCycle]`, with
`canBecomeKey`/`canBecomeMain` returning `false` — that last pair is what keeps it from stealing focus, and
it is the detail that matters most in practice. Notch presence is detected exactly as
`screen.safeAreaInsets.top > 0`, and their shape uses a small top radius (6) with a larger bottom radius
(14); because our width equals the hardware notch width exactly, the top corners are left **square** so
there is no seam. All of these were confirmed to behave as documented on macOS 26.5.2.
