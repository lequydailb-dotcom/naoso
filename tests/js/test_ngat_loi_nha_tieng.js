/* Voice barge-in through a volume "probe" (nhá tiếng).

       node tests/js/test_ngat_loi_nha_tieng.js

   The bug: talking over Naota during a long read-out did not stop it, and making it more
   sensitive meant it heard its own speaker and went quiet mid-sentence.

   Both come from one cause. While speaking, speech recognition is switched off (otherwise Web
   Speech transcribes the TTS voice as the user's message), so the only evidence left is how
   loud the mic is, and a human voice and the speaker's echo are equally loud. A low threshold
   gives false alarms, a high one makes Naota deaf. The old fix paused playback and waited up
   to 2 seconds for recognised words, but recognition only started after the pause and Chrome
   needs 0.5 to 1.5 s for the first word, so a short "thôi" was over before anyone listened.

   The new approach tests instead of guessing: on suspicion, drop the speaker volume for a
   moment and measure again. Echo follows the volume and falls roughly tenfold; a person's
   voice does not. Comparing the level after the dip with the level before answers the
   question in about 400 ms, with no words needed.

   What this file pins down:
     1. The decision itself (NaotaVoice.laNguoiThat) on realistic samples.
     2. The suspicion threshold learns from the echo floor instead of a one-off 600 ms reading.
     3. A probe that finds echo RAISES the floor and keeps reading.
     4. The volume is applied to EVERY new audio chunk, and every stop path restores it.
     5. The turn director has bargeConfirmed: stop outright and listen, no waiting for words. */
const fs = require('fs');
const path = require('path');
const VoiceTurnModule = require('../../dashboard/voice-turn.js');

const repoRoot = path.join(__dirname, '..', '..');
const readRepoFile = (relPath) => fs.readFileSync(path.join(repoRoot, relPath), 'utf8');
const voiceSrc = readRepoFile('dashboard/voice.js');
const appSrc = readRepoFile('dashboard/app.js');

const failedLabels = [];
function check(label, passed, detail) {
  const suffix = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failedLabels.push(label);
}
const hasAction = (actions, type) => actions.some((action) => action.type === type);
const sourceHas = (pattern) => pattern.test(voiceSrc);

// voice.js touches window on its last line, so only the class body is lifted out and run in
// node, with the browser globals it needs passed in as parameters.
const classBody = voiceSrc.slice(
  voiceSrc.indexOf('class NaotaVoice'),
  voiceSrc.lastIndexOf('window.NaotaVoice'),
);
const silentStorage = () => ({ getItem: () => null, setItem: () => {} });

// ---- 1. Echo or person: run the real decision ----
const NaotaVoice = new Function('window', 'localStorage', classBody + '\nreturn NaotaVoice;')(
  { speechSynthesis: {}, AudioContext: function () {} },
  silentStorage(),
);

check(
  'probe constants are present',
  NaotaVoice.NHA_GAIN === 0.12 && NaotaVoice.NHA_TICKS === 4 && NaotaVoice.NHA_MIN_HIT === 2,
);

// [label, level before the dip, levels during the dip, expected verdict]
const verdictSamples = [
  // Speaker echo: at 12% volume the mic level collapses with it (0.09 -> ~0.011).
  [
    'speaker echo: level collapses after the dip -> NOT a person',
    0.09,
    [0.012, 0.01, 0.011, 0.009],
    false,
  ],
  // A real voice is unaffected by the speaker volume.
  ['human voice: level holds after the dip -> a person', 0.09, [0.085, 0.09, 0.08, 0.075], true],
  // A short "thôi": sound for two ticks, then silence. Exactly what the old path missed.
  [
    "short 'thôi' (2 ticks then silence) still counts as a person",
    0.09,
    [0.08, 0.07, 0.008, 0.006],
    true,
  ],
  // A cough that stops as the dip starts: one tick is not enough.
  ['cough that stops at once -> not a person', 0.09, [0.07, 0.008, 0.006, 0.005], false],
  ['silent room -> not a person', 0.05, [0.004, 0.003, 0.004, 0.003], false],
  // With a very quiet speaker the absolute floor keeps faint noise from passing as a voice.
  ['faint background stays under the NHA_SAN floor', 0.01, [0.015, 0.016, 0.014, 0.015], false],
];
for (const [label, levelBefore, levelsDuring, expected] of verdictSamples) {
  check(label, NaotaVoice.laNguoiThat(levelBefore, levelsDuring) === expected);
}

// ---- 2. The threshold keeps learning instead of calibrating once ----
check('CANARY: the one-off 600 ms baseline is gone', !/ticks <= 6/.test(voiceSrc));
check(
  'CANARY: the hard-coded 0.045 threshold in the meter loop is gone',
  !/Math\.max\(0\.045, baseline/.test(voiceSrc),
);
check(
  'threshold derives from the learned _echoFloor',
  sourceHas(
    /const threshold = Math\.max\(NaotaVoice\.BARGE_SAN, this\._echoFloor \* 1\.8 \+ 0\.01\);/,
  ),
);
check(
  'floor only learns on calm ticks (a voice cannot drag it up)',
  sourceHas(
    /streak = 0;\s*\n\s*recent = \[\];\s*\n\s*this\._echoFloor = this\._echoFloor \* 0\.9 \+ level \* 0\.1;/,
  ),
);
check(
  'enough suspicious ticks start a probe instead of calling _bargeIn',
  sourceHas(/this\._nhaTiengThuXem\(before\);/),
);
check(
  'floor decays at every new read-out (plugging in headphones does not leave it deaf)',
  sourceHas(/this\._echoFloor \*= 0\.7;/),
);
check(
  'two ticks are enough to SUSPECT (the probe filters the rest)',
  sourceHas(/this\.bargeMinTicks = 2;/),
);

// ---- 3. Echo verdict: raise the floor and carry on reading ----
check(
  'echo -> floor rises STEP BY STEP, not straight to the measured level',
  sourceHas(
    /const step = this\._echoFloor \* 1\.6 \+ 0\.02;\s*\n\s*this\._echoFloor = Math\.max\(this\._echoFloor, Math\.min\(ceiling, step\)\);/,
  ),
);
check(
  'echo -> monitor restarts, reading does NOT stop',
  sourceHas(/this\._nhoNenVong\(\);\s*\n\s*this\._startBargeMonitor\(\);/),
);
check(
  'echo floor survives page reloads, capped against junk values',
  sourceHas(/localStorage\.setItem\('naota\.nenVong'/) &&
    sourceHas(/Math\.min\(0\.3, parseFloat\(localStorage\.getItem\('naota\.nenVong'\)\) \|\| 0\)/),
);

// Same climbing rule as voice.js, run on numbers: one loud cough (0.2) only lifts the floor a
// small step instead of parking it at 0.21.
const climbFloor = (floor, measured) =>
  Math.max(floor, Math.min(measured * 1.05, floor * 1.6 + 0.02));
check(
  'one loud cough: floor climbs a single step',
  Math.abs(climbFloor(0.005, 0.2) - 0.028) < 1e-9,
  climbFloor(0.005, 0.2),
);
let repeatedEchoFloor = 0.005;
for (let probe = 0; probe < 3; probe++) repeatedEchoFloor = climbFloor(repeatedEchoFloor, 0.08);
check('real echo repeating: a few probes get the floor there', repeatedEchoFloor >= 0.08 * 0.8);
check('a higher floor is never lowered', climbFloor(0.15, 0.05) === 0.15);
check(
  'person -> _bargeIn, with a safety net that restarts the monitor if nobody stops',
  sourceHas(/if \(isPerson\) \{\s*\n\s*this\._bargeIn\(\);/) &&
    sourceHas(/if \(this\.isPlaying && !this\._paused\) this\._startBargeMonitor\(\);/),
);

// ---- 4. Volume: applied to every chunk, restored on every stop path ----
const volumeCallCount = (voiceSrc.match(/this\._apAmLuong\(/g) || []).length;
check(
  '_apAmLuong called on both play paths and both cleanup paths',
  volumeCallCount >= 5,
  volumeCallCount,
);
check(
  'iOS path (reused Audio) applies the volume',
  sourceHas(/this\.currentAudio = player;\s*\n\s*this\._apAmLuong\(player\);/),
);
check(
  'regular path (new Audio per chunk) applies the volume',
  sourceHas(/this\.currentAudio = audio;\s*\n\s*this\._apAmLuong\(audio\);/),
);
check(
  'stopSpeaking cancels a probe in progress',
  sourceHas(/this\._stopBargeMonitor\(\);\s*\n\s*this\._huyNha\(\);/),
);
check('pauseSpeaking cancels it too', (voiceSrc.match(/this\._huyNha\(\);/g) || []).length >= 2);

// Call the real _apAmLuong to be sure the numbers go the right way.
const bareVoice = Object.create(NaotaVoice.prototype);
const fakeAudio = { volume: 1 };
bareVoice._dangNha = true;
bareVoice._apAmLuong(fakeAudio);
check('during a probe -> volume down to 12%', fakeAudio.volume === 0.12, fakeAudio.volume);
bareVoice._dangNha = false;
bareVoice._apAmLuong(fakeAudio);
check('probe over -> volume back to full', fakeAudio.volume === 1, fakeAudio.volume);

// ---- 5. Turn director: bargeConfirmed stops outright, no waiting for words ----
function speakingTurn() {
  const turn = new VoiceTurnModule.VoiceTurn();
  turn.micOn();
  turn.ttsStart();
  return turn;
}
const confirmedTurn = speakingTurn();
const confirmActions = confirmedTurn.bargeConfirmed('doanh thu tuần này là');
check(
  'bargeConfirmed: stop_tts marked interrupted, plus listen',
  hasAction(confirmActions, 'stop_tts') &&
    confirmActions.find((action) => action.type === 'stop_tts').interrupted === true &&
    hasAction(confirmActions, 'listen'),
);
check(
  'bargeConfirmed: NO pause_tts (the 2 second word window is gone)',
  !hasAction(confirmActions, 'pause_tts'),
);
check(
  'bargeConfirmed: remembers what was read so the next message carries the interruption',
  confirmedTurn.interruptedAt === 'doanh thu tuần này là',
);
check(
  'bargeConfirmed: moves to user_speaking, no longer speaking',
  confirmedTurn.state === 'user_speaking' && confirmedTurn.speaking === false,
);
check(
  'bargeConfirmed while NOT speaking: does nothing',
  new VoiceTurnModule.VoiceTurn().bargeConfirmed('x').length === 0,
);
// The old path stays: voice.js falls back to it when the caller has no onBargeConfirm.
check('old bargeStart path still works', hasAction(speakingTurn().bargeStart(), 'pause_tts'));

// ---- 6. The whole loop for real, on a fake clock ----
// Testing on the live page found a bug that the source-pattern checks above could not: seeding
// the floor with the first sample put the threshold at 1.8x the current level, so that level
// could never cross its own threshold and the monitor was dead. Hence a test that RUNS the
// loop. The fake clock lets several seconds pass instantly.
class FakeClock {
  constructor() {
    this.nowMs = 0;
    this.lastId = 0;
    this.pending = new Map();
    // Bound so they can be handed to the class as plain globals.
    this.setInterval = (callback, ms) => this.schedule(callback, ms, true);
    this.setTimeout = (callback, ms) => this.schedule(callback, ms, false);
    this.clearInterval = (id) => this.pending.delete(id);
    this.clearTimeout = (id) => this.pending.delete(id);
  }

  schedule(callback, ms, repeats) {
    this.lastId += 1;
    this.pending.set(this.lastId, { callback, ms, dueAt: this.nowMs + ms, repeats });
    return this.lastId;
  }

  // Fire every timer due in the next `ms`, earliest first, then land exactly at the end.
  advance(ms) {
    const endMs = this.nowMs + ms;
    for (;;) {
      let nextId = 0;
      let next = null;
      for (const [id, timer] of this.pending) {
        if (timer.dueAt > endMs) continue;
        if (next === null || timer.dueAt < next.dueAt) {
          next = timer;
          nextId = id;
        }
      }
      if (!next) break;
      this.nowMs = next.dueAt;
      if (next.repeats) next.dueAt = this.nowMs + next.ms;
      else this.pending.delete(nextId);
      next.callback();
    }
    this.nowMs = endMs;
  }
}

const clock = new FakeClock();
const TimedVoice = new Function(
  'window',
  'localStorage',
  'setInterval',
  'clearInterval',
  'setTimeout',
  'clearTimeout',
  classBody + '\nreturn NaotaVoice;',
)(
  // A stub SpeechRecognition only so _initRecognition does not report an unsupported browser.
  // Barge-in no longer uses recognition at all, which is the whole point of this change.
  {
    speechSynthesis: { getVoices: () => [], speak() {}, cancel() {} },
    SpeechRecognition: function () {
      this.start = function () {};
      this.stop = function () {};
      this.abort = function () {};
    },
  },
  silentStorage(),
  clock.setInterval,
  clock.clearInterval,
  clock.setTimeout,
  clock.clearTimeout,
);

// A room with an external speaker: echo scales with the speaker volume, a voice does not.
// NOTE: this mirrors the REAL hands-free flow, `_resumeAfterTTS = false` and the mic already
// CLOSED (isListening false). Setting that flag to true builds a case that never happens, and
// the test went green while real users could not interrupt at all.
function buildRoom(echoLevel) {
  const voice = new TimedVoice({ lang: 'vi-VN' });
  Object.assign(voice, {
    bargeEnabled: true,
    handsFree: true,
    isPlaying: true,
    micStream: {},
    _resumeAfterTTS: false,
    isListening: false,
    _echoFloor: 0,
  });
  voice.currentAudio = {
    volume: 1,
    pause() {},
    play() {
      return Promise.resolve();
    },
  };
  // Test-only state: how loud the person is right now, probes started, when playback stopped.
  voice.personLevel = 0;
  voice.probeCount = 0;
  voice.stoppedAtMs = 0;

  const realProbe = voice._nhaTiengThuXem.bind(voice);
  voice._nhaTiengThuXem = (levelBefore) => {
    voice.probeCount++;
    realProbe(levelBefore);
  };
  voice.inAnalyser = {
    fftSize: 128,
    getByteTimeDomainData(samples) {
      const echo = echoLevel * voice.currentAudio.volume;
      const rms = Math.sqrt(Math.pow(echo, 2) + Math.pow(voice.personLevel, 2));
      const offset = Math.round(rms * 128);
      for (let i = 0; i < samples.length; i++) samples[i] = 128 + offset;
    },
  };
  voice.onBargeConfirm = () => {
    voice.stoppedAtMs = clock.nowMs;
    voice.isPlaying = false;
  };
  return voice;
}

function tearDown(voice) {
  voice._stopBargeMonitor();
  voice._huyNha();
}

// Make the person speak at `level` for `ms`, then fall silent again.
function speakFor(room, level, ms) {
  room.personLevel = level;
  clock.advance(ms);
  room.personLevel = 0;
}

const SPEAKER_ECHO = 0.078;

// Case 1: constant speaker echo and nobody talking. Naota must read to the end.
const echoOnly = buildRoom(SPEAKER_ECHO);
echoOnly._startBargeMonitor();
clock.advance(3000);
check('3 s of speaker echo: Naota does NOT interrupt itself', echoOnly.stoppedAtMs === 0);
check(
  'speaker echo: the learned floor rises high enough to stop suspecting',
  echoOnly._echoFloor > 0.03,
  echoOnly._echoFloor,
);
check('speaker echo: only a few probes, then quiet', echoOnly.probeCount <= 3, echoOnly.probeCount);
check('speaker echo: volume back to full', echoOnly.currentAudio.volume === 1);
check('speaker echo: still reading', echoOnly.isPlaying === true);
tearDown(echoOnly);

// Case 2: floor already learned, then a SHORT "thôi" (400 ms) and silence. The old path missed
// this because recognition had not opened before the word ended.
const shortStop = buildRoom(SPEAKER_ECHO);
shortStop._startBargeMonitor();
clock.advance(2500);
const speechStartMs = clock.nowMs;
speakFor(shortStop, 0.15, 400);
clock.advance(900);
const reactionMs = shortStop.stoppedAtMs - speechStartMs;
check("saying 'thôi' for 400 ms: Naota STOPS reading", shortStop.stoppedAtMs > 0);
check(
  'stops within 700 ms of the person starting to speak',
  shortStop.stoppedAtMs > 0 && reactionMs <= 700,
  reactionMs,
);
check(
  'after stopping the volume is full again (the next chunk is not muted)',
  shortStop.currentAudio.volume === 1,
);
tearDown(shortStop);

// Case 2b: THE LINK THAT BROKE EVERYTHING. In hands-free mode the silence timer closes the mic
// before the answer starts, so _muteRecognition() returns early and never sets
// _resumeAfterTTS. The old code used that flag to decide whether to listen, so barge-in never
// ran once even though everything below it was right. The correct gate is "talking by voice".
const handsFreeGate = buildRoom(SPEAKER_ECHO);
check(
  'mic closed and _resumeAfterTTS never set (the real flow)',
  handsFreeGate.isListening === false && handsFreeGate._resumeAfterTTS === false,
);
handsFreeGate._startBargeMonitor();
check(
  'still monitors thanks to the hands-free flag',
  handsFreeGate._bargeTimer !== null && handsFreeGate._bargeTimer !== undefined,
);
handsFreeGate._stopBargeMonitor();
handsFreeGate.handsFree = false;
handsFreeGate._startBargeMonitor();
check(
  'hands-free off -> NO monitoring (back to typing, Naota reads in silence)',
  !handsFreeGate._bargeTimer,
);
tearDown(handsFreeGate);
check(
  '_pumpQueue keeps the mic stream alive in hands-free mode',
  sourceHas(/this\._giuTaiKhiDoc\(\);/),
);
check(
  '_giuTaiKhiDoc opens the monitor only after the meter is ready (async)',
  sourceHas(/this\._startMicMeter\(\)\s*\.then\(\(\) => this\._startBargeMonitor\(\)\)/),
);
check(
  'app.js mirrors the hands-free flag into voice.js',
  /voice\.handsFree = talkMode && callMode !== 'live';/.test(appSrc) &&
    /voice\.handsFree = false;/.test(appSrc),
);

// Case 3: a 200 ms cough mid-sentence must not cut the sentence.
const cough = buildRoom(SPEAKER_ECHO);
cough._startBargeMonitor();
clock.advance(2500);
speakFor(cough, 0.3, 200);
clock.advance(1200);
check('200 ms cough: sentence NOT cut', cough.stoppedAtMs === 0 && cough.isPlaying === true);
tearDown(cough);

// ---- 7. app.js wires the new hook ----
check(
  'app.js hands onBargeConfirm to the turn director',
  /onBargeConfirm: \(\) => applyActions\(turnTaker\.bargeConfirmed\(voice\.lastSpokenPrefix\(\)\)\)/.test(
    appSrc,
  ),
);
check(
  'voice.js prefers onBargeConfirm over onBargeStart',
  voiceSrc.indexOf('this.onBargeConfirm) {') <
    voiceSrc.indexOf('if (this.onBargeStart) {'),
);

console.log(failedLabels.length ? '\n' + failedLabels.length + ' FAIL' : '\nTat ca OK');
process.exit(failedLabels.length ? 1 : 0);
