/**
 * AudioWorklet: post 30 ms (480-sample) Int16 mono blocks to the renderer.
 * Input is already at the AudioContext sample rate (we request 16000).
 *
 * processorOptions.channel tags the block ('raw' or 'proc') so main can
 * route the unprocessed mic to the wake scorer and the AEC'd mic to the
 * endpointer / barge-in detector. Default 'raw' keeps an old caller working.
 */
class PcmCaptureProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const opts = options && options.processorOptions;
    const ch = opts && opts.channel;
    this._channel = (ch === 'proc' || ch === 'processed') ? 'proc' : (ch || 'raw');
    this._pending = [];
    this._pendingLen = 0;
    this._blockSize = 480; // 30 ms @ 16 kHz
  }

  process(inputs) {
    const input = inputs[0];
    if (!input || !input[0] || input[0].length === 0) return true;
    const ch = input[0]; // Float32 [-1, 1]
    // Convert to Int16 and append.
    const i16 = new Int16Array(ch.length);
    for (let i = 0; i < ch.length; i++) {
      let s = ch[i];
      if (s > 1) s = 1;
      else if (s < -1) s = -1;
      i16[i] = s < 0 ? Math.round(s * 0x8000) : Math.round(s * 0x7fff);
    }
    this._pending.push(i16);
    this._pendingLen += i16.length;

    while (this._pendingLen >= this._blockSize) {
      const out = new Int16Array(this._blockSize);
      let filled = 0;
      while (filled < this._blockSize && this._pending.length) {
        const head = this._pending[0];
        const need = this._blockSize - filled;
        if (head.length <= need) {
          out.set(head, filled);
          filled += head.length;
          this._pending.shift();
        } else {
          out.set(head.subarray(0, need), filled);
          this._pending[0] = head.subarray(need);
          filled += need;
        }
      }
      this._pendingLen -= this._blockSize;
      this.port.postMessage(
        { channel: this._channel, data: out.buffer },
        [out.buffer]
      );
    }
    return true;
  }
}

registerProcessor('pcm-capture', PcmCaptureProcessor);
