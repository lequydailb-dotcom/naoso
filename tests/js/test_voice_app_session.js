const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('dashboard/app.js', 'utf8');
function load(context, names) {
  for (const name of names) {
    const start = source.indexOf('function ' + name + '(');
    assert.ok(start >= 0, name);
    vm.runInNewContext(source.slice(start, source.indexOf('\n}', start) + 2), context);
  }
}
let cancelled = 0;
const context = {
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

  queuedFiller: null,
  fillerTimer: null,
  offlineQueue: [],
  offlineQueueTimer: null,
  uploadWait: null,
  sendGeneration: 0,
  fromVoice: false,
  listenGate: { stop() {} },
  wakeVoice: { cancelListening() {} },
  refreshVoiceFocus() {},
  clearTimeout() {},
  setTimeout: (fn) => fn,
  talkMode: false,
  voice: {
    cancelListening() {
      cancelled++;
    },
    stopSpeaking() {},
  },
  voiceBtn: { classList: { remove() {} } },
  window: {},
  stopLive() {},
  nhapGiong() {},
  applyActions() {},
  turnTaker: { micOff: () => [] },
  clearActivity() {},
  removeOlderPrompt() {},
  chatArea: { innerHTML: '' },
  saveSession() {},
  announceSessions() {},
  syncBusyUi() {},
  activeSid: 'old',
  forgetSessionIfChanged() {},
};
load(context, [
  'stopHandsFree',
  'clearChatView',
  'dropOldSessionWork',
  'updateUserMsg',
  'dropLastUserMsg',
  'queueFiller',
  'flushFiller',
  'flushOffline',
]);
let failures = 0;
function test(name, fn) {
  try {
    fn();
    console.log('ok', name);
  } catch (e) {
    failures++;
    console.error('FAIL', name, e.message);
  }
}
test('leaving a conversation cancels capture even outside hands-free mode', () => {
  context.clearChatView();
  assert.equal(cancelled, 1);
  assert.equal(context.activeSid, null);
});
// Leaving a conversation during a call (Partners page, history) keeps the call; only
// what was heading to the old conversation is dropped.
test('during a call, leaving a conversation keeps the call and drops queued sends', () => {
  let hungUp = 0;
  const tat = context.stopHandsFree;
  context.stopHandsFree = () => {
    hungUp++;
  };
  try {
    context.talkMode = true;
    context.callMode = 'basic';
    context.sendGeneration = 0;
    context.offlineQueue = ['câu ở A'];
    cancelled = 0;
    context.clearChatView();
    assert.equal(hungUp, 0, 'the call is not hung up');
    assert.equal(context.talkMode, true);
    assert.equal(
      context.sendGeneration,
      1,
      'sends still in flight to the old conversation are invalidated',
    );
    assert.equal(
      context.offlineQueue.length,
      0,
      'a reconnect resend cannot reach the new conversation',
    );
    assert.equal(cancelled, 1, 'half-heard words are dropped, the hands-free loop listens again');
  } finally {
    context.stopHandsFree = tat;
    context.talkMode = false;
    context.activeSid = 'old';
  }
});
test('a delayed correction cannot overwrite a newer user message', () => {
  context.chatLog = [{ role: 'user', text: 'câu mới' }];
  const div = { dataset: { text: 'câu mới' }, querySelector: () => null };
  context.chatArea.querySelectorAll = () => [div];
  context.updateUserMsg('Naota', 'câu cũ');
  assert.equal(div.dataset.text, 'câu mới');
  assert.equal(context.chatLog[0].text, 'câu mới');
});
test('cancelling a session drops its queued barge-in before switching chats', () => {
  const sent = [];
  context.sendMessage = (t) => sent.push(t);
  context.activeSid = 'A';
  context.queueFiller('câu ở A');
  context.stopHandsFree();
  context.activeSid = 'B';
  context.flushFiller();
  assert.equal(sent.length, 0);
});
test('a reconnect send already scheduled cannot enter the next chat', () => {
  const scheduled = [],
    sent = [];
  context.setTimeout = (fn) => {
    scheduled.push(fn);
  };
  context.sendMessage = (t) => sent.push(t);
  context.offlineQueue = ['câu ở A'];
  context.flushOffline();
  context.stopHandsFree();
  context.activeSid = 'B';
  for (const fn of scheduled) fn();
  assert.equal(sent.length, 0);
});
test('noise removal matches the original user message and excludes live drafts', () => {
  context.chatLog = [{ role: 'user', text: 'câu mới' }];
  let removed = 0;
  context.chatArea.querySelectorAll = (selector) => {
    assert.equal(selector, '.msg-user:not(.msg-nhap-giong)');
    return [
      {
        parentNode: {
          removeChild() {
            removed++;
          },
        },
      },
    ];
  };
  assert.equal(context.dropLastUserMsg('câu cũ'), false);
  assert.equal(removed, 0);
  assert.equal(context.chatLog.length, 1);
  assert.equal(context.dropLastUserMsg('câu mới'), true);
  assert.equal(removed, 1);
  assert.equal(context.chatLog.length, 0);
});
if (failures) process.exitCode = 1;
