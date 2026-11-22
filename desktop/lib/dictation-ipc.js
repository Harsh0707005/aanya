'use strict';

/**
 * IPC between the chat window and lib/dictation.js.
 *
 *   dictation:start   invoke → { ok, engine } | { ok:false, reason }
 *   dictation:chunk   send   ← 16 kHz mono Int16 PCM (ArrayBuffer)
 *   dictation:stop    invoke → { ok, text, source, fellBack, error? }
 *   dictation:cancel  invoke
 *   dictation:partial event  → { text }   the whole transcript so far
 *   dictation:limit   event  → {}         the recording reached its maximum length
 */
function registerDictationIpc({ ipcMain, dictation, askMic, onActiveChange = () => {}, log = () => {} }) {
  let owner = null;
  const sendTo = (sender, channel, payload) => {
    try { if (sender && !sender.isDestroyed()) sender.send(channel, payload); } catch { /* ignore */ }
  };
  const setActive = (on) => { try { onActiveChange(on); } catch { /* ignore */ } };

  ipcMain.handle('dictation:start', async (event) => {
    let mic = { granted: true };
    try { mic = await askMic(); } catch { mic = { granted: true }; }
    if (!mic.granted) return { ok: false, reason: 'mic_denied' };
    const sender = event.sender;
    owner = sender;
    setActive(true);
    try {
      const info = await dictation.start({
        onPartial: (text) => sendTo(sender, 'dictation:partial', { text }),
        onLimit: () => sendTo(sender, 'dictation:limit', {}),
      });
      return { ok: true, engine: info.engine };
    } catch (err) {
      setActive(false);
      log(`[dictation] start failed: ${err && err.message ? err.message : err}`);
      return { ok: false, reason: 'failed' };
    }
  });

  ipcMain.on('dictation:chunk', (event, chunk) => {
    if (event.sender !== owner) return;
    try { dictation.feed(chunk); } catch { /* ignore */ }
  });

  ipcMain.handle('dictation:stop', async () => {
    try {
      const res = await dictation.stop();
      return { ok: true, ...res };
    } catch (err) {
      return { ok: false, text: '', error: String((err && err.message) || err) };
    } finally {
      owner = null;
      setActive(false);
    }
  });

  ipcMain.handle('dictation:cancel', async () => {
    try { dictation.cancel(); } finally { owner = null; setActive(false); }
    return { ok: true };
  });
}

module.exports = { registerDictationIpc };
