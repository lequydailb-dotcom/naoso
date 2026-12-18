/* Execute production app callbacks. Browser boundaries are simulated; no microphone/network. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { Attention } = require('../../dashboard/voice-attention.js');
const source = fs.readFileSync('dashboard/app.js', 'utf8');
let now = 0,
  liveOptions,
  wakeOptions,
  voiceOptions,
  stopCount = 0;
let captureEnd = Promise.resolve(true);
let startResult = true,
  basicCalls = 0;
const timers = [],
  notes = [];
const sent = [],
  stored = [],
  drafts = [],
  events = [];
const button = {};
const noop = () => {};
const box = {
  adaptUi: {
    cancel() {},
    running: () => false,
    input: () => false,
    manual: () => false,
    holding: () => false,
    blocked: () => false,
    start() {},
    save() {},
  },
  adaptivePending: new Map(),
  adaptiveCarry: '',

  window: {
    NaotaVoiceAttention: {
      Attention: class extends Attention {
        constructor() {
          super({ now: () => now });
        }
      },
    },
    t: (x) => x,
    NaotaVoiceLive: {
      start: async (o) => {
        liveOptions = o;
        events.push('live-start');
        return startResult;
      },
      attachMic: async () => {
        events.push('attach-mic');
        return true;
      },
      stop: () => {
        stopCount++;
      },
      isSpeaking: () => false,
      sendText: (t) => sent.push(t),
    },
  },
  NaotaVoice: class {
    constructor(o) {
      if (!voiceOptions) voiceOptions = o;
      else wakeOptions = o;
      this.lang = 'vi-VN';
    }
    isSupported() {
      return true;
    }
    micHong() {
      return false;
    }
    isSpeaking() {
      return false;
    }
    waitForCaptureEnd() {
      return captureEnd;
    }
    setRecognitionLang(lang) {
      this.lang = lang;
    }
    cancelListening() {
      events.push('cancel-capture');
    }
    startListening() {
      events.push('wake-listen');
    }
    stopSpeaking() {}
  },
  Date: { now: () => now },
  document: { getElementById: () => button },
  voiceBtn: { classList: { add: noop, remove: noop, toggle: noop } },
  talkMode: true,
  callMode: 'standard',
  isBusyTurn: false,
  activeSid: 'session-A',
  turnTaker: {
    micOn: () => [],
    micOff: () => [],
    endpoint: () => [],
    delayFor: () => 1200,
    toolCall: () => [],
    turnDone: () => [],
    ttsEnd: () => [],
    interim: () => [],
  },
  fillerTimer: null,
  queuedFiller: null,
  offlineQueueTimer: null,
  offlineQueue: [],
  uploadWait: null,
  sendGeneration: 0,
  fromVoice: false,
  followState: null,
  liveContextTimer: null,
  callSessionId: null,
  applyActions: noop,
  petReaction: noop,
  nhapGiong: (t) => drafts.push(t),
  drawVoiceMsg: (t) => t,
  sendMessage: (t) => sent.push(t),
  refreshOrb: noop,
  appendUserMessage: noop,
  logTurn: (role, text) => stored.push([role, text]),
  currentBrainPath: () => 'brain',
  saveSession: noop,
  pushLiveContext: noop,
  setInterval: () => 1,
  clearInterval: noop,
  clearTimeout: noop,
  refreshCallBar: noop,
  setTimeout: (fn) => {
    timers.push(fn);
    return timers.length;
  },
  fallBackToStandard: () => {
    basicCalls++;
    return true;
  },
  flashNote: (k) => notes.push(k),
};
vm.createContext(box);
vm.runInContext(
  source.slice(
    source.indexOf('const listenGate ='),
    source.indexOf('// == Voice: conversation director'),
  ),
  box,
);
const start = source.indexOf('let liveStartCounter');
const end = source.indexOf('// UI context for the Live session', start);
vm.runInContext(source.slice(start, end), box);
function load(name) {
  const p = source.indexOf('function ' + name + '(');
  vm.runInContext(
    (source.slice(p - 6, p) === 'async ' ? 'async ' : '') +
      source.slice(p, source.indexOf('\n}', p) + 2),
    box,
  );
}
// stopLive and callOnScreen are no longer one-liners, so the function extractor takes them too.
['startLive', 'stopHandsFree', 'stopLive', 'callOnScreen'].forEach(load);
const run = (s) => vm.runInContext(s, box);
function final(text) {
  if (voiceOptions.acceptTranscript(text)) voiceOptions.onTranscript(text);
}
(async () => {
  // đường Cơ bản không có rào im lâu (app.js datCheDoGiong tắt rào khi không phải Live):
  // cuộc gọi nghe suốt, câu nói sau 30 giây im vẫn được gửi như thường.
  run('listenGate.enabled = false');
  run('listenGate.start()');
  final('đưa anh về trò chuyện');
  assert.deepEqual(sent, ['đưa anh về trò chuyện']);
  sent.length = 0;
  now = 30001;
  voiceOptions.onInterim('mở lịch tuần này');
  final('mở lịch tuần này');
  assert.deepEqual(sent, ['mở lịch tuần này'], 'basic path keeps listening through the call');
  sent.length = 0;

  // Đường Live: im 30 giây thì ngắt nhà cung cấp; câu nói THẬT đầu tiên là nối lại, không cần tên.
  run('listenGate.enabled = true');
  run('listenGate.start()');
  box.callMode = 'live';
  now += 29999;
  box.voiceFocusTick();
  assert.equal(stopCount, 0, 'Live stays connected before 30 seconds');
  now += 2;
  box.voiceFocusTick();
  assert.equal(stopCount, 1, 'provider closed on idle');
  assert.equal(events.at(-1), 'wake-listen');
  wakeOptions.onInterim('ừ');
  assert.equal(liveOptions, undefined, 'a single grunt does not start a connection');
  // hai chữ thật trong chữ tạm là bắt tay NGAY, chưa giữ mic (bộ nghe còn nghe nốt câu).
  wakeOptions.onInterim('mở trò');
  assert.equal(drafts.at(-1), 'mở trò', 'what the waiting listener hears is shown as a draft');
  await new Promise(setImmediate);
  assert.equal(liveOptions && liveOptions.deferMic, true, 'early handshake without the microphone');
  wakeOptions.onInterim('mở trò chuyện');
  await new Promise(setImmediate);
  assert.equal(
    events.filter((e) => e === 'live-start').length,
    1,
    'one early connection, not one per interim',
  );
  wakeOptions.onTranscript('ừ');
  assert.equal(drafts.at(-1), '');
  assert.equal(stopCount, 2, 'the final was only a grunt: the early connection is closed');
  assert.equal(run('earlyLiveSession'), null);
  wakeOptions.onInterim('mở trò');
  await new Promise(setImmediate);
  assert.equal(events.filter((e) => e === 'live-start').length, 2);
  liveOptions.onReady({ session_id: 'session-A' }); // bắt tay xong trước khi câu chốt
  assert.equal(sent.length, 0, 'nothing is sent before the sentence is final');
  wakeOptions.onTranscript('mở trò chuyện giúp anh');
  for (let i = 0; i < 5; i++) await new Promise(setImmediate);
  assert.deepEqual(
    events.slice(-2),
    ['cancel-capture', 'attach-mic'],
    'listener releases the mic, then the mic joins the open call',
  );
  assert.equal(
    events.filter((e) => e === 'live-start').length,
    2,
    'the early connection is reused, not reopened',
  );
  liveOptions.onReady({});
  assert.deepEqual(
    sent,
    ['mở trò chuyện giúp anh'],
    'the waking sentence becomes the first message, once',
  );
  assert.deepEqual(stored, [['user', 'mở trò chuyện giúp anh']]);
  run('liveReplyText = "Latest answer"');
  liveOptions.onStopped();
  liveOptions.onStopped();
  assert.deepEqual(stored.at(-1), ['naota', 'Latest answer']);
  assert.equal(stored.length, 2, 'reply without turn_done is saved exactly once on sleep');
  sent.length = 0;
  stored.length = 0;
  await box.startLive('Naota câu của phiên A');
  const stale = liveOptions;
  box.stopHandsFree();
  box.activeSid = 'session-B';
  stale.onReady({ session_id: 'session-A' });
  wakeOptions.onTranscript('Naota câu cũ của phiên trước');
  assert.equal(sent.length, 0);
  assert.equal(stored.length, 0);
  assert.equal(run('listenGate.running'), false);
  assert.equal(button.hidden, true);
  box.talkMode = true;
  run('listenGate.enabled = true; listenGate.start()');
  await box.startLive();
  liveOptions.onReady({});
  liveOptions.onTool('ask_naota', 'running');
  liveOptions.onTool('ask_naota', 'running');
  liveOptions.onSpeakEnd();
  liveOptions.onTurnDone();
  now += 29000;
  box.voiceFocusTick();
  now += 2000;
  box.voiceFocusTick();
  assert.equal(
    run('liveAwaitingWake'),
    false,
    'a spoken acknowledgement must not cancel the running tool',
  );
  liveOptions.onTool('ask_naota', 'done');
  for (let i = 0; i < 8; i++) {
    now += 29000;
    box.voiceFocusTick();
  }
  assert.equal(
    run('liveAwaitingWake'),
    false,
    'a legitimate long-running tool is not cancelled by an idle timer',
  );
  now += 29000;
  box.voiceFocusTick();
  assert.equal(run('liveAwaitingWake'), false, 'one tool finishing must not clear another');
  liveOptions.onTool('ask_naota', 'done');
  now += 29000;
  box.voiceFocusTick();
  assert.equal(run('liveAwaitingWake'), false);
  now += 1001;
  box.voiceFocusTick();
  assert.equal(run('liveAwaitingWake'), true, 'new silent Live sleeps after 30s, not 60s');
  let release;
  captureEnd = new Promise((resolve) => {
    release = resolve;
  });
  const starts = events.filter((e) => e === 'live-start').length;
  const opening = box.startLive('câu đang chờ nhả mic');
  box.stopHandsFree();
  release(true);
  await opening;
  assert.equal(
    events.filter((e) => e === 'live-start').length,
    starts,
    'cancel while waiting for capture release never opens provider',
  );
  // nối lại hỏng GIỮA cuộc gọi không chuyển sang đường Cơ bản (giọng Edge khác hẳn, người dùng
  // nghe như Naota tự đổi giọng nữ sang nam). Thử lại một lần đúng câu đó, rồi quay về chờ và báo.
  captureEnd = Promise.resolve(true);
  box.talkMode = true;
  box.callMode = 'live';
  run(
    'listenGate.enabled = true; listenGate.start(); liveAwaitingWake = false; earlyLiveSession = null; callConnected = true',
  );
  startResult = false;
  timers.length = 0;
  notes.length = 0;
  basicCalls = 0;
  const before = events.filter((e) => e === 'live-start').length;
  await box.startLive('câu sau khi tạm ngắt');
  assert.equal(basicCalls, 0, 'a mid-call reconnect failure never switches to the Basic path');
  assert.equal(timers.length, 1, 'one retry is scheduled');
  timers.shift()();
  for (let i = 0; i < 5; i++) await new Promise(setImmediate);
  assert.equal(events.filter((e) => e === 'live-start').length, before + 2, 'retried once');
  assert.equal(basicCalls, 0);
  assert.equal(timers.length, 0, 'no endless retry loop');
  assert.equal(
    run('liveAwaitingWake'),
    true,
    'after the retry fails the call goes back to waiting',
  );
  assert.deepEqual(notes, ['call.reconnect_failed']);
  // Đầu cuộc gọi (chưa nối lần nào) vẫn chuyển đường Cơ bản như trước.
  run('liveAwaitingWake = false; callConnected = false');
  await box.startLive('');
  assert.equal(basicCalls, 1, 'a first-connect failure still falls back to Basic');
  startResult = true;

  // a Live connection that drops AFTER ready no longer hangs the call up: the call waits and speaking
  // reopens it. Only Hang up, the mascot or Esc end the call.
  run('liveAwaitingWake = false; callConnected = true');
  box.talkMode = true;
  box.callMode = 'live';
  notes.length = 0;
  await box.startLive('');
  liveOptions.onReady({});
  liveOptions.onClosed();
  assert.equal(box.talkMode, true, 'a dropped Live line keeps the call');
  assert.equal(run('liveAwaitingWake'), true, 'the call goes back to waiting for speech');
  assert.deepEqual(notes, ['call.dropped']);
  // A late close from an older Live session is ignored.
  run('liveAwaitingWake = false');
  notes.length = 0;
  const oldClosed = liveOptions.onClosed;
  await box.startLive('');
  liveOptions.onReady({});
  oldClosed();
  assert.equal(run('liveAwaitingWake'), false, 'a stale session close does not touch the new one');
  assert.deepEqual(notes, []);

  // The call is pinned to its conversation: Live reconnects reuse it even after another conversation was opened.
  run("callSessionId = 'session-call'");
  box.activeSid = 'session-agent';
  await box.startLive('');
  assert.equal(
    liveOptions.sessionId(),
    'session-call',
    'Live reconnects into the call conversation',
  );
  stored.length = 0;
  liveOptions.onTranscript('user', 'xin chào', true);
  assert.deepEqual(stored, [], 'no bubble of the call is drawn into another conversation');
  box.activeSid = 'session-call';
  liveOptions.onTranscript('user', 'xin chào', true);
  assert.deepEqual(
    stored,
    [['user', 'xin chào']],
    'back on the call conversation, bubbles show again',
  );
  box.stopHandsFree();
  assert.equal(run('callSessionId'), null, 'hang-up forgets the pinned conversation');
  console.log(
    'voice focus app: basic listens through the call, Live sleeps at 30 s and wakes on real speech, duplicate ready, stale handoff, no mid-call voice switch pass',
  );
})().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
