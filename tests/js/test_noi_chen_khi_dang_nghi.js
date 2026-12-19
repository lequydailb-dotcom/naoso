/* Talking over Naota while it is THINKING, and a stalled audio chunk must not mute the reply.

       node tests/js/test_noi_chen_khi_dang_nghi.js

   Two problems were reported:
     1. "khi đang suy nghĩ để phản hồi thì không nói cắt ngang cũng như nói thêm ngữ cảnh được"
     2. "đôi khi trả lời xong hết nhưng mà không phát voice luôn"

   Problem 1: the mic keepalive loop in app.js required `!isProcessing`, so the mic stayed shut
   for the whole processing time, sometimes tens of seconds, and whatever the owner said went
   nowhere. With that guard removed, a message spoken mid-thought goes through sendMessage,
   which stops the old turn and sends again. The resend has to WAIT for `turn_done`, because the
   server refuses a new message while the session still has a job ("Phiên này đang trả lời")
   and Stop only cancels the job, it does not end it on the spot.

   Problem 2: an <audio> element can stall without firing 'error' or 'ended' (an Edge TTS stream
   cut halfway). Reading stops there, `isPlaying` stays true, enqueueSpeak only queues and never
   restarts, so the rest of the reply goes silent with no error shown. */
const fs = require('fs');
const path = require('path');

const REPO = path.join(__dirname, '..', '..');
const readSource = (rel) => fs.readFileSync(path.join(REPO, rel), 'utf8');
const appSource = readSource('dashboard/app.js');
const voiceSource = readSource('dashboard/voice.js');

const failed = [];
function check(label, passed, detail) {
  let line = (passed ? 'ok   ' : 'FAIL ') + label;
  if (!passed && detail !== undefined) line += '  [' + detail + ']';
  console.log(line);
  if (!passed) failed.push(label);
}
const firstMatch = (source, pattern) => (source.match(pattern) || [''])[0];

/* ---- 1. The mic stays open during processing ---- */
const keepaliveLoop = firstMatch(
  appSource,
  /if \(\s*talkMode &&\s*callMode !== 'live'[\s\S]*?\}, 500\);/,
);
check('the mic keepalive loop can be found', !!keepaliveLoop);
check(
  'CANARY: the keepalive loop no longer requires !isProcessing',
  !/!isBusyTurn/.test(keepaliveLoop),
);
check(
  'the mic still stays shut while Naota is READING (barge-in handles that)',
  /!voice\.isSpeaking\(\)/.test(keepaliveLoop),
);
check(
  'it still only opens hands-free and outside the Live tier',
  /talkMode &&\s*callMode !== 'live'/.test(keepaliveLoop),
);
check(
  'the broken-mic latch is kept (no endless reopen on a dead mic)',
  /micHong/.test(keepaliveLoop),
);

// Run the real keepalive body, with capture closed before the first audio arrives.
const runKeepalive = new Function(
  'talkMode',
  'callMode',
  'voice',
  'adaptUi',
  keepaliveLoop.slice(0, keepaliveLoop.lastIndexOf('}, 500);')),
);
const listenCalls = [];
const voiceStub = {
  isListening: false,
  isTranscribing: false,
  _awaitingFirstAudio: true,
  isSpeaking: () => true,
  micHong: () => false,
  startListening: (...args) => listenCalls.push(args),
};
const adaptiveAllowing = (allowed) => ({ canListen: () => allowed });
runKeepalive(true, 'standard', voiceStub, adaptiveAllowing(true));
check(
  'a closed mic reopens while audio loads, without cancelling the queue',
  listenCalls.length === 1 && listenCalls[0][0] === true && listenCalls[0][1] === true,
);
voiceStub._awaitingFirstAudio = false;
runKeepalive(true, 'standard', voiceStub, adaptiveAllowing(true));
check('once audio really plays, capture is left to barge-in', listenCalls.length === 1);
voiceStub._awaitingFirstAudio = true;
runKeepalive(true, 'standard', voiceStub, adaptiveAllowing(false));
check('a hidden or suspended adaptive session cannot reopen capture', listenCalls.length === 1);

/* ---- 2. A barge-in message WAITS until the old turn has really stopped ---- */
check(
  'sendMessage: busy plus mic message -> stopCurrent, then QUEUE it, no immediate send',
  /stopTurn\(\);\s*\n\s*queueFiller\(note, options\);[\s\S]{0,80}return;/.test(appSource),
);
check(
  'the queued message is sent only when turn_done arrives',
  /if \(isViewed && queuedFiller\) flushFiller\(\);/.test(appSource),
);
check(
  'a timer backs it up in case the old turn dies without turn_done',
  /fillerTimer = setTimeout\(flushFiller, 5000\);/.test(appSource),
);
// A 1.5 second net fired BEFORE turn_done, so the message hit a session that still had a job
// and was refused, or a late turn_done arrived and wiped the new turn. The net has to be wider
// than the time it takes to kill the engine.
check('the net is no longer 1.5 seconds', !/setTimeout\(flushFiller, 1500\)/.test(appSource));
check(
  'while waiting, the spoken sentence stays on screen as a draft bubble',
  /function queueFiller\(txt, options\) \{[\s\S]{0,550}nhapGiong\(queuedFiller\)/.test(appSource),
);
check(
  'the stopped turn is remembered by id, and its late turn_done leaves the new turn alone',
  /stoppedTurns\[chatId\] = turns\[chatId\]\.id/.test(appSource) &&
    /if \(run && run\.id && run\.id !== stoppedTurnId\) return;/.test(appSource),
);
check(
  'a frame from the new turn ends the wait for the old turn_done (no stuck running flag)',
  /run\.id !== stoppedTurns\[chatId\]\s*\)\s*delete stoppedTurns\[chatId\];/.test(appSource),
);
check(
  'a reconnected socket clears the waiting list',
  /stoppedTurns = \{\};\s*\/\/ new socket/.test(appSource),
);

// Run the real datTinCho/guiTinCho pair taken from the source, to be sure it never sends twice.
const queueSource =
  firstMatch(appSource, /let queuedFiller = null,\s*fillerTimer = null;[\s\S]*?\n\}\n/) +
  firstMatch(appSource, /function flushFiller\(\) \{[\s\S]*?\n\}/);
check('the queued-message pair can be lifted out', queueSource.indexOf('function flushFiller') > 0);
const sentMessages = [];
const buildQueue = new Function(
  'sendMessage',
  'setTimeout',
  'clearTimeout',
  queueSource + '\nreturn { datTinCho: queueFiller, guiTinCho: flushFiller, xem: () => queuedFiller };',
);
const queue = buildQueue(
  (text) => sentMessages.push(text),
  () => 1,
  () => {},
);
const extraWords = 'nói thêm cái này nữa';
queue.datTinCho(extraWords);
check(
  'once queued, the message waits and is not sent',
  queue.xem() === extraWords && sentMessages.length === 0,
);
queue.guiTinCho();
check(
  'turn_done sends it exactly once',
  sentMessages.length === 1 && sentMessages[0] === extraWords,
);
queue.guiTinCho();
check('a second call (late timer) does NOT send it again', sentMessages.length === 1);

/* ---- 3. A stalled audio chunk is skipped instead of muting the reply ---- */
check('a stall watchdog guards each audio chunk', /_canhTreo\(audio, failed\);/.test(voiceSource));
check('the iOS path is guarded too', /this\._canhTreo\(player, failed\);/.test(voiceSource));
check(
  'two limits: patient before playback starts, quick once playing',
  /TREO_CHUA_PHAT = 12/.test(voiceSource) &&
    /TREO_DANG_PHAT = 6/.test(voiceSource) &&
    /position > 0 \? NaotaVoice\.TREO_DANG_PHAT : NaotaVoice\.TREO_CHUA_PHAT/.test(voiceSource),
);
check(
  'a deliberate pause does NOT count as a stall',
  /if \(this\._paused\) \{\s*stillTicks = 0;[^\n]*\n\s*return;\s*\}/.test(voiceSource),
);
check(
  'the watchdog stops once the audio changed or ended',
  /if \(this\.currentAudio !== audio \|\| audio\.ended\) \{\s*this\._huyCanhTreo\(\);\s*return;\s*\}/.test(
    voiceSource,
  ),
);
check(
  'the watchdog is cancelled in onended and in stopSpeaking',
  (voiceSource.match(/this\._huyCanhTreo\(\);/g) || []).length >= 4,
);
check(
  'a broken voice is reported to the UI',
  /this\.onPlaybackError\('tts-unavailable'\)/.test(voiceSource),
);

// Drive the real watchdog with a fake clock: audio that never moves must trigger onFail.
function createFakeClock() {
  let now = 0;
  let lastId = 0;
  const pending = new Map();
  const schedule = (repeat) => (fn, ms) => {
    lastId++;
    pending.set(lastId, { fn, ms, due: now + ms, repeat });
    return lastId;
  };
  const cancel = (id) => pending.delete(id);
  // Fire every timer due within the next `ms`, earliest first, then land on the end time.
  function advance(ms) {
    const until = now + ms;
    for (;;) {
      let nextId = null;
      for (const [id, timer] of pending) {
        if (timer.due > until) continue;
        if (nextId === null || timer.due < pending.get(nextId).due) nextId = id;
      }
      if (nextId === null) break;
      const timer = pending.get(nextId);
      now = timer.due;
      if (timer.repeat) timer.due = now + timer.ms;
      else pending.delete(nextId);
      timer.fn();
    }
    now = until;
  }
  return {
    setInterval: schedule(true),
    setTimeout: schedule(false),
    clearInterval: cancel,
    clearTimeout: cancel,
    advance,
  };
}
const clock = createFakeClock();
const voiceClassSource = voiceSource.slice(
  voiceSource.indexOf('class NaotaVoice'),
  voiceSource.lastIndexOf('window.NaotaVoice'),
);
const windowStub = {
  speechSynthesis: { getVoices: () => [], speak() {}, cancel() {} },
  SpeechRecognition: function () {
    this.start = function () {};
    this.stop = function () {};
    this.abort = function () {};
  },
};
const NaotaVoice = new Function(
  'window',
  'localStorage',
  'setInterval',
  'clearInterval',
  'setTimeout',
  'clearTimeout',
  voiceClassSource + '\nreturn NaotaVoice;',
)(
  windowStub,
  { getItem: () => null, setItem: () => {} },
  clock.setInterval,
  clock.clearInterval,
  clock.setTimeout,
  clock.clearTimeout,
);

// A new voice with a watched audio chunk; returns the chunk and a counter of onFail calls.
function watchChunk(startTime, paused) {
  const voice = new NaotaVoice({ lang: 'vi-VN' });
  const chunk = { currentTime: startTime, ended: false };
  const failures = { count: 0 };
  voice.currentAudio = chunk;
  if (paused) voice._paused = true;
  voice._canhTreo(chunk, () => failures.count++);
  return { chunk, failures };
}

// A chunk that never makes a sound (Edge never finishes synthesising).
const silent = watchChunk(0, false);
clock.advance(11000);
check('no sound yet: still patient at 11 seconds', silent.failures.count === 0);
clock.advance(2000);
check(
  'no sound yet: past 12 seconds it is treated as broken and skipped',
  silent.failures.count === 1,
);

// A chunk that plays normally must be left alone.
const playing = watchChunk(0, false);
for (let second = 0; second < 20; second++) {
  playing.chunk.currentTime += 1;
  clock.advance(1000);
}
check('steady playback is never cut by mistake', playing.failures.count === 0);

// Playing, then frozen midway (the stream broke).
playing.chunk.currentTime = 20;
clock.advance(5000);
check('frozen for 5 seconds while playing: not cut yet', playing.failures.count === 0);
clock.advance(2000);
check('frozen past 6 seconds: cut, so the reply moves on', playing.failures.count === 1);

// A deliberate pause (suspected barge-in) is not a stall.
const paused = watchChunk(3, true);
clock.advance(30000);
check('a PAUSED chunk is not treated as stalled', paused.failures.count === 0);

console.log(failed.length ? '\n' + failed.length + ' FAIL' : '\nTat ca OK');
process.exit(failed.length ? 1 : 0);
