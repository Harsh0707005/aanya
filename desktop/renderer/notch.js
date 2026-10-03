'use strict';

/**
 * Notch surface renderer — driven by voice relay events from main.
 * Spring + level meter ported from orchestrator/hud/notch/surface.py.
 *
 * The notch is a GLANCEABLE INDICATOR, not a reader. While speaking it shows a
 * few words (a short leading phrase), never the full answer: the answer is
 * spoken by TTS and listed in the main conversation view. Phases that show
 * text use a 321px-wide silhouette; the speaking panel is 72px tall. Text
 * shortening and the device-volume decision live in ../lib/notch-copy.js so
 * they are unit-testable; this file only moves pixels and states.
 *
 * Device volume arrives on the relay event as `system_volume` (0-100, or
 * null/absent when unknown) and `volume_muted` (boolean). Absent/null means
 * unknown and shows NO warning — the surface never guesses.
 */

(function () {
  const BAND_H = 32;
  const H_COLLAPSED = 32;
  const H_COMPACT = 46;
  const H_EXPANDED = 94;
  const H_WIDE = 72;
  const NOTCH_W = 179;
  const NOTCH_WIDE_W = 321;
  const CONTENT_H_COMPACT = 14;
  const CONTENT_H_EXPANDED = 62;

  const WIDE_PHASES = new Set(['speaking', 'notice', 'unavailable', 'muted', 'keyboard']);

  const LEVEL_FS = 32768;
  const LEVEL_DB_FLOOR = -60;
  const LEVEL_DB_CEIL = -12;
  const N_BARS = 6;
  const BAR_MIN_H = 2;
  const BAR_PAD = 2;

  const SPRING_STIFFNESS = 180;
  const SPRING_DAMPING = 22;
  const ANIM_DT = 1 / 60;
  const ANIM_MAX_S = 0.40;

  const NOTICE_MS = 1600;

  const KNOWN_PHASES = new Set([
    'idle',
    'listening',
    'capturing',
    'processing',
    'speaking',
    'muted',
    'keyboard',
    'notice',
    'notice_done',
    'unavailable',
    'working',
  ]);

  // Shared pure logic (loaded as a plain <script> before this file). The
  // fallback keeps the surface single-line and warning-free if that script is
  // ever missing — the honest direction: never render a paragraph, never guess
  // a volume.
  const NotchCopy = (typeof window !== 'undefined'
    && window.NotchCopy
    && typeof window.NotchCopy.summarize === 'function')
    ? window.NotchCopy
    : {
      summarize: (t) => String(t == null ? '' : t).replace(/\s+/g, ' ').trim().slice(0, 40),
      readVolume: () => ({}),
      combineVolume: (prev) => prev || { system_volume: null, volume_muted: null },
      volumeWarning: () => null,
    };

  function rmsToLevel(rms) {
    const value = Math.max(0, Number(rms) || 0);
    if (value <= 0) return 0;
    const db = 20 * Math.log10(value / LEVEL_FS);
    const span = LEVEL_DB_CEIL - LEVEL_DB_FLOOR;
    if (span <= 0) return 0;
    return Math.max(0, Math.min(1, (db - LEVEL_DB_FLOOR) / span));
  }

  function levelBarHeight(norm, contentH) {
    const maxH = Math.max(4, contentH - 2 * BAR_PAD);
    return Math.max(BAR_MIN_H, Math.min(maxH, Number(norm) * maxH));
  }

  const notchEl = document.getElementById('notch');
  const scenes = {
    listening: document.getElementById('scene-listening'),
    capturing: document.getElementById('scene-capturing'),
    processing: document.getElementById('scene-processing'),
    speaking: document.getElementById('scene-speaking'),
    quiet: document.getElementById('scene-quiet'),
    notice: document.getElementById('scene-notice'),
    unavailable: document.getElementById('scene-unavailable'),
  };
  const barsEl = document.getElementById('bars');
  const barNodes = barsEl ? Array.from(barsEl.querySelectorAll('.bar')) : [];
  const toolLabel = document.getElementById('tool-label');
  const answerEl = document.getElementById('answer');
  const volWarn = document.getElementById('vol-warn');
  const volText = document.getElementById('vol-text');
  const quietLabel = document.getElementById('quiet-label');
  const noticeLabel = document.getElementById('notice-label');

  let phase = 'idle';
  let height = H_COLLAPSED;
  let targetH = H_COLLAPSED;
  let vel = 0;
  let rafId = null;
  let animStarted = 0;
  let bars = new Array(N_BARS).fill(0);
  let decayRaf = null;
  let toolName = '';
  let answer = '';
  let transcript = '';
  let noticeToken = 0;
  let noticeTimer = null;
  // Last known device output volume. Fields are null until the engine reports
  // them; null means "unknown" everywhere downstream.
  let volume = { system_volume: null, volume_muted: null };

  function setNotchWidth(px) {
    if (notchEl) notchEl.style.width = px + 'px';
  }

  function setHeightImmediate(h) {
    height = h;
    notchEl.style.height = h + 'px';
  }

  function stopSpring() {
    if (rafId != null) {
      cancelAnimationFrame(rafId);
      rafId = null;
    }
  }

  function springTick(now) {
    rafId = null;
    const elapsed = (now - animStarted) / 1000;
    const force = SPRING_STIFFNESS * (targetH - height);
    vel += (force - SPRING_DAMPING * vel) * ANIM_DT;
    height += vel * ANIM_DT;
    const settled =
      (Math.abs(targetH - height) < 0.3 && Math.abs(vel) < 1.0)
      || elapsed >= ANIM_MAX_S;
    if (settled) {
      height = targetH;
      vel = 0;
      setHeightImmediate(height);
      return;
    }
    notchEl.style.height = height + 'px';
    rafId = requestAnimationFrame(springTick);
  }

  function setTargetHeight(h) {
    targetH = Math.max(H_COLLAPSED, h);
    if (Math.abs(height - targetH) < 0.25 && Math.abs(vel) < 0.5) {
      setHeightImmediate(targetH);
      stopSpring();
      return;
    }
    if (rafId == null) {
      animStarted = performance.now();
      rafId = requestAnimationFrame(springTick);
    }
  }

  function stopDecay() {
    if (decayRaf != null) {
      cancelAnimationFrame(decayRaf);
      decayRaf = null;
    }
  }

  function paintBars() {
    const contentH = CONTENT_H_COMPACT;
    for (let i = 0; i < barNodes.length; i++) {
      const h = levelBarHeight(bars[i] || 0, contentH);
      barNodes[i].style.height = h + 'px';
    }
  }

  function decayTick() {
    decayRaf = null;
    if (phase !== 'capturing') return;
    let changed = false;
    for (let i = 0; i < bars.length; i++) {
      let nv = bars[i] * 0.88;
      if (nv < 0.01) nv = 0;
      if (nv !== bars[i]) {
        bars[i] = nv;
        changed = true;
      }
    }
    if (changed) paintBars();
    decayRaf = requestAnimationFrame(decayTick);
  }

  function startDecay() {
    if (decayRaf == null) {
      decayRaf = requestAnimationFrame(decayTick);
    }
  }

  function hideAllScenes() {
    for (const key of Object.keys(scenes)) {
      if (scenes[key]) scenes[key].hidden = true;
    }
  }

  function showScene(name) {
    hideAllScenes();
    if (scenes[name]) scenes[name].hidden = false;
  }

  /**
   * Show/hide the low-or-muted device volume warning.
   * Scoped to the speaking phase: that is the only phase where the user's
   * output volume decides whether they actually hear her. If aanya starts
   * speaking while already muted the warning is simply there from the first
   * paint, so no separate transient path is needed.
   * @returns {boolean} whether anything changed (so callers can repaint lazily)
   */
  function paintVolumeWarning() {
    if (!volWarn) return false;
    const warning = phase === 'speaking' ? NotchCopy.volumeWarning(volume) : null;
    const nextHidden = !warning;
    const nextText = warning ? warning.text : '';
    const nextLevel = warning ? warning.level : '';
    const changed = volWarn.hidden !== nextHidden
      || volWarn.dataset.level !== nextLevel
      || (volText && volText.textContent !== nextText);
    if (!changed) return false;
    volWarn.hidden = nextHidden;
    volWarn.dataset.level = nextLevel;
    if (volText) volText.textContent = nextText;
    return true;
  }

  function paintSpeaking() {
    if (answerEl) {
      answerEl.textContent = NotchCopy.summarize(answer || transcript || '');
    }
    paintVolumeWarning();
  }

  function clearNoticeTimer() {
    if (noticeTimer != null) {
      clearTimeout(noticeTimer);
      noticeTimer = null;
    }
  }

  function renderPhase(next) {
    if (!KNOWN_PHASES.has(next)) return;
    const prev = phase;
    phase = next;
    if (notchEl) notchEl.dataset.phase = phase;
    setNotchWidth(WIDE_PHASES.has(next) ? NOTCH_WIDE_W : NOTCH_W);

    if (next === 'idle' || next === 'notice_done') {
      toolName = '';
      answer = '';
      transcript = '';
      if (answerEl) answerEl.textContent = '';
      stopDecay();
      bars = new Array(N_BARS).fill(0);
      hideAllScenes();
      paintVolumeWarning();
      // Snap the height immediately rather than trusting the rAF spring to
      // finish: 'idle' also orders the panel out (main process), and once
      // the window is hidden Electron stops servicing requestAnimationFrame
      // for it — a spring left mid-flight would never reach 32 and the DOM
      // would keep measuring whatever height it was at the instant it went
      // hidden. Mirrors orchestrator/hud/notch/surface.py::_collapse_out(),
      // which applies the collapsed height immediately and only then orders
      // the panel out.
      stopSpring();
      setHeightImmediate(H_COLLAPSED);
      setTargetHeight(H_COLLAPSED);
      return;
    }

    if (next === 'listening') {
      toolName = '';
      answer = '';
      transcript = '';
      if (answerEl) answerEl.textContent = '';
      stopDecay();
      bars = new Array(N_BARS).fill(0);
      showScene('listening');
      paintVolumeWarning();
      setTargetHeight(H_COMPACT);
      return;
    }

    if (next === 'capturing') {
      // A re-wake after idle must never flash the previous turn's answer.
      toolName = '';
      answer = '';
      transcript = '';
      if (answerEl) answerEl.textContent = '';
      showScene('capturing');
      paintVolumeWarning();
      setTargetHeight(H_COMPACT);
      paintBars();
      startDecay();
      return;
    }

    if (next === 'processing' || next === 'working') {
      // Dots only. Never a worker title, tool name, or "working — …" line —
      // that text is internal and it overflowed the notch.
      stopDecay();
      bars = new Array(N_BARS).fill(0);
      toolName = '';
      showScene('processing');
      paintVolumeWarning();
      if (toolLabel) {
        toolLabel.textContent = '';
        toolLabel.hidden = true;
      }
      setTargetHeight(H_COMPACT);
      return;
    }

    if (next === 'speaking') {
      stopDecay();
      showScene('speaking');
      paintSpeaking();
      setTargetHeight(H_WIDE);
      return;
    }

    if (next === 'muted' || next === 'keyboard') {
      stopDecay();
      showScene('quiet');
      paintVolumeWarning();
      if (quietLabel) quietLabel.textContent = next === 'muted' ? 'muted' : 'type';
      setTargetHeight(H_COMPACT);
      return;
    }

    if (next === 'notice') {
      stopDecay();
      showScene('notice');
      paintVolumeWarning();
      setTargetHeight(H_COMPACT);
      return;
    }

    if (next === 'unavailable') {
      stopDecay();
      showScene('unavailable');
      paintVolumeWarning();
      setTargetHeight(H_COMPACT);
      return;
    }

    // Unknown — restore previous without wedging.
    phase = prev;
  }

  function onNotice(text) {
    noticeToken += 1;
    const token = noticeToken;
    if (noticeLabel) noticeLabel.textContent = NotchCopy.summarize(String(text || ''));
    renderPhase('notice');
    clearNoticeTimer();
    noticeTimer = setTimeout(() => {
      noticeTimer = null;
      if (token !== noticeToken) return;
      if (phase === 'notice') {
        renderPhase('notice_done');
      }
    }, NOTICE_MS);
  }

  /**
   * Fold a volume reading out of one relay payload into the last known one.
   * Tolerant about where it sits: `data` is the normal home (main forwards the
   * relay event's data object verbatim), and we also read the outer payload in
   * case the field is lifted to the top level on the way through.
   * @returns {boolean} whether the last known reading changed
   */
  function absorbVolume(payload, data) {
    const before = volume;
    volume = NotchCopy.combineVolume(NotchCopy.combineVolume(volume, NotchCopy.readVolume(data)),
      NotchCopy.readVolume(payload));
    return volume.system_volume !== before.system_volume
      || volume.volume_muted !== before.volume_muted;
  }

  function handlePayload(payload) {
    if (!payload || typeof payload !== 'object') return;
    const kind = payload.kind;
    const data = payload.data && typeof payload.data === 'object' ? payload.data : {};

    // Volume can ride along on any event (state, a dedicated volume event, ...)
    // — read it first, then repaint only if it actually changed.
    const volumeChanged = absorbVolume(payload, data);
    if (volumeChanged && phase === 'speaking') {
      paintVolumeWarning();
    }

    if (kind === 'state') {
      const p = String(data.phase || '');
      if (!p) return;
      if (p === 'notice') {
        // state-driven notice without text — still show the scene
        renderPhase('notice');
        return;
      }
      renderPhase(p);
      return;
    }
    if (kind === 'level') {
      if (phase !== 'capturing') return;
      bars = bars.slice(1).concat([rmsToLevel(data.rms)]);
      paintBars();
      return;
    }
    if (kind === 'transcript') {
      transcript = String(data.text || '');
      if (phase === 'speaking' && answerEl && !answer) {
        paintSpeaking();
      }
      return;
    }
    if (kind === 'tool') {
      // Ignored on purpose. Tool names and raw streamed lines are not for
      // the notch. Work-in-flight is the dots indicator (processing / working).
      return;
    }
    if (kind === 'answer') {
      // The brain's short display form wins when present — a few words sized
      // for this surface. Fall back to the full text (still capped below by
      // NotchCopy.summarize) for an older or unsanitised payload.
      const display = typeof data.display === 'string' && data.display.trim() ? data.display : '';
      answer = display || String(data.text || '');
      if (phase === 'speaking' && answerEl) {
        paintSpeaking();
      }
      return;
    }
    if (kind === 'notice') {
      onNotice(data.text);
      return;
    }
    if (kind === 'task') {
      // Task titles are internal. The engine drives a `working` phase for
      // as long as background work is in flight; this surface only shows dots.
      return;
    }
    // Unknown kinds — ignore silently.
  }

  function applyEngineStatus(st) {
    if (!st) return;
    if (st.engine === 'unavailable' || (st.available === false && st.engine !== 'connected')) {
      if (phase === 'idle' || phase === 'notice_done' || phase === 'unavailable') {
        renderPhase('unavailable');
      }
    }
  }

  // Boot: collapsed, nothing visible below the band.
  setHeightImmediate(H_COLLAPSED);
  hideAllScenes();
  paintVolumeWarning();

  if (window.aanyaNotch) {
    window.aanyaNotch.onVoice((payload) => {
      try {
        handlePayload(payload);
      } catch {
        /* ignore */
      }
    });
    if (typeof window.aanyaNotch.onStatus === 'function') {
      window.aanyaNotch.onStatus((st) => {
        try {
          applyEngineStatus(st);
        } catch {
          /* ignore */
        }
      });
    }
    window.aanyaNotch.ready().then((st) => {
      try {
        applyEngineStatus(st);
      } catch {
        /* ignore */
      }
    }).catch(() => {});
  }
})();
