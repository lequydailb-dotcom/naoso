// Returning to a chat while its turn is still in progress. Anh Vương reported: "khi naota đang
// chat, anh back ra khung chat khác và truy cập lại thì nó hiện 1 bong bóng rỗng". Reopening the
// chat painted an empty reply bubble over the activity chip before Naota had produced any text.
// The fix: only paint a bubble once the turn actually has text.
//
//     node tests/js/test_quay_lai_phien_dang_chay.js
//
// `repaintSession` is lifted out of dashboard/app.js and run against a stub chat area.
'use strict';
const fs = require('fs');
const path = require('path');

const appJs = fs.readFileSync(path.join(__dirname, '..', '..', 'dashboard', 'app.js'), 'utf8');

let failureCount = 0;
function check(label, passed, detail) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label + (passed || !detail ? '' : '  ' + detail));
  if (!passed) failureCount++;
}

const redrawMatch = /function repaintSession\(sessId, session, token, isUpdate\) \{[\s\S]*?\n\}\n/.exec(
  appJs,
);
check('found repaintSession in app.js', !!redrawMatch);

// A bubble stub: writes to its inner node land on `html` so the test can read them back.
function fakeBubble() {
  const bubble = { kind: 'bubble', dataset: {}, isConnected: true, html: '' };
  bubble.querySelector = () => ({
    set innerHTML(value) {
      bubble.html = value;
    },
  });
  return bubble;
}

// Every global repaintSession reads. `shown` collects what ends up in the chat, in order.
function buildGlobals(turnState, shown) {
  const noop = () => {};
  return {
    chatLog: [],
    activeSid: null,
    buildingBatch: false,
    oldestMsgEl: null,
    openedSnapshot: null,
    chatArea: { innerHTML: '' },
    graphSource: { value: 'brain' },
    window: { t: (key) => key, NaotaResume: null, NaotaInbox: null, NaotaBackground: null },
    turns: { s1: turnState },
    turnTaker: { turnStart: noop, turnDone: noop },
    Icons: { msg: (icon, text) => text },
    markdownToHtml: (text) => '<p>' + text + '</p>',
    outsideAlpine: (callback) => {
      callback();
    },
    drawStoredMsg: () => null,
    makeStreamBubble: () => {
      const bubble = fakeBubble();
      shown.push(bubble);
      return bubble;
    },
    showActivity: (label) => {
      shown.push({ kind: 'chip', text: String(label) });
    },
    appendToChat: (node) => {
      shown.push(node);
    },
    clearActivity: noop,
    removeOlderPrompt: noop,
    showOlderPrompt: noop,
    drawBrainLabel: noop,
    applyActions: noop,
    saveSession: noop,
    stickToBottom: noop,
    pinBottom: noop,
    syncBusyUi: noop,
    announceSessions: noop,
    // Messages still awaiting a server ack; there are none here (see test_chat_ack_resend.py).
    paintUnacked: noop,
  };
}

// Redraw session s1 with the given in-flight turn and return what the chat area received.
function redraw(turnState) {
  const shown = [];
  const globals = buildGlobals(turnState, shown);
  const paramNames = Object.keys(globals);
  const factory = new Function(...paramNames, redrawMatch[0] + '\nreturn repaintSession;');
  const veLaiPhien = factory(...paramNames.map((name) => globals[name]));
  veLaiPhien('s1', { messages: [], brain: 'brain' }, 1, false);
  return shown;
}

const kinds = (shown) => JSON.stringify(shown.map((item) => item.kind));

// Turn has steps but no words yet.
const stepsNode = { kind: 'steps' };
const silent = redraw({
  running: true,
  text: '',
  bubble: { kind: 'old-bubble' },
  buocEl: stepsNode,
});
check(
  'without text, no reply bubble appears',
  !silent.some((item) => item.kind === 'bubble'),
  kinds(silent),
);
check(
  'without text, the steps come first and then the thinking chip',
  silent.length === 2 &&
    silent[0] === stepsNode &&
    silent[1].kind === 'chip' &&
    silent[1].text === 'app.act_thinking',
  JSON.stringify(silent),
);

// Turn has already written something.
const writingTurn = { running: true, text: 'Doanh thu tuần này', bubble: null };
const writing = redraw(writingTurn);
check(
  'with text, a single bubble shows it, followed by the writing chip',
  writing.length === 2 &&
    writing[0].kind === 'bubble' &&
    /Doanh thu/.test(writing[0].html) &&
    writing[1].text === 'app.act_writing',
  JSON.stringify(writing),
);
check(
  'with text, the bubble stores its markdown for the Copy button',
  writingTurn.bubble && writingTurn.bubble.dataset.md === 'Doanh thu tuần này',
);

// A bubble left over from the previous view must be discarded; the stream makes a new one.
const staleTurn = { running: true, text: '', bubble: { kind: 'old-bubble' } };
redraw(staleTurn);
check('the leftover bubble from the earlier view is cleared', staleTurn.bubble === null);
check(
  'the streaming handler creates the bubble once words arrive',
  /if \(!run\.bubble\) \{\s*run\.bubble = makeStreamBubble\(\);/.test(appJs),
);

const emDash = String.fromCharCode(0x2014);
const enDash = String.fromCharCode(0x2013);
check(
  'the changed function has no em or en dash',
  redrawMatch && !redrawMatch[0].includes(emDash) && !redrawMatch[0].includes(enDash),
);
process.exit(failureCount ? 1 : 0);
