'use strict';

/**
 * On-device speech-to-text with the Moonshine model through onnxruntime-node
 * (the runtime the wake word already ships). English. Used by dictation on
 * Windows and Linux, where there is no system recogniser we can rely on.
 *
 * The model takes raw 16 kHz audio directly (no spectrogram step) and its cost
 * grows with the length of the clip, which is what makes re-transcribing a
 * growing phrase every second cheap enough for live text.
 *
 * Files expected in the model folder (fetched at build time by
 * scripts/fetch-stt-model.js): config.json, tokenizer.json, encoder.onnx,
 * decoder.onnx (the "merged" decoder: one graph for the first step and the
 * cached steps, selected by `use_cache_branch`).
 */

const fs = require('fs');
const path = require('path');

const SAMPLE_RATE = 16000;
const MODEL_FILES = ['config.json', 'tokenizer.json', 'encoder.onnx', 'decoder.onnx'];
// The model's own guidance: about 6.5 tokens per second of speech is the most
// real speech produces; past that a decode is repeating itself.
const TOKENS_PER_SECOND = 6.5;
const MIN_SAMPLES = Math.round(SAMPLE_RATE * 0.25);

function modelPresent(dir) {
  try {
    return !!dir && MODEL_FILES.every((f) => fs.statSync(path.join(dir, f)).size > 0);
  } catch {
    return false;
  }
}

/** id → text, following the tokenizer's own decoder: "▁" is a space, <0xNN>
 *  tokens are raw bytes (joined and read as UTF-8), specials are dropped. */
function buildDetokenizer(tokenizerJson) {
  const vocab = tokenizerJson.model && tokenizerJson.model.vocab ? tokenizerJson.model.vocab : {};
  const byId = [];
  for (const [tok, id] of Object.entries(vocab)) byId[id] = tok;
  const special = new Set();
  for (const a of tokenizerJson.added_tokens || []) {
    if (a.special) special.add(a.id);
    if (byId[a.id] === undefined) byId[a.id] = a.content;
  }
  const BYTE = /^<0x([0-9A-Fa-f]{2})>$/;
  return function detokenize(ids) {
    let out = '';
    let bytes = [];
    const flush = () => {
      if (bytes.length) {
        out += Buffer.from(bytes).toString('utf8');
        bytes = [];
      }
    };
    for (const id of ids) {
      if (special.has(id)) continue;
      const tok = byId[id];
      if (tok === undefined) continue;
      const m = BYTE.exec(tok);
      if (m) { bytes.push(parseInt(m[1], 16)); continue; }
      flush();
      out += tok;
    }
    flush();
    return out.replace(/▁/g, ' ').replace(/\s+/g, ' ').trim();
  };
}

/**
 * @param {{ modelDir: string, ort?: object, threads?: number }} opts
 * @returns {Promise<{ transcribe: (samples: Float32Array) => Promise<string>, dispose: () => Promise<void> }>}
 */
async function createMoonshine(opts) {
  const modelDir = opts.modelDir;
  if (!modelPresent(modelDir)) throw new Error('speech model files are missing');
  const ort = opts.ort || require('onnxruntime-node');
  const config = JSON.parse(fs.readFileSync(path.join(modelDir, 'config.json'), 'utf8'));
  const detokenize = buildDetokenizer(JSON.parse(fs.readFileSync(path.join(modelDir, 'tokenizer.json'), 'utf8')));
  const bos = Number.isInteger(config.decoder_start_token_id) ? config.decoder_start_token_id : 1;
  const eos = Number.isInteger(config.eos_token_id) ? config.eos_token_id : 2;
  const heads = config.decoder_num_attention_heads || 8;
  const headDim = Math.round((config.hidden_size || 416) / heads);

  const sessionOptions = {
    intraOpNumThreads: Math.max(1, opts.threads || 2),
    interOpNumThreads: 1,
    graphOptimizationLevel: 'all',
  };
  const encoder = await ort.InferenceSession.create(path.join(modelDir, 'encoder.onnx'), sessionOptions);
  const decoder = await ort.InferenceSession.create(path.join(modelDir, 'decoder.onnx'), sessionOptions);
  const pastNames = decoder.inputNames.filter((n) => n.startsWith('past_key_values.'));
  const presentFor = (pastName) => pastName.replace('past_key_values.', 'present.');
  const encInput = encoder.inputNames[0];
  const encOutput = encoder.outputNames[0];
  const emptyPast = () => new ort.Tensor('float32', new Float32Array(0), [1, heads, 0, headDim]);

  let chain = Promise.resolve();

  async function run(samples) {
    let audio = samples;
    if (audio.length < MIN_SAMPLES) {
      const padded = new Float32Array(MIN_SAMPLES);
      padded.set(audio);
      audio = padded;
    }
    const enc = await encoder.run({ [encInput]: new ort.Tensor('float32', audio, [1, audio.length]) });
    const hidden = enc[encOutput];
    const maxTokens = Math.max(4, Math.ceil((audio.length / SAMPLE_RATE) * TOKENS_PER_SECOND) + 2);

    const ids = [];
    let token = bos;
    let past = {};
    for (const n of pastNames) past[n] = emptyPast();
    for (let step = 0; step < maxTokens; step++) {
      const feeds = {
        input_ids: new ort.Tensor('int64', BigInt64Array.from([BigInt(token)]), [1, 1]),
        encoder_hidden_states: hidden,
        use_cache_branch: new ort.Tensor('bool', Uint8Array.from([step === 0 ? 0 : 1]), [1]),
        ...past,
      };
      const out = await decoder.run(feeds);
      const logits = out.logits.data;
      const vocab = out.logits.dims[out.logits.dims.length - 1];
      const offset = logits.length - vocab;
      let best = 0;
      let bestVal = -Infinity;
      for (let i = 0; i < vocab; i++) {
        const v = logits[offset + i];
        if (v > bestVal) { bestVal = v; best = i; }
      }
      if (best === eos) break;
      ids.push(best);
      token = best;
      const next = {};
      for (const n of pastNames) {
        // The cross-attention cache is only produced on the first step; later
        // steps return an empty placeholder, so keep the first one.
        const isEncoderSide = n.includes('.encoder.');
        next[n] = isEncoderSide && step > 0 ? past[n] : out[presentFor(n)];
      }
      past = next;
    }
    return detokenize(ids);
  }

  return {
    /** One transcription at a time: calls queue behind each other. */
    transcribe(samples) {
      const p = chain.then(() => run(samples));
      chain = p.catch(() => {});
      return p;
    },
    async dispose() {
      try { await chain; } catch { /* ignore */ }
      try { await encoder.release(); } catch { /* ignore */ }
      try { await decoder.release(); } catch { /* ignore */ }
    },
  };
}

module.exports = { createMoonshine, modelPresent, buildDetokenizer, MODEL_FILES, SAMPLE_RATE };
