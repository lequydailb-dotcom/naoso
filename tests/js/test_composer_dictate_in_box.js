/* Dictation writes into the chat box itself, and the box finishes with the REWRITTEN sentence.

       node tests/js/test_composer_dictate_in_box.js

   Earlier the words showed up in the box, never in a faded bubble above it like a reply. When
   recording ends (stop button, Enter, Send) a model turns what was heard into what was meant,
   and that rewritten text is what stays or gets sent. This file runs composer-dictate.js
   against a stub DOM and a stub dictation engine (the rewrite itself lives in dictate.js, see
   test_dictate_polish.js). Covered: on a computer the box tracks the words live and the final
   text takes over at idle; Send while recording sends the final text; X puts the box back; a
   phone shows nothing until the end; no faded bubble ever appears. The team chat and Chatbot
   mics are checked by reading their source. */
const fs = require('fs');
const path = require('path');

const REPO = path.join(__dirname, '../..');
const dashboardFile = (name) => path.join(REPO, 'dashboard', name);

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// A stub element: tracks value, a few flags, classes, attributes and event listeners.
function stubElement(id) {
  const handlers = {};
  const classes = new Set();
  const node = {
    id,
    value: '',
    hidden: false,
    disabled: false,
    readOnly: false,
    scrollTop: 0,
    scrollHeight: 0,
    attrs: {},
    focus() {},
    blur() {},
    setSelectionRange() {},
  };
  node.classList = {
    toggle(name, on) {
      if (on) classes.add(name);
      else classes.delete(name);
    },
    contains: (name) => classes.has(name),
  };
  node.setAttribute = function (key, value) {
    this.attrs[key] = value;
  };
  node.addEventListener = function (type, fn) {
    if (!handlers[type]) handlers[type] = [];
    handlers[type].push(fn);
  };
  node.dispatchEvent = function (event) {
    for (const fn of handlers[event.type] || []) fn.call(this, event);
    return true;
  };
  node.click = function () {
    this.dispatchEvent({ type: 'click', target: this });
  };
  return node;
}

const ELEMENT_IDS = ['hudVoice', 'dictBtn', 'chatInput', 'dictCancel', 'dictStop'].concat([
  'dictBusy',
  'sendBtn',
  'voiceBtn',
  'dictTime',
  'dictWave',
]);
const nodes = Object.fromEntries(ELEMENT_IDS.map((id) => [id, stubElement(id)]));
let sendClicks = 0;
nodes.sendBtn.addEventListener('click', () => {
  sendClicks++;
});

// The stub engine counts start/stop/cancel and keeps the callbacks the composer handed in.
let engine = null;
function makeEngine(opts) {
  return {
    opts,
    started: 0,
    stopped: 0,
    cancelled: 0,
    start() {
      this.started++;
    },
    stop() {
      this.stopped++;
    },
    cancel() {
      this.cancelled++;
      opts.onState('idle');
    },
  };
}

const dictate = require(dashboardFile('dictate.js'));
global.Event = function (type) {
  this.type = type;
};
global.document = {
  readyState: 'complete',
  hidden: false,
  activeElement: null,
  getElementById: (id) => nodes[id] || null,
  addEventListener() {},
};
global.window = {
  addEventListener() {},
  matchMedia: () => ({ matches: false }),
  NaotaDictate: {
    joinText: dictate.joinText,
    isPhoneUA: dictate.isPhoneUA,
    recentMessages: dictate.recentMessages,
    ear: () => '',
    isIOS: () => false,
    create(opts) {
      engine = makeEngine(opts);
      return engine;
    },
  },
};
global.requestAnimationFrame = () => 1;
global.cancelAnimationFrame = () => {};
global.setInterval = () => 1;
global.clearInterval = () => {};
global.getComputedStyle = () => ({ color: '#fff' });
require(dashboardFile('composer-dictate.js'));

const chatBox = nodes.chatInput;
const fadedBubbles = [];
global.window.nhapGiong = (text) => {
  fadedBubbles.push(text);
};
function useUserAgent(ua) {
  Object.defineProperty(global, 'navigator', {
    value: { userAgent: ua },
    configurable: true,
    writable: true,
  });
}
const UA = {
  desktop:
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36',
  iphone:
    'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1',
  android:
    'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Mobile Safari/537.36',
};

// Press the mic and move the engine into listening.
function beginListening() {
  nodes.dictBtn.click();
  engine.opts.onState('listening');
}
// The engine finishes: the rewritten final text arrives during transcribing, then idle.
function finishWith(finalText) {
  engine.opts.onState('transcribing');
  engine.opts.onText(finalText, true);
  engine.opts.onState('idle');
}

/* ---- Desktop: live words in the box, rewritten sentence at the end ---- */
useUserAgent(UA.desktop);
chatBox.value = 'Ghi chú:';
nodes.dictBtn.click();
check('the mic button starts the engine', engine && engine.started === 1);
check('the engine receives the chat context', typeof engine.opts.context === 'function');
engine.opts.onState('listening');
engine.opts.onText('tôi bị', false);
check('desktop: heard words appear after what was typed', chatBox.value === 'Ghi chú: tôi bị');
engine.opts.onText('tôi bị học chữ ở đây', false);
check(
  'desktop: the box keeps up as the sentence grows',
  chatBox.value === 'Ghi chú: tôi bị học chữ ở đây',
);
nodes.dictStop.click();
check('the stop button asks the engine to stop', engine.stopped === 1);
engine.opts.onState('transcribing');
engine.opts.onText('Tôi bị lỗi chữ ở đây.', true);
check(
  'while transcribing the final text is held back',
  chatBox.value === 'Ghi chú: tôi bị học chữ ở đây',
);
engine.opts.onState('idle');
check(
  'at idle the rewritten sentence replaces the heard one',
  chatBox.value === 'Ghi chú: Tôi bị lỗi chữ ở đây.',
);
check('the box is editable again', chatBox.readOnly === false);
check('no faded bubble was drawn', fadedBubbles.length === 0);

/* ---- X throws the recording away and restores what was typed ---- */
chatBox.value = 'giữ nguyên';
beginListening();
engine.opts.onText('bỏ câu này', false);
check(
  'desktop: the heard words join the typed text before X',
  chatBox.value === 'giữ nguyên bỏ câu này',
);
nodes.dictCancel.click();
check(
  'after X only the typed text remains',
  chatBox.value === 'giữ nguyên' && engine.cancelled === 1,
);

/* ---- Send while recording: stop, wait for the rewrite, send that ---- */
chatBox.value = '';
sendClicks = 0;
let boxAtSend = '';
nodes.sendBtn.addEventListener('click', () => {
  boxAtSend = chatBox.value;
});
beginListening();
engine.opts.onText('gửi luôn nhé nauta', false);
nodes.hudVoice.dispatchEvent({
  type: 'click',
  target: { closest: () => nodes.sendBtn },
  preventDefault() {},
  stopPropagation() {},
});
check(
  'Send while recording stops first and sends nothing yet',
  engine.stopped === 1 && sendClicks === 0,
);
engine.opts.onState('transcribing');
engine.opts.onText('Gửi luôn nhé Naota.', true);
check('nothing is sent while the sentence is being rewritten', sendClicks === 0);
engine.opts.onState('idle');
check(
  'the REWRITTEN sentence is the one sent',
  sendClicks === 1 && boxAtSend === 'Gửi luôn nhé Naota.',
);

/* ---- Phones keep the words until the end ---- */
const phones = { iPhone: UA.iphone, 'Android phone': UA.android };
for (const [device, ua] of Object.entries(phones)) {
  useUserAgent(ua);
  chatBox.value = '';
  beginListening();
  engine.opts.onText('tôi bị học', false);
  check(device + ': the box stays empty while speaking', chatBox.value === '');
  nodes.dictStop.click();
  finishWith('Tôi bị học.');
  check(device + ': the rewritten sentence arrives at the end', chatBox.value === 'Tôi bị học.');
}
check('no faded bubble on any device', fadedBubbles.length === 0);

/* ---- The team chat and Chatbot mics follow the same rule (source checks) ---- */
const teamsSource = fs.readFileSync(dashboardFile('teams.js'), 'utf8');
const chatbotSource = fs.readFileSync(dashboardFile('conversations.js'), 'utf8');
const composerSource = fs.readFileSync(dashboardFile('composer-dictate.js'), 'utf8');
const micSources = {
  'team chat': teamsSource,
  Chatbot: chatbotSource,
  'main chat': composerSource,
};
for (const [where, source] of Object.entries(micSources)) {
  check(
    where + ' mic: no faded bubble and no per-word live fix',
    !/createLiveFix|fixAfter|drawDictDraft|nhapGiong\(/.test(source),
  );
  check(
    where + ' mic: passes the recent chat messages as context',
    /context: (dictContext|chatContext|dictationContext)/.test(source) &&
      /recentMessages\(/.test(source),
  );
  check(
    where + ' mic: live box writing on computers only, final text never early',
    /var (live|liveEl|liveMode|writesLive) = !\((D|DOCS|DICTATE|dictate|engine)\.isPhoneUA && \2\.isPhoneUA\(\)\);/.test(
      source,
    ) &&
      /!final && live|final \|\| !live|finalText \|\|\s*!liveEl|isFinal \|\| !liveMode|writesLive && !final/.test(
        source,
      ),
  );
}
const teamsFinalAt = teamsSource.indexOf(
  'field0.value = DICTATE.joinText(state.dictBase, wasHeard)',
);
check(
  'team chat mic: final words land at idle, ahead of the Send-while-recording send',
  teamsFinalAt !== -1 &&
    teamsFinalAt < teamsSource.search(/if \(sendImmediately\) \{\s*sendFn\(\);\s*return;\s*\}/),
);
const chatbotFinalAt = chatbotSource.indexOf('if (area && heardText) {');
const chatbotSendAt = chatbotSource.search(
  /if \(sendAfter\) \{\s*sendReply\(_conv\);\s*return;\s*\}/,
);
check(
  'Chatbot mic: final words land at idle, ahead of the Send-while-recording send',
  chatbotFinalAt !== -1 && chatbotSendAt !== -1 && chatbotFinalAt < chatbotSendAt,
);

if (failed.length) {
  console.log('\nFAIL - test_composer_dictate_in_box: ' + failed.length);
  process.exit(1);
}
console.log('\nOK - test_composer_dictate_in_box: all pass');
