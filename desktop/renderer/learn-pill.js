'use strict';

(function () {
  const pill = document.getElementById('pill');
  const label = document.getElementById('label');
  const time = document.getElementById('time');
  const stop = document.getElementById('stop');

  function fmt(ms) {
    const s = Math.max(0, Math.round((ms || 0) / 1000));
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
  }

  function render(st) {
    if (!st) return;
    pill.dataset.phase = st.phase;
    const topic = st.topic ? ` · ${st.topic}` : '';
    if (st.phase === 'starting') label.textContent = 'Starting…';
    else if (st.phase === 'stopping') label.textContent = 'Stopping…';
    else if (st.phase === 'uploading' || st.phase === 'processing') label.textContent = 'Learning from it…';
    else label.textContent = `aanya is learning${topic}`;
    time.textContent = fmt(st.elapsedMs);
    stop.disabled = st.phase !== 'recording';
  }

  stop.addEventListener('click', () => {
    stop.disabled = true;
    if (window.aanyaLearnPill) window.aanyaLearnPill.stop().catch(() => {});
  });

  if (window.aanyaLearnPill) window.aanyaLearnPill.onState(render);
})();
