// Voice capture versus chat sessions: switching or leaving a conversation must not let
// half-heard speech, queued barge-ins or reconnect resends land in the wrong chat.
// The real functions are cut out of dashboard/app.js and run against a stub page.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const APP_SOURCE = fs.readFileSync('dashboard/app.js', 'utf8');

function installFunctions(sandbox, functionNames) {
  for (const fnName of functionNames) {
    const header = APP_SOURCE.indexOf('function ' + fnName + '(');
    assert.ok(header >= 0, fnName);
    const body = APP_SOURCE.slice(header, APP_SOURCE.indexOf('\n}', header) + 2);
    vm.runInNewContext(body, sandbox);
  }
}

const doNothing = () => {};
const alwaysFalse = () => false;
let listenCancels = 0;

// Every global the extracted functions touch, with harmless stand-ins.
const page = {
  adaptUi: {
    cancel: doNothing,
    running: alwaysFalse,
    input: alwaysFalse,
    manual: alwaysFalse,
    holding: alwaysFalse,
    blocked: alwaysFalse,
    start: doNothing,
    save: doNothing,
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
  talkMode: false,
  activeSid: 'old',
  window: {},
  chatArea: { innerHTML: '' },
  listenGate: { stop: doNothing },
  wakeVoice: { cancelListening: doNothing },
  voiceBtn: { classList: { remove: doNothing } },
  turnTaker: { micOff: () => [] },
  voice: {
    cancelListening: () => {
      listenCancels++;
    },
    stopSpeaking: doNothing,
  },
  setTimeout: (callback) => callback,
  clearTimeout: doNothing,
  refreshVoiceFocus: doNothing,
  stopLive: doNothing,
  nhapGiong: doNothing,
  applyActions: doNothing,
  clearActivity: doNothing,
  removeOlderPrompt: doNothing,
  saveSession: doNothing,
  announceSessions: doNothing,
  syncBusyUi: doNothing,
  forgetSessionIfChanged: doNothing,
};

installFunctions(page, [
  'stopHandsFree',
  'clearChatView',
  'dropOldSessionWork',
  'updateUserMsg',
  'dropLastUserMsg',
  'queueFiller',
  'flushFiller',
  'flushOffline',
]);

let failedCount = 0;
function scenario(title, body) {
  try {
    body();
    console.log('ok', title);
  } catch (err) {
    failedCount++;
    console.error('FAIL', title, err.message);
  }
}

// Collects whatever the code tries to send, so a scenario can prove nothing went out.
function captureSends() {
  const outbox = [];
  page.sendMessage = (text) => outbox.push(text);
  return outbox;
}

scenario('closing a chat stops the microphone even when no call is running', () => {
  page.clearChatView();
  assert.equal(listenCancels, 1);
  assert.equal(page.activeSid, null);
});

// Mid-call navigation (Partners page, history list) must keep the call alive and only
// throw away the work that was addressed to the conversation being left.
scenario('a call survives leaving the chat while its pending sends are discarded', () => {
  const realHangUp = page.stopHandsFree;
  let hangUps = 0;
  page.stopHandsFree = () => {
    hangUps++;
  };
  try {
    Object.assign(page, {
      talkMode: true,
      callMode: 'basic',
      sendGeneration: 0,
      offlineQueue: ['câu ở A'],
    });
    listenCancels = 0;
    page.clearChatView();
    assert.equal(hangUps, 0, 'call keeps running');
    assert.equal(page.talkMode, true);
    assert.equal(page.sendGeneration, 1, 'replies still travelling to the old chat are voided');
    assert.equal(page.offlineQueue.length, 0, 'the resend queue is emptied before the new chat');
    assert.equal(listenCancels, 1, 'partial speech is discarded and listening restarts');
  } finally {
    page.stopHandsFree = realHangUp;
    page.talkMode = false;
    page.activeSid = 'old';
  }
});

scenario('a late speech correction leaves a newer user message alone', () => {
  page.chatLog = [{ role: 'user', text: 'câu mới' }];
  const bubble = { dataset: { text: 'câu mới' }, querySelector: () => null };
  page.chatArea.querySelectorAll = () => [bubble];
  page.updateUserMsg('Naota', 'câu cũ');
  assert.equal(bubble.dataset.text, 'câu mới');
  assert.equal(page.chatLog[0].text, 'câu mới');
});

scenario('a barge-in queued in chat A is dropped once the session is cancelled', () => {
  const outbox = captureSends();
  page.activeSid = 'A';
  page.queueFiller('câu ở A');
  page.stopHandsFree();
  page.activeSid = 'B';
  page.flushFiller();
  assert.equal(outbox.length, 0);
});

scenario('a resend timer armed for chat A fires harmlessly after moving to chat B', () => {
  const timers = [];
  page.setTimeout = (callback) => {
    timers.push(callback);
  };
  const outbox = captureSends();
  page.offlineQueue = ['câu ở A'];
  page.flushOffline();
  page.stopHandsFree();
  page.activeSid = 'B';
  timers.forEach((callback) => callback());
  assert.equal(outbox.length, 0);
});

scenario('dropping a noise message only removes the matching sent bubble', () => {
  page.chatLog = [{ role: 'user', text: 'câu mới' }];
  let bubblesRemoved = 0;
  const sentBubble = {
    parentNode: {
      removeChild: () => {
        bubblesRemoved++;
      },
    },
  };
  page.chatArea.querySelectorAll = (selector) => {
    assert.equal(selector, '.msg-user:not(.msg-nhap-giong)');
    return [sentBubble];
  };
  assert.equal(page.dropLastUserMsg('câu cũ'), false);
  assert.equal(bubblesRemoved, 0);
  assert.equal(page.chatLog.length, 1);
  assert.equal(page.dropLastUserMsg('câu mới'), true);
  assert.equal(bubblesRemoved, 1);
  assert.equal(page.chatLog.length, 0);
});

if (failedCount) process.exitCode = 1;
