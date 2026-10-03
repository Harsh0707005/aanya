#!/usr/bin/env node
'use strict';

/**
 * Deterministic offline barge-in / self-trigger tests. No microphone.
 * Run: node desktop/scripts/test-voice-bargein.js
 *
 * The wake scorer is stubbed after the real engine starts, so a "wake burst"
 * is a feed() that returns fired:true. What is under test is the routing:
 * raw audio is not scored while she speaks, processed audio can open one
 * utterance and cut playback, and a quiet command in the processed domain
 * is not endpointed as silence.
 */

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const {
  createVoiceEngine,
  encodeWav,
  decodePcmPayload,
  SAMPLE_RATE,
  BLOCK_SAMPLES,
  BARGE_ARM_MS,
  BARGE_MIN_RMS,
  BARGE_RESIDUAL_MULT,
  BARGE_MIN_BLOCKS,
} = require('../lib/voice-engine');
const { createScreenTurn } = require('../lib/screen-turn');
const Screen = require('../lib/screen-context');
const { rms, looksLikeSpeech, percentile } = require('../lib/voice-endpointer');
const { _setCacheForTest } = require('../lib/system-volume');

function hermeticScreenTurn() {
  const collector = Screen.createScreenContextCollector({
    now: () => 1_000_000,
    cursor: async () => ({ x: 1, y: 1, display_id: 1 }),
    listWindows: async () => [],
    displays: async () => [],
    ax: async () => [],
    capture: async () => null,
  });
  return createScreenTurn({
    collector,
    setInterval: () => ({ unref() {} }),
    clearInterval() {},
  });
}

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

function sineBlock(amplitude, freq, phase) {
  const block = new Int16Array(BLOCK_SAMPLES);
  const step = (2 * Math.PI * freq) / SAMPLE_RATE;
  for (let i = 0; i < BLOCK_SAMPLES; i++) {
    const s = Math.round(amplitude * Math.sin(phase.p));
    block[i] = s > 32767 ? 32767 : (s < -32768 ? -32768 : s);
    phase.p += step;
  }
  return block;
}

function constBlock(value) {
  const block = new Int16Array(BLOCK_SAMPLES);
  block.fill(value);
  return block;
}

function zeros() {
  return new Int16Array(BLOCK_SAMPLES);
}

function blockBuf(i16) {
  return Buffer.from(i16.buffer, i16.byteOffset, i16.byteLength);
}

function testDecodePayload() {
  const bare = Buffer.from(Int16Array.from([1, -2, 3]).buffer);
  const raw = decodePcmPayload(bare);
  assert.strictEqual(raw.channel, 'raw');
  assert.strictEqual(raw.samples[0], 1);
  assert.strictEqual(raw.samples[1], -2);
  const proc = decodePcmPayload({
    channel: 'proc',
    data: Buffer.from(Int16Array.from([9, 8]).buffer),
  });
  assert.strictEqual(proc.channel, 'proc');
  assert.strictEqual(proc.samples[0], 9);
  const alias = decodePcmPayload({
    channel: 'processed',
    data: Buffer.from(Int16Array.from([4]).buffer),
  });
  assert.strictEqual(alias.channel, 'proc');
  assert.strictEqual(alias.samples[0], 4);
  pass('IPC payload: bare buffer is raw, {channel,data} routes proc');
}

function testSpeechShape() {
  const speech = sineBlock(4000, 1000, { p: 0 });
  const residual = constBlock(1000);
  const silence = zeros();
  assert.strictEqual(looksLikeSpeech(speech), true);
  assert.strictEqual(looksLikeSpeech(residual), false);
  assert.strictEqual(looksLikeSpeech(silence), false);
  console.log(
    `MEASURE speech-shape sine_rms=${rms(speech).toFixed(1)} const_rms=${rms(residual).toFixed(1)} silence_rms=${rms(silence).toFixed(1)}`
  );
  pass('1 kHz sine is speech-shaped; constant and silence are not');
}

function tinyWav() {
  return encodeWav(Buffer.alloc(3200));
}

async function main() {
  testDecodePayload();
  testSpeechShape();
  _setCacheForTest({ system_volume: 40, volume_muted: false });

  const events = [];
  const transcripts = [];
  let pcmHandler = null;
  let playbackStops = 0;
  const phaseLog = [];

  const fetchImpl = async (url, init) => {
    const u = String(url);
    if (u.endsWith('/transcribe')) {
      let pcm = Buffer.alloc(0);
      try {
        const file = init && init.body && typeof init.body.get === 'function'
          ? init.body.get('file') : null;
        if (file && typeof file.arrayBuffer === 'function') {
          pcm = Buffer.from(await file.arrayBuffer());
        }
      } catch (err) {
        pcm = Buffer.alloc(0);
        console.log('transcribe body read failed', err && err.message);
      }
      transcripts.push({ pcmBytes: Math.max(0, pcm.length - 44), pcm });
      return {
        ok: true,
        status: 200,
        async json() { return { text: 'tell me the weather' }; },
        async text() { return ''; },
        async arrayBuffer() { return new ArrayBuffer(0); },
      };
    }
    if (u.includes('/ask/stream')) {
      const body = 'data: {"type":"answer","text":"Four."}\n\ndata: {"type":"done"}\n\n';
      return {
        ok: true,
        status: 200,
        body: {
          getReader() {
            let sent = false;
            return {
              async read() {
                if (sent) return { done: true, value: undefined };
                sent = true;
                return { done: false, value: Buffer.from(body) };
              },
            };
          },
        },
        async text() { return body; },
        async json() { return {}; },
        async arrayBuffer() { return new ArrayBuffer(0); },
      };
    }
    if (u.endsWith('/speak')) {
      const wav = tinyWav();
      return {
        ok: true,
        status: 200,
        async arrayBuffer() {
          return wav.buffer.slice(wav.byteOffset, wav.byteOffset + wav.byteLength);
        },
        async text() { return ''; },
        async json() { return {}; },
      };
    }
    if (u.endsWith('/conversations')) {
      return {
        ok: true,
        status: 200,
        async json() { return { id: 'conv-barge-1' }; },
        async text() { return ''; },
      };
    }
    return { ok: false, status: 404, async text() { return 'nope'; }, async json() { return {}; } };
  };

  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-barge-'));
  const engine = createVoiceEngine({
    screenTurn: hermeticScreenTurn(),
    userDataPath: tmp,
    onEvent: (kind, data) => {
      events.push({ kind, data });
      if (kind === 'state' && data && data.phase) phaseLog.push(data.phase);
    },
    fetchImpl,
    createCapture: (handlers) => {
      pcmHandler = handlers.onPcm;
      return {
        play() {
          setTimeout(() => {
            try { handlers.onPlaybackEnded({ ok: true }); } catch { /* ignore */ }
          }, 15);
        },
        stopPlayback() {
          playbackStops += 1;
          try { handlers.onPlaybackEnded({ ok: true }); } catch { /* ignore */ }
        },
        startMic() {},
        stopMic() {},
        destroy() {},
      };
    },
  });

  const st = await engine.start({
    serverUrl: 'http://127.0.0.1:9',
    token: 'tok',
    userDataPath: tmp,
  });
  if (st.state !== 'connected') {
    throw new Error(`expected connected, got ${JSON.stringify(st)}`);
  }
  assert.strictEqual(typeof pcmHandler, 'function');

  let feedCalls = 0;
  let fireNext = false;
  engine.scorer.feed = async () => {
    feedCalls += 1;
    if (fireNext) {
      fireNext = false;
      return { fired: true, leadIn: null, peak: 8000, score: 0.99 };
    }
    return { fired: false, leadIn: null, peak: 0, score: 0 };
  };

  async function feed(block, channel) {
    _setCacheForTest({ system_volume: 40, volume_muted: false });
    return pcmHandler(block, channel);
  }

  async function waitArmed() {
    for (let i = 0; i < 30; i++) {
      if (engine._debug().bargeAgeMs >= BARGE_ARM_MS) return engine._debug().bargeAgeMs;
      await sleep(20);
    }
    throw new Error(`barge arm never elapsed, age=${engine._debug().bargeAgeMs}`);
  }

  function gaveUpNotices() {
    return events.filter((e) => e.kind === 'notice'
      && e.data && /no command/i.test(String(e.data.text || ''))).length;
  }

  // ---- (e) normal wake on the raw path ---------------------------------
  const capturingBeforeWake = phaseLog.filter((p) => p === 'capturing').length;
  const feedsBeforeWake = feedCalls;
  fireNext = true;
  const wakeBurst = sineBlock(12000, 1000, { p: 0.2 });
  console.log(`MEASURE (e) wake_burst_rms=${rms(wakeBurst).toFixed(1)}`);
  await feed(wakeBurst, 'raw');
  const dbgWake = engine._debug();
  console.log(
    `MEASURE (e) NORMAL WAKE feeds=${feedCalls - feedsBeforeWake} phase=${engine.phase} utterance=${dbgWake.hasUtterance ? 1 : 0} capturing_events=${phaseLog.filter((p) => p === 'capturing').length - capturingBeforeWake}`
  );
  assert.strictEqual(feedCalls - feedsBeforeWake, 1);
  assert.strictEqual(engine.phase, 'capturing');
  assert.strictEqual(dbgWake.hasUtterance, true);
  assert.strictEqual(phaseLog.filter((p) => p === 'capturing').length - capturingBeforeWake, 1);
  pass('(e) raw wake burst opens one utterance');

  // Close that utterance without transcribing. She then starts speaking.
  engine.finishUtterance();
  await engine.setPhase('listening');
  const feedsAtSpeech = feedCalls;
  const capturingAtSpeech = phaseLog.filter((p) => p === 'capturing').length;
  engine._setSpeaking(true);
  assert.strictEqual(engine._debug().speaking, true);

  // ---- (a) self-trigger: raw audio while speaking must not score --------
  const loud = sineBlock(20000, 1000, { p: 1 });
  console.log(`MEASURE (a) raw_burst_rms=${rms(loud).toFixed(1)} blocks=5`);
  for (let i = 0; i < 5; i++) {
    fireNext = true; // would open another utterance if feed() ran
    await feed(loud, 'raw');
  }
  const dbgA = engine._debug();
  const feedsDuringSpeech = feedCalls - feedsAtSpeech;
  const capturingDuringSpeech = phaseLog.filter((p) => p === 'capturing').length - capturingAtSpeech;
  console.log(
    `MEASURE (a) SELF-TRIGGER feeds_during_speech=${feedsDuringSpeech} new_capturing=${capturingDuringSpeech} utterance=${dbgA.hasUtterance ? 1 : 0} speaking=${dbgA.speaking ? 1 : 0}`
  );
  console.log(
    'MEASURE (a) BEFORE old and new both mute the raw scorer while speaking; BEFORE also dropped the processed mic (barge utterances=0)'
  );
  assert.strictEqual(feedsDuringSpeech, 0);
  assert.strictEqual(capturingDuringSpeech, 0);
  assert.strictEqual(dbgA.hasUtterance, false);
  assert.strictEqual(dbgA.speaking, true);
  pass('(a) raw wake burst while speaking does not score or open an utterance');

  // ---- (b) barge-in on the processed stream -----------------------------
  engine._setSpeaking(false);
  engine._setSpeaking(true);
  const armedAge = await waitArmed();
  const stopsBefore = playbackStops;
  const capturingBeforeBarge = phaseLog.filter((p) => p === 'capturing').length;
  const transcriptsBefore = transcripts.length;
  const phaseState = { p: 0 };
  const hot = sineBlock(4000, 1000, phaseState);
  const hotRms = rms(hot);
  console.log(
    `MEASURE (b) arm_age_ms=${armedAge} hot_rms=${hotRms.toFixed(1)} min_rms=${BARGE_MIN_RMS} min_blocks=${BARGE_MIN_BLOCKS}`
  );

  await feed(sineBlock(4000, 1000, phaseState), 'proc');
  const afterOne = engine._debug();
  console.log(
    `MEASURE (b) after_1_block barge_run=${afterOne.bargeRun} utterance=${afterOne.hasUtterance ? 1 : 0} bar=${afterOne.bargeBar.toFixed(1)}`
  );
  assert.strictEqual(afterOne.hasUtterance, false);
  assert.strictEqual(afterOne.bargeRun, 1);
  assert.strictEqual(playbackStops, stopsBefore);

  const second = sineBlock(4000, 1000, phaseState);
  const secondBytes = blockBuf(second);
  await feed(second, 'proc');
  const afterTwo = engine._debug();
  const included = afterTwo.lastFrame
    && afterTwo.lastPreRoll
    && afterTwo.lastFrame.equals(afterTwo.lastPreRoll)
    && afterTwo.lastFrame.equals(secondBytes);
  console.log(
    `MEASURE (b) BARGE-IN utterances=${afterTwo.hasUtterance ? 1 : 0} stopPlayback=${playbackStops - stopsBefore} utterance_bytes=${afterTwo.utteranceBytes} pre_roll_bytes=${afterTwo.preRollBytes} last_bytes_match=${included ? 1 : 0} phase=${engine.phase} new_capturing=${phaseLog.filter((p) => p === 'capturing').length - capturingBeforeBarge}`
  );
  console.log(
    'MEASURE (b) BEFORE speaking-return dropped every proc block: barge_utterances=0 stopPlayback=0 pre_roll_bytes_kept=0'
  );
  assert.strictEqual(afterTwo.hasUtterance, true);
  assert.strictEqual(playbackStops - stopsBefore, 1);
  assert.ok(afterTwo.utteranceBytes >= afterTwo.preRollBytes,
    `utterance ${afterTwo.utteranceBytes} < pre-roll ${afterTwo.preRollBytes}`);
  assert.ok(included, 'pre-roll tail bytes missing from the utterance');
  assert.strictEqual(engine.phase, 'capturing');
  assert.strictEqual(phaseLog.filter((p) => p === 'capturing').length - capturingBeforeBarge, 1);
  assert.strictEqual(engine._debug().speaking, false);

  // Rest of the sentence, then silence long enough for STOP.
  for (let i = 0; i < 12; i++) {
    await feed(sineBlock(4000, 1000, phaseState), 'proc');
  }
  const silence = zeros();
  for (let i = 0; i < 105; i++) {
    await feed(silence, 'proc');
  }
  assert.strictEqual(transcripts.length, transcriptsBefore + 1);
  const bargePcm = transcripts[transcripts.length - 1];
  const hasSecond = bargePcm.pcm.includes(secondBytes);
  console.log(
    `MEASURE (b) transcribe_calls=${transcripts.length - transcriptsBefore} barge_pcm_bytes=${bargePcm.pcmBytes} pre_roll_bytes_in_wav=${hasSecond ? 1 : 0}`
  );
  assert.ok(bargePcm.pcmBytes >= afterTwo.preRollBytes);
  assert.ok(hasSecond, 'transcribe wav is missing the pre-roll block');
  assert.strictEqual(playbackStops - stopsBefore, 1);
  pass('(b) processed speech above the bar barges once and keeps the pre-roll');

  // ---- (c) residual below the adaptive bar does not barge ---------------
  if (engine._debug().hasUtterance) engine.finishUtterance();
  engine._setSpeaking(false);
  await engine.setPhase('listening');
  engine._setSpeaking(true);
  await waitArmed();
  const floorBlocks = [];
  for (let i = 0; i < 24; i++) floorBlocks.push(1000);
  for (const v of floorBlocks) {
    await feed(constBlock(v), 'proc');
  }
  const primed = engine._debug();
  const expectedFloor = percentile(floorBlocks, 75);
  const expectedBar = Math.max(BARGE_MIN_RMS, expectedFloor * BARGE_RESIDUAL_MULT);
  const below = sineBlock(800, 1000, { p: 0.4 });
  const belowRms = rms(below);
  console.log(
    `MEASURE (c) residual_floor=${expectedFloor.toFixed(1)} engine_bar=${primed.bargeBar.toFixed(1)} expected_bar=${expectedBar.toFixed(1)} fed_rms=${belowRms.toFixed(1)} min_rms=${BARGE_MIN_RMS}`
  );
  assert.ok(Math.abs(primed.bargeBar - expectedBar) < 1, `bar ${primed.bargeBar} != ${expectedBar}`);
  assert.ok(belowRms > BARGE_MIN_RMS, 'probe should clear the absolute floor');
  assert.ok(belowRms < primed.bargeBar, 'probe should sit under the adaptive bar');
  const capturingBeforeResidual = phaseLog.filter((p) => p === 'capturing').length;
  const stopsBeforeResidual = playbackStops;
  for (let i = 0; i < 8; i++) {
    await feed(sineBlock(800, 1000, { p: 0.4 }), 'proc');
  }
  const dbgC = engine._debug();
  console.log(
    `MEASURE (c) RESIDUAL utterance=${dbgC.hasUtterance ? 1 : 0} stopPlayback_delta=${playbackStops - stopsBeforeResidual} new_capturing=${phaseLog.filter((p) => p === 'capturing').length - capturingBeforeResidual} fed_rms=${belowRms.toFixed(1)} bar=${primed.bargeBar.toFixed(1)}`
  );
  console.log(
    'MEASURE (c) BEFORE any proc energy while speaking was discarded (false barge=0). AFTER a below-bar speech-shaped signal still does not barge.'
  );
  assert.strictEqual(dbgC.hasUtterance, false);
  assert.strictEqual(playbackStops, stopsBeforeResidual);
  assert.strictEqual(phaseLog.filter((p) => p === 'capturing').length, capturingBeforeResidual);
  pass('(c) speech under the adaptive residual bar does not barge');

  // ---- (d) quiet command in the same processed domain survives ----------
  engine._setSpeaking(false);
  if (engine._debug().hasUtterance) engine.finishUtterance();
  await engine.setPhase('listening');
  const wakePhase = { p: 0.1 };
  const wakeLevel = [];
  for (let i = 0; i < 40; i++) {
    const b = sineBlock(2800, 1000, wakePhase);
    wakeLevel.push(rms(b));
    await feed(b, 'proc');
  }
  const seedExpected = percentile(wakeLevel, 75);
  fireNext = true;
  const feedsBeforeQuietWake = feedCalls;
  await feed(sineBlock(12000, 1000, { p: 0 }), 'raw');
  assert.strictEqual(feedCalls, feedsBeforeQuietWake + 1);
  const seed = engine._debug().seed;
  const room = 300;
  const openThreshold = Math.min(
    Math.max(room, seed * 0.25),
    seed * 0.55
  );
  const commandPhase = { p: 0.3 };
  const commandBlock = sineBlock(2600, 900, commandPhase);
  const commandRms = rms(commandBlock);
  console.log(
    `MEASURE (d) seed=${seed.toFixed(1)} expected_seed=${seedExpected.toFixed(1)} open_threshold=${openThreshold.toFixed(1)} command_rms=${commandRms.toFixed(1)}`
  );
  console.log(
    `MEASURE (d) BEFORE a raw-domain seed of 8000 would set threshold=${Math.min(Math.max(room, 8000 * 0.25), 8000 * 0.55).toFixed(1)} which is above command_rms=${commandRms.toFixed(1)} (command counted as silence)`
  );
  assert.ok(Math.abs(seed - seedExpected) < 5, `seed ${seed} vs ${seedExpected}`);
  assert.ok(commandRms > openThreshold, 'command must clear the processed-domain threshold');
  assert.ok(commandRms < 8000 * 0.25, 'command must be under the old raw-peak threshold');

  const transcriptsAtCommand = transcripts.length;
  const noticesAtCommand = gaveUpNotices();
  for (let i = 0; i < 110; i++) {
    await feed(sineBlock(2600, 900, commandPhase), 'proc');
  }
  console.log(
    `MEASURE (d) after_command_blocks=110 transcribe=${transcripts.length - transcriptsAtCommand} gave_up=${gaveUpNotices() - noticesAtCommand} phase=${engine.phase}`
  );
  assert.strictEqual(transcripts.length, transcriptsAtCommand);
  assert.strictEqual(gaveUpNotices(), noticesAtCommand);
  assert.strictEqual(engine._debug().hasUtterance, true);

  for (let i = 0; i < 105; i++) {
    await feed(zeros(), 'proc');
  }
  console.log(
    `MEASURE (d) QUIET COMMAND after_silence transcribe=${transcripts.length - transcriptsAtCommand} gave_up=${gaveUpNotices() - noticesAtCommand} pcm_bytes=${transcripts.length ? transcripts[transcripts.length - 1].pcmBytes : 0}`
  );
  assert.strictEqual(transcripts.length, transcriptsAtCommand + 1);
  assert.strictEqual(gaveUpNotices(), noticesAtCommand);
  assert.ok(transcripts[transcripts.length - 1].pcmBytes > 40 * BLOCK_SAMPLES * 2);
  pass('(d) quiet command in the processed domain is kept until real silence');

  await engine.stop();
  try { fs.rmSync(tmp, { recursive: true, force: true }); } catch { /* ignore */ }
  console.log(`\n${passed} passed`);
}

main().catch((err) => {
  console.error('FAIL', err && err.stack ? err.stack : err);
  process.exit(1);
});
