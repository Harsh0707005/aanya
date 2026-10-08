#!/usr/bin/env node
'use strict';

/**
 * Deterministic offline barge-in / quiet-command tests. No microphone.
 * Run: node desktop/scripts/test-voice-bargein.js
 *
 * One PCM stream. While she speaks the wake scorer stays muted and barge-in
 * watches that same stream. A quiet command after a loud wake is endpointed
 * with seed 0, not the wake peak.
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
const { Endpointer, rms, looksLikeSpeech, percentile } = require('../lib/voice-endpointer');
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

function ampForRms(target) {
  return target * Math.SQRT2;
}

function testDecodePayload() {
  const bare = Buffer.from(Int16Array.from([1, -2, 3]).buffer);
  const samples = decodePcmPayload(bare);
  assert.ok(samples instanceof Int16Array);
  assert.strictEqual(samples.length, 3);
  assert.strictEqual(samples[0], 1);
  assert.strictEqual(samples[1], -2);
  assert.strictEqual(samples[2], 3);
  pass('IPC payload: bare buffer decodes to Int16 samples');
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

/**
 * Replay one sequence through the real Endpointer. `parts` is
 * [{tag, n, block}]. Returns where it stopped and how the command was classed.
 */
function replayEndpointer(seed, parts) {
  const ep = new Endpointer(30, seed);
  let cmdTotal = 0;
  let cmdUser = 0;
  let threshAtCmd = null;
  let i = 0;
  for (const part of parts) {
    for (let n = 0; n < part.n; n++) {
      const block = part.block();
      const energy = rms(block);
      const before = ep.threshold();
      const d = ep.feed(block, energy);
      if (part.tag === 'cmd') {
        cmdTotal += 1;
        if (threshAtCmd == null) threshAtCmd = before;
        if (energy >= before && looksLikeSpeech(block)) cmdUser += 1;
      }
      if (d === 'stop' || d === 'gave_up') {
        return {
          seed,
          stop: { i, tag: part.tag, d, cmdIndex: part.tag === 'cmd' ? cmdTotal : null },
          cmdTotal,
          cmdUser,
          threshAtCmd,
          threshold: ep.threshold(),
        };
      }
      i += 1;
    }
  }
  return {
    seed,
    stop: null,
    cmdTotal,
    cmdUser,
    threshAtCmd,
    threshold: ep.threshold(),
  };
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
    bargeMode: 'energy', // these tests cover the legacy loud-speech barge-in (AANYA_VOICE_BARGE=energy)
    screenTurn: hermeticScreenTurn(),
    userDataPath: tmp,
    onEvent: (kind, data) => {
      events.push({ kind, data });
      if (kind === 'state' && data && data.phase) phaseLog.push(data.phase);
    },
    fetchImpl,
    createCapture: (handlers) => ({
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
    }),
  });

  const st = await engine.start({
    serverUrl: 'http://127.0.0.1:9',
    token: 'tok',
    userDataPath: tmp,
  });
  if (st.state !== 'connected') {
    throw new Error(`expected connected, got ${JSON.stringify(st)}`);
  }

  const OLD_WAKE_PEAK = 8000;
  let feedCalls = 0;
  let fireNext = false;
  engine.scorer.feed = async () => {
    feedCalls += 1;
    if (fireNext) {
      fireNext = false;
      return { fired: true, leadIn: null, peak: OLD_WAKE_PEAK, score: 0.99 };
    }
    return { fired: false, leadIn: null, peak: 0, score: 0 };
  };

  async function feed(block) {
    _setCacheForTest({ system_volume: 40, volume_muted: false });
    return engine.handlePcm(block);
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

  // ---- (e) normal wake on the single stream ----------------------------
  const capturingBeforeWake = phaseLog.filter((p) => p === 'capturing').length;
  const feedsBeforeWake = feedCalls;
  fireNext = true;
  const wakeBurst = sineBlock(Math.round(ampForRms(6000)), 1000, { p: 0.2 });
  console.log(`MEASURE (e) wake_burst_rms=${rms(wakeBurst).toFixed(1)}`);
  await feed(wakeBurst);
  const dbgWake = engine._debug();
  console.log(
    `MEASURE (e) NORMAL WAKE feeds=${feedCalls - feedsBeforeWake} phase=${engine.phase} utterance=${dbgWake.hasUtterance ? 1 : 0} seed=${dbgWake.seed} capturing_events=${phaseLog.filter((p) => p === 'capturing').length - capturingBeforeWake}`
  );
  assert.strictEqual(feedCalls - feedsBeforeWake, 1);
  assert.strictEqual(engine.phase, 'capturing');
  assert.strictEqual(dbgWake.hasUtterance, true);
  assert.strictEqual(dbgWake.seed, 0);
  assert.strictEqual(phaseLog.filter((p) => p === 'capturing').length - capturingBeforeWake, 1);
  pass('(e) wake burst opens one utterance, seeded at 0 not the wake peak');

  engine.finishUtterance();
  await engine.setPhase('listening');
  const feedsAtSpeech = feedCalls;
  const capturingAtSpeech = phaseLog.filter((p) => p === 'capturing').length;
  engine._setSpeaking(true);
  assert.strictEqual(engine._debug().speaking, true);

  // ---- (a) scorer stays muted while speaking ---------------------------
  // Isolated speech blocks (never two in a row) would barge if the detector
  // required only one, and would re-fire the scorer if it were not muted.
  const loud = sineBlock(20000, 1000, { p: 1 });
  console.log(`MEASURE (a) wake_burst_rms=${rms(loud).toFixed(1)} speech_blocks=3 isolated`);
  for (let i = 0; i < 3; i++) {
    fireNext = true;
    await feed(loud);
    fireNext = true;
    await feed(constBlock(4000));
  }
  const dbgA = engine._debug();
  const feedsDuringSpeech = feedCalls - feedsAtSpeech;
  const capturingDuringSpeech = phaseLog.filter((p) => p === 'capturing').length - capturingAtSpeech;
  console.log(
    `MEASURE (a) SELF-TRIGGER feeds_during_speech=${feedsDuringSpeech} new_capturing=${capturingDuringSpeech} utterance=${dbgA.hasUtterance ? 1 : 0} speaking=${dbgA.speaking ? 1 : 0}`
  );
  assert.strictEqual(feedsDuringSpeech, 0);
  assert.strictEqual(capturingDuringSpeech, 0);
  assert.strictEqual(dbgA.hasUtterance, false);
  assert.strictEqual(dbgA.speaking, true);
  pass('(a) wake burst while speaking does not reach the scorer');

  // ---- (b) barge-in on the same stream ---------------------------------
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

  await feed(sineBlock(4000, 1000, phaseState));
  const afterOne = engine._debug();
  console.log(
    `MEASURE (b) after_1_block barge_run=${afterOne.bargeRun} utterance=${afterOne.hasUtterance ? 1 : 0} bar=${afterOne.bargeBar.toFixed(1)}`
  );
  assert.strictEqual(afterOne.hasUtterance, false);
  assert.strictEqual(afterOne.bargeRun, 1);
  assert.strictEqual(playbackStops, stopsBefore);

  const second = sineBlock(4000, 1000, phaseState);
  const secondBytes = blockBuf(second);
  await feed(second);
  const afterTwo = engine._debug();
  const included = afterTwo.lastFrame
    && afterTwo.lastPreRoll
    && afterTwo.lastFrame.equals(afterTwo.lastPreRoll)
    && afterTwo.lastFrame.equals(secondBytes);
  console.log(
    `MEASURE (b) BARGE-IN utterances=${afterTwo.hasUtterance ? 1 : 0} stopPlayback=${playbackStops - stopsBefore} utterance_bytes=${afterTwo.utteranceBytes} pre_roll_bytes=${afterTwo.preRollBytes} last_bytes_match=${included ? 1 : 0} phase=${engine.phase} seed=${afterTwo.seed} new_capturing=${phaseLog.filter((p) => p === 'capturing').length - capturingBeforeBarge}`
  );
  assert.strictEqual(afterTwo.hasUtterance, true);
  assert.strictEqual(playbackStops - stopsBefore, 1);
  assert.ok(included, 'pre-roll tail bytes missing from the utterance');
  assert.strictEqual(engine.phase, 'capturing');
  assert.strictEqual(afterTwo.seed, 0);
  assert.strictEqual(phaseLog.filter((p) => p === 'capturing').length - capturingBeforeBarge, 1);
  assert.strictEqual(engine._debug().speaking, false);

  for (let i = 0; i < 12; i++) {
    await feed(sineBlock(4000, 1000, phaseState));
  }
  const silence = zeros();
  for (let i = 0; i < 105; i++) {
    await feed(silence);
  }
  assert.strictEqual(transcripts.length, transcriptsBefore + 1);
  const bargePcm = transcripts[transcripts.length - 1];
  const hasSecond = bargePcm.pcm.includes(secondBytes);
  console.log(
    `MEASURE (b) transcribe_calls=${transcripts.length - transcriptsBefore} barge_pcm_bytes=${bargePcm.pcmBytes} pre_roll_bytes_in_wav=${hasSecond ? 1 : 0}`
  );
  assert.ok(hasSecond, 'transcribe wav is missing the pre-roll block');
  assert.strictEqual(playbackStops - stopsBefore, 1);
  pass('(b) speech above the bar barges once and keeps the pre-roll');

  // ---- (c) residual below the adaptive bar does not barge ---------------
  if (engine._debug().hasUtterance) engine.finishUtterance();
  engine._setSpeaking(false);
  await engine.setPhase('listening');
  engine._setSpeaking(true);
  await waitArmed();
  const floorBlocks = [];
  for (let i = 0; i < 24; i++) floorBlocks.push(1000);
  for (const v of floorBlocks) {
    await feed(constBlock(v));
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
    await feed(sineBlock(800, 1000, { p: 0.4 }));
  }
  const dbgC = engine._debug();
  console.log(
    `MEASURE (c) RESIDUAL utterance=${dbgC.hasUtterance ? 1 : 0} stopPlayback_delta=${playbackStops - stopsBeforeResidual} new_capturing=${phaseLog.filter((p) => p === 'capturing').length - capturingBeforeResidual} fed_rms=${belowRms.toFixed(1)} bar=${primed.bargeBar.toFixed(1)}`
  );
  assert.strictEqual(dbgC.hasUtterance, false);
  assert.strictEqual(playbackStops, stopsBeforeResidual);
  assert.strictEqual(phaseLog.filter((p) => p === 'capturing').length, capturingBeforeResidual);
  pass('(c) speech under the adaptive residual bar does not barge');

  // ---- (d) loud wake then quiet command, seed 0 ------------------------
  engine._setSpeaking(false);
  if (engine._debug().hasUtterance) engine.finishUtterance();
  await engine.setPhase('listening');

  // Flush the ring so earlier barge audio cannot set the speaker level.
  for (let i = 0; i < 70; i++) await feed(constBlock(60));

  const wakePhase = { p: 0.1 };
  const wakeBlock = () => sineBlock(Math.round(ampForRms(6000)), 1000, wakePhase);
  for (let i = 0; i < 4; i++) await feed(wakeBlock());

  const feedsBeforeQuietWake = feedCalls;
  fireNext = true;
  await feed(wakeBlock());
  assert.strictEqual(feedCalls, feedsBeforeQuietWake + 1);
  const opened = engine._debug();
  assert.strictEqual(opened.hasUtterance, true);
  assert.strictEqual(opened.seed, 0);

  const commandPhase = { p: 0.3 };
  const commandBlock = sineBlock(Math.round(ampForRms(1800)), 900, commandPhase);
  const commandRms = rms(commandBlock);
  const commandBytes = blockBuf(commandBlock);
  console.log(
    `MEASURE (d) seed=${opened.seed} threshold=${opened.threshold.toFixed(1)} command_rms=${commandRms.toFixed(1)} wake_peak_ignored=${OLD_WAKE_PEAK}`
  );
  assert.ok(commandRms > opened.threshold, 'command must clear the room-seeded threshold');
  assert.ok(commandRms < OLD_WAKE_PEAK * 0.25, 'command must sit under the old wake-peak floor');

  const room = constBlock(60);
  const wakeAmp = Math.round(ampForRms(6000));
  const cmdAmp = Math.round(ampForRms(1800));
  let seqPhase = { p: 0.15 };
  const sequence = [
    { tag: 'room', n: 40, block: () => constBlock(60) },
    { tag: 'wake', n: 6, block: () => sineBlock(wakeAmp, 1000, seqPhase) },
    { tag: 'gap', n: 8, block: () => zeros() },
    { tag: 'cmd', n: 130, block: () => sineBlock(cmdAmp, 900, seqPhase) },
    { tag: 'silence', n: 40, block: () => zeros() },
  ];
  // Room energy of the constant block, for the log.
  console.log(`MEASURE (d) sequence room_rms=${rms(room).toFixed(1)} wake_rms=${rms(sineBlock(wakeAmp, 1000, { p: 0 })).toFixed(1)}`);
  const oldPeak = replayEndpointer(OLD_WAKE_PEAK, sequence);
  const oldSix = replayEndpointer(6000, sequence);
  const neu = replayEndpointer(0, sequence);
  const roomSeed = replayEndpointer(60, sequence);
  console.log(
    `MEASURE (d) OLD wake-peak seed=${OLD_WAKE_PEAK} threshold_at_cmd=${oldPeak.threshAtCmd.toFixed(1)} stop=${oldPeak.stop ? oldPeak.stop.tag + '@' + oldPeak.stop.cmdIndex : 'none'} cmd_user=${oldPeak.cmdUser}/${oldPeak.cmdTotal}`
  );
  console.log(
    `MEASURE (d) peak_6000 threshold_at_cmd=${oldSix.threshAtCmd.toFixed(1)} stop=${oldSix.stop ? oldSix.stop.tag + '@' + oldSix.stop.cmdIndex : 'none'} cmd_user=${oldSix.cmdUser}/${oldSix.cmdTotal}`
  );
  console.log(
    `MEASURE (d) seed_0 threshold_at_cmd=${neu.threshAtCmd.toFixed(1)} stop=${neu.stop ? neu.stop.tag + '@' + neu.stop.cmdIndex : 'none'} cmd_user=${neu.cmdUser}/${neu.cmdTotal}`
  );
  console.log(
    `MEASURE (d) room_seed_60 threshold_at_cmd=${roomSeed.threshAtCmd.toFixed(1)} stop=${roomSeed.stop ? roomSeed.stop.tag + '@' + roomSeed.stop.cmdIndex : 'none'} cmd_user=${roomSeed.cmdUser}/${roomSeed.cmdTotal}`
  );
  assert.strictEqual(oldPeak.stop && oldPeak.stop.tag, 'cmd', 'old wake-peak seed should STOP during the quiet command');
  assert.ok(oldPeak.cmdTotal < 130, 'old wake-peak seed should cut the command short');
  assert.strictEqual(oldPeak.cmdUser, 0);
  assert.strictEqual(neu.cmdTotal, 130, 'seed 0 should feed every command frame');
  assert.ok(!neu.stop || neu.stop.tag !== 'cmd', 'seed 0 should not STOP during the command');
  assert.strictEqual(roomSeed.cmdTotal, 130, 'room seed should feed every command frame');
  assert.ok(!roomSeed.stop || roomSeed.stop.tag !== 'cmd');

  const transcriptsAtCommand = transcripts.length;
  const noticesAtCommand = gaveUpNotices();
  for (let i = 0; i < 8; i++) await feed(zeros());
  for (let i = 0; i < 40; i++) await feed(sineBlock(cmdAmp, 900, commandPhase));
  console.log(
    `MEASURE (d) after_command_blocks=40 transcribe=${transcripts.length - transcriptsAtCommand} gave_up=${gaveUpNotices() - noticesAtCommand} phase=${engine.phase} threshold=${engine._debug().threshold.toFixed(1)}`
  );
  assert.strictEqual(transcripts.length, transcriptsAtCommand);
  assert.strictEqual(gaveUpNotices(), noticesAtCommand);
  assert.strictEqual(engine._debug().hasUtterance, true);

  for (let i = 0; i < 110; i++) await feed(zeros());
  const quietPcm = transcripts[transcripts.length - 1];
  const keptCommand = quietPcm && quietPcm.pcm.includes(commandBytes);
  console.log(
    `MEASURE (d) QUIET COMMAND after_silence transcribe=${transcripts.length - transcriptsAtCommand} gave_up=${gaveUpNotices() - noticesAtCommand} pcm_bytes=${quietPcm ? quietPcm.pcmBytes : 0} command_bytes_kept=${keptCommand ? 1 : 0}`
  );
  assert.strictEqual(transcripts.length, transcriptsAtCommand + 1);
  assert.strictEqual(gaveUpNotices(), noticesAtCommand);
  assert.ok(keptCommand, 'transcribed wav is missing the quiet command');
  assert.ok(quietPcm.pcmBytes > 40 * BLOCK_SAMPLES * 2);
  pass('(d) quiet command after a loud wake is kept; the old wake-peak seed would have cut it');

  await engine.stop();
  try { fs.rmSync(tmp, { recursive: true, force: true }); } catch { /* ignore */ }
  console.log(`\n${passed} passed`);
}

main().catch((err) => {
  console.error('FAIL', err && err.stack ? err.stack : err);
  process.exit(1);
});
