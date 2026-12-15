// Shows a reply as it is being written. Text arrives from the server in uneven
// bursts; this reveals it at a steady pace, faster when it has fallen behind,
// so it reads as writing. `flush` runs on through whatever is left, then calls
// back, so a short reply is written out instead of popping in.
export function createWriter(paint: (text: string) => void, instant = false) {
  let target = '';
  let shown = 0;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let after: (() => void) | null = null;
  const TICK = 33;

  const stop = () => {
    if (timer) clearTimeout(timer);
    timer = null;
  };
  const step = () => {
    timer = null;
    const behind = target.length - shown;
    if (behind > 0) {
      shown += Math.max(2, Math.ceil(behind / (after ? 7 : 10)));
      if (shown < target.length) {
        // End on a whole word, so a word never grows letter by letter.
        const space = target.indexOf(' ', shown);
        if (space > 0 && space - shown < 14) shown = space + 1;
      } else shown = target.length;
      paint(target.slice(0, shown));
    }
    if (shown < target.length) timer = setTimeout(step, TICK);
    else if (after) {
      const done = after;
      after = null;
      done();
    }
  };
  return {
    begin() {
      stop();
      target = '';
      shown = 0;
      after = null;
    },
    push(text: string) {
      target += text;
      if (instant) {
        shown = target.length;
        paint(target);
      } else if (!timer) step();
    },
    // The finished reply. Keeps what is already on screen when it is the start of it.
    flush(final: string, done: () => void) {
      stop();
      const seen = target.slice(0, shown);
      // The finished text can differ a little from the preview (tidied quotes);
      // carry on from the same length rather than starting over.
      shown = final.startsWith(seen) ? shown : Math.min(shown, final.length);
      target = final;
      if (instant || final.length - shown > 1200) {
        done();
        return;
      }
      after = done;
      step();
    },
    stop() {
      stop();
      const done = after;
      after = null;
      if (done) done();
    },
  };
}
