'use strict';

/**
 * Notch surface renderer — driven by voice relay events from main.
 * Spring + level meter ported from orchestrator/hud/notch/surface.py.
 */

(function () {
  const BAND_H = 32;
  const H_COLLAPSED = 32;
  const H_COMPACT = 46;
  const H_EXPANDED = 94;
  const CONTENT_H_COMPACT = 14;
  const CONTENT_H_EXPANDED = 62;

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
  ]);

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

    if (next === 'idle' || next === 'notice_done') {
      toolName = '';
      stopDecay();
      bars = new Array(N_BARS).fill(0);
      hideAllScenes();
      setTargetHeight(H_COLLAPSED);
      return;
    }

    if (next === 'listening') {
      stopDecay();
      bars = new Array(N_BARS).fill(0);
      showScene('listening');
      setTargetHeight(H_COMPACT);
      return;
    }

    if (next === 'capturing') {
      showScene('capturing');
      setTargetHeight(H_COMPACT);
      paintBars();
      startDecay();
      return;
    }

    if (next === 'processing') {
      stopDecay();
      bars = new Array(N_BARS).fill(0);
      showScene('processing');
      if (toolLabel) {
        if (toolName) {
          toolLabel.textContent = ('working — ' + toolName).slice(0, 42);
          toolLabel.hidden = false;
        } else {
          toolLabel.hidden = true;
        }
      }
      setTargetHeight(H_COMPACT);
      return;
    }

    if (next === 'speaking') {
      stopDecay();
      showScene('speaking');
      if (answerEl) {
        answerEl.textContent = (answer || transcript || '').trim();
      }
      setTargetHeight(H_EXPANDED);
      return;
    }

    if (next === 'muted' || next === 'keyboard') {
      stopDecay();
      showScene('quiet');
      if (quietLabel) quietLabel.textContent = next === 'muted' ? 'muted' : 'type';
      setTargetHeight(H_COMPACT);
      return;
    }

    if (next === 'notice') {
      stopDecay();
      showScene('notice');
      setTargetHeight(H_COMPACT);
      return;
    }

    if (next === 'unavailable') {
      stopDecay();
      showScene('unavailable');
      setTargetHeight(H_COMPACT);
      return;
    }

    // Unknown — restore previous without wedging.
    phase = prev;
  }

  function onNotice(text) {
    noticeToken += 1;
    const token = noticeToken;
    if (noticeLabel) noticeLabel.textContent = String(text || '').slice(0, 40);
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

  function handlePayload(payload) {
    if (!payload || typeof payload !== 'object') return;
    const kind = payload.kind;
    const data = payload.data && typeof payload.data === 'object' ? payload.data : {};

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
        answerEl.textContent = transcript.trim();
      }
      return;
    }
    if (kind === 'tool') {
      toolName = String(data.name || '').replace(/_/g, ' ');
      if (phase === 'processing' && toolLabel) {
        toolLabel.textContent = ('working — ' + toolName).slice(0, 42);
        toolLabel.hidden = !toolName;
      }
      return;
    }
    if (kind === 'answer') {
      answer = String(data.text || '');
      if (phase === 'speaking' && answerEl) {
        answerEl.textContent = (answer || transcript || '').trim();
      }
      return;
    }
    if (kind === 'notice') {
      onNotice(data.text);
      return;
    }
    if (kind === 'task') {
      const detail = String(data.title || data.detail || '');
      if (detail && phase === 'processing') {
        toolName = detail.slice(0, 40);
        if (toolLabel) {
          toolLabel.textContent = ('working — ' + toolName).slice(0, 42);
          toolLabel.hidden = false;
        }
      }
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
