// Call focus in dashboard/app.js, driven through the real callbacks: the Basic path listens for
// the whole call, Live drops the provider after 30 s of silence and reconnects on real speech,
// and none of the late or stale events may send, store or switch voices. Microphone, network
// and browser objects are all fakes.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { Attention } = require('../../dashboard/voice-attention.js');

const appSource = fs.readFileSync('dashboard/app.js', 'utf8');

let clock = 0;
let liveHooks;
let wakeHooks;
let mainHooks;
let providerStops = 0;
let captureEnd = Promise.resolve(true);
let liveConnects = true;
let fallbackCount = 0;
const pendingTimers = [];
const flashed = [];
const outbox = [];
const transcript = [];
const draftLines = [];
const trace = [];
const callButton = {};
const ignore = () => {};
const none = () => [];
const no = () => false;

class FakeRecognizer {
  constructor(hooks) {
    // The first instance is the main voice, the second one the wake listener.
    if (mainHooks) wakeHooks = hooks;
    else mainHooks = hooks;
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
    trace.push('cancel-capture');
  }
  startListening() {
    trace.push('wake-listen');
  }
  stopSpeaking() {}
}

const fakeLive = {
  start: async (hooks) => {
    liveHooks = hooks;
    trace.push('live-start');
    return liveConnects;
  },
  attachMic: async () => {
    trace.push('attach-mic');
    return true;
  },
  stop: () => {
    providerStops++;
  },
  isSpeaking: no,
  sendText: (text) => outbox.push(text),
};

const sandbox = {
  adaptUi: {
    cancel: ignore,
    running: no,
    input: no,
    manual: no,
    holding: no,
    blocked: no,
    start: ignore,
    save: ignore,
  },
  adaptivePending: new Map(),
  adaptiveCarry: '',
  window: {
    NaotaVoiceAttention: {
      Attention: class extends Attention {
        constructor() {
          super({ now: () => clock });
        }
      },
    },
    t: (key) => key,
    NaotaVoiceLive: fakeLive,
  },
  NaotaVoice: FakeRecognizer,
  Date: { now: () => clock },
  document: { getElementById: () => callButton },
  voiceBtn: { classList: { add: ignore, remove: ignore, toggle: ignore } },
  talkMode: true,
  callMode: 'standard',
  isBusyTurn: false,
  activeSid: 'session-A',
  turnTaker: {
    micOn: none,
    micOff: none,
    endpoint: none,
    delayFor: () => 1200,
    toolCall: none,
    turnDone: none,
    ttsEnd: none,
    interim: none,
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
  applyActions: ignore,
  petReaction: ignore,
  nhapGiong: (text) => draftLines.push(text),
  drawVoiceMsg: (text) => text,
  sendMessage: (text) => outbox.push(text),
  refreshOrb: ignore,
  appendUserMessage: ignore,
  logTurn: (role, text) => transcript.push([role, text]),
  currentBrainPath: () => 'brain',
  saveSession: ignore,
  pushLiveContext: ignore,
  setInterval: () => 1,
  clearInterval: ignore,
  clearTimeout: ignore,
  refreshCallBar: ignore,
  setTimeout: (callback) => {
    pendingTimers.push(callback);
    return pendingTimers.length;
  },
  fallBackToStandard: () => {
    fallbackCount++;
    return true;
  },
  flashNote: (key) => flashed.push(key),
};
vm.createContext(sandbox);

// Two blocks of app.js run whole: the listen gate up to the conversation director, and the
// Live session state up to its UI-context helper.
function runBetween(startMarker, endMarker) {
  const from = appSource.indexOf(startMarker);
  const to = appSource.indexOf(endMarker, from);
  vm.runInContext(appSource.slice(from, to), sandbox);
}
runBetween('const listenGate =', '// == Voice: conversation director');
runBetween('let liveStartCounter', '// UI context for the Live session');

// stopLive and callOnScreen grew past one line, so they are pulled out like the others.
function installFunction(fnName) {
  const at = appSource.indexOf('function ' + fnName + '(');
  const isAsync = appSource.slice(at - 6, at) === 'async ';
  const body = appSource.slice(at, appSource.indexOf('\n}', at) + 2);
  vm.runInContext((isAsync ? 'async ' : '') + body, sandbox);
}
['startLive', 'stopHandsFree', 'stopLive', 'callOnScreen'].forEach(installFunction);

const evalApp = (code) => vm.runInContext(code, sandbox);
const settle = () => new Promise(setImmediate);
async function settleTimes(rounds) {
  for (let round = 0; round < rounds; round++) await settle();
}
const liveStartCount = () => trace.filter((entry) => entry === 'live-start').length;
function advance(ms) {
  clock += ms;
  sandbox.voiceFocusTick();
}
function hearFinal(text) {
  if (mainHooks.acceptTranscript(text)) mainHooks.onTranscript(text);
}

async function main() {
  // Basic path: no long-silence gate (datCheDoGiong in app.js turns it off outside Live), so
  // a sentence spoken after 30 quiet seconds still goes out as usual.
  evalApp('listenGate.enabled = false');
  evalApp('listenGate.start()');
  hearFinal('đưa anh về trò chuyện');
  assert.deepEqual(outbox, ['đưa anh về trò chuyện']);
  outbox.length = 0;
  clock = 30001;
  mainHooks.onInterim('mở lịch tuần này');
  hearFinal('mở lịch tuần này');
  assert.deepEqual(outbox, ['mở lịch tuần này'], 'Basic still hears after a long silence');
  outbox.length = 0;

  // Live path: 30 s of silence closes the provider; the first REAL words reopen it, no name needed.
  evalApp('listenGate.enabled = true');
  evalApp('listenGate.start()');
  sandbox.callMode = 'live';
  advance(29999);
  assert.equal(providerStops, 0, 'still connected just under 30 s');
  advance(2);
  assert.equal(providerStops, 1, 'idle Live provider is closed');
  assert.equal(trace.at(-1), 'wake-listen');
  wakeHooks.onInterim('ừ');
  assert.equal(liveHooks, undefined, 'a lone grunt opens nothing');
  // Two real words in an interim start the handshake at once, without the mic yet.
  wakeHooks.onInterim('mở trò');
  assert.equal(draftLines.at(-1), 'mở trò', 'the wake listener shows what it hears as a draft');
  await settle();
  assert.equal(liveHooks && liveHooks.deferMic, true, 'handshake begins before the mic joins');
  wakeHooks.onInterim('mở trò chuyện');
  await settle();
  assert.equal(liveStartCount(), 1, 'interims share one early connection');
  wakeHooks.onTranscript('ừ');
  assert.equal(draftLines.at(-1), '');
  assert.equal(providerStops, 2, 'a grunt-only final closes the early connection');
  assert.equal(evalApp('earlyLiveSession'), null);
  wakeHooks.onInterim('mở trò');
  await settle();
  assert.equal(liveStartCount(), 2);
  liveHooks.onReady({ session_id: 'session-A' }); // handshake done before the sentence is final
  assert.equal(outbox.length, 0, 'no send until the sentence is final');
  wakeHooks.onTranscript('mở trò chuyện giúp anh');
  await settleTimes(5);
  assert.deepEqual(
    trace.slice(-2),
    ['cancel-capture', 'attach-mic'],
    'the wake listener lets go of the mic before it joins the call',
  );
  assert.equal(liveStartCount(), 2, 'the early connection is kept, not opened again');
  liveHooks.onReady({});
  assert.deepEqual(outbox, ['mở trò chuyện giúp anh'], 'the waking sentence is sent once');
  assert.deepEqual(transcript, [['user', 'mở trò chuyện giúp anh']]);
  evalApp('liveReplyText = "Latest answer"');
  liveHooks.onStopped();
  liveHooks.onStopped();
  assert.deepEqual(transcript.at(-1), ['naota', 'Latest answer']);
  assert.equal(transcript.length, 2, 'an unfinished reply is stored once when Live sleeps');
  outbox.length = 0;
  transcript.length = 0;

  // A handoff that arrives after hang-up and a session switch changes nothing.
  await sandbox.startLive('Naota câu của phiên A');
  const staleHooks = liveHooks;
  sandbox.stopHandsFree();
  sandbox.activeSid = 'session-B';
  staleHooks.onReady({ session_id: 'session-A' });
  wakeHooks.onTranscript('Naota câu cũ của phiên trước');
  assert.equal(outbox.length, 0);
  assert.equal(transcript.length, 0);
  assert.equal(evalApp('listenGate.running'), false);
  assert.equal(callButton.hidden, true);

  // Running tools hold the call awake, and each one is tracked on its own.
  sandbox.talkMode = true;
  evalApp('listenGate.enabled = true; listenGate.start()');
  await sandbox.startLive();
  liveHooks.onReady({});
  liveHooks.onTool('ask_naota', 'running');
  liveHooks.onTool('ask_naota', 'running');
  liveHooks.onSpeakEnd();
  liveHooks.onTurnDone();
  advance(29000);
  advance(2000);
  assert.equal(evalApp('liveAwaitingWake'), false, 'a spoken "ok" keeps the tool running');
  liveHooks.onTool('ask_naota', 'done');
  for (let lap = 0; lap < 8; lap++) advance(29000);
  assert.equal(evalApp('liveAwaitingWake'), false, 'a long tool outlives the idle timer');
  advance(29000);
  assert.equal(evalApp('liveAwaitingWake'), false, 'finishing one tool leaves the other counted');
  liveHooks.onTool('ask_naota', 'done');
  advance(29000);
  assert.equal(evalApp('liveAwaitingWake'), false);
  advance(1001);
  assert.equal(evalApp('liveAwaitingWake'), true, 'a fresh silent Live sleeps at 30 s, not 60 s');

  // Hanging up while the mic is still being released must not open the provider.
  let releaseCapture;
  captureEnd = new Promise((resolve) => {
    releaseCapture = resolve;
  });
  const startsBeforeCancel = liveStartCount();
  const pendingStart = sandbox.startLive('câu đang chờ nhả mic');
  sandbox.stopHandsFree();
  releaseCapture(true);
  await pendingStart;
  assert.equal(liveStartCount(), startsBeforeCancel, 'cancel during mic release opens nothing');

  // A reconnect that fails MID-call must not fall back to Basic (the Edge voice sounds like a
  // different person). It retries that sentence once, then waits again and tells the user.
  captureEnd = Promise.resolve(true);
  sandbox.talkMode = true;
  sandbox.callMode = 'live';
  evalApp(
    'listenGate.enabled = true; listenGate.start(); liveAwaitingWake = false; earlyLiveSession = null; callConnected = true',
  );
  liveConnects = false;
  pendingTimers.length = 0;
  flashed.length = 0;
  fallbackCount = 0;
  const startsBeforeRetry = liveStartCount();
  await sandbox.startLive('câu sau khi tạm ngắt');
  assert.equal(fallbackCount, 0, 'no switch to Basic in the middle of a call');
  assert.equal(pendingTimers.length, 1, 'exactly one retry is queued');
  pendingTimers.shift()();
  await settleTimes(5);
  assert.equal(liveStartCount(), startsBeforeRetry + 2, 'the retry ran once');
  assert.equal(fallbackCount, 0);
  assert.equal(pendingTimers.length, 0, 'the retry does not queue another');
  assert.equal(evalApp('liveAwaitingWake'), true, 'a failed retry returns the call to waiting');
  assert.deepEqual(flashed, ['call.reconnect_failed']);
  // Before the first successful connect the old Basic fallback still applies.
  evalApp('liveAwaitingWake = false; callConnected = false');
  await sandbox.startLive('');
  assert.equal(fallbackCount, 1, 'a failed first connect still goes to Basic');
  liveConnects = true;

  // Live dropping after ready no longer ends the call: it waits and speech reopens it. Only
  // Hang up, the mascot or Esc end a call.
  evalApp('liveAwaitingWake = false; callConnected = true');
  sandbox.talkMode = true;
  sandbox.callMode = 'live';
  flashed.length = 0;
  await sandbox.startLive('');
  liveHooks.onReady({});
  liveHooks.onClosed();
  assert.equal(sandbox.talkMode, true, 'the call outlives a dropped Live line');
  assert.equal(evalApp('liveAwaitingWake'), true, 'it waits for speech again');
  assert.deepEqual(flashed, ['call.dropped']);
  // A close event from an earlier Live session is ignored by the current one.
  evalApp('liveAwaitingWake = false');
  flashed.length = 0;
  const earlierOnClosed = liveHooks.onClosed;
  await sandbox.startLive('');
  liveHooks.onReady({});
  earlierOnClosed();
  assert.equal(evalApp('liveAwaitingWake'), false, 'an old close leaves the new session alone');
  assert.deepEqual(flashed, []);

  // The call belongs to its conversation: reconnects go back there even after the user opened
  // another one, and its bubbles only show in that conversation.
  evalApp("callSessionId = 'session-call'");
  sandbox.activeSid = 'session-agent';
  await sandbox.startLive('');
  assert.equal(liveHooks.sessionId(), 'session-call', 'reconnect targets the call conversation');
  transcript.length = 0;
  liveHooks.onTranscript('user', 'xin chào', true);
  assert.deepEqual(transcript, [], 'call bubbles stay out of the other conversation');
  sandbox.activeSid = 'session-call';
  liveHooks.onTranscript('user', 'xin chào', true);
  assert.deepEqual(transcript, [['user', 'xin chào']], 'bubbles return on the call conversation');
  sandbox.stopHandsFree();
  assert.equal(evalApp('callSessionId'), null, 'hanging up unpins the conversation');
  console.log(
    'voice focus app: basic listens through the call, Live sleeps at 30 s and wakes on real speech, duplicate ready, stale handoff, no mid-call voice switch pass',
  );
}

main().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
