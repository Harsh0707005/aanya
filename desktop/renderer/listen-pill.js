'use strict';

(function () {
  const pill = document.getElementById('pill');
  const label = document.getElementById('label');
  const time = document.getElementById('time');
  const stop = document.getElementById('stop');
  const bars = Array.from(document.querySelectorAll('#bars i'));
  const SHAPE = [0.6, 1, 0.8, 0.5];

  function fmt(ms) {
    const s = Math.max(0, Math.round((ms || 0) / 1000));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const mm = h ? String(m).padStart(2, '0') : String(m);
    return `${h ? `${h}:` : ''}${mm}:${String(s % 60).padStart(2, '0')}`;
  }

  function render(st) {
    if (!st) return;
    pill.dataset.phase = st.phase;
    if (st.phase === 'starting') label.textContent = 'Starting…';
    else if (st.phase === 'stopping') label.textContent = 'Stopping…';
    else if (st.phase === 'finishing') label.textContent = 'Writing the notes…';
    else label.textContent = st.system === false && st.phase === 'listening' ? 'Listening · microphone only' : 'aanya is listening';
    time.textContent = fmt(st.elapsedMs);
    stop.disabled = st.phase !== 'listening';
    const lv = st.level || {};
    const loud = Math.min(1, Math.max(lv.mic || 0, lv.system || 0) / 0.08);
    bars.forEach((b, i) => { b.style.height = `${3 + Math.round(13 * loud * SHAPE[i])}px`; });
  }

  stop.addEventListener('click', () => {
    stop.disabled = true;
    if (window.aanyaListenPill) window.aanyaListenPill.stop().catch(() => {});
  });

  if (window.aanyaListenPill) window.aanyaListenPill.onState(render);
})();
