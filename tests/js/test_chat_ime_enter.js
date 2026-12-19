/* Regression guard: pressing Enter while a Vietnamese input method (or any IME) is still
   composing a word must not send the message. */
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const readDashboard = (fileName) => fs.readFileSync(path.join(dashboardDir, fileName), 'utf8');
const appJs = readDashboard('app.js');
const indexHtml = readDashboard('index.html');

const failedChecks = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failedChecks.push(label);
}

// The Enter rules sit in chat-acts.js, shared with the Team chat, so they are exercised
// by calling them rather than by reading their text.
const chatActs = require(path.join(dashboardDir, 'chat-acts.js'));
const desktopPointer = { matchMedia: () => ({ matches: false }) };
const plainEnter = { key: 'Enter', shiftKey: false, keyCode: 13 };
const enterWith = (overrides) => Object.assign({}, plainEnter, overrides);

const listeners = {};
const stubInput = {
  addEventListener: (eventName, handler) => {
    listeners[eventName] = handler;
  },
};
const isComposing = chatActs.trackComposition(stubInput);
check(
  'listens to compositionstart and compositionend',
  typeof listeners.compositionstart === 'function' &&
    typeof listeners.compositionend === 'function',
);

listeners.compositionstart();
check(
  'Enter is held back by our own composition flag',
  isComposing() === true &&
    chatActs.enterSends(plainEnter, isComposing(), desktopPointer) === false,
);
listeners.compositionend();
check('flag resets on compositionend', isComposing() === false);

check(
  'Enter is held back by the standard isComposing field',
  chatActs.enterSends(enterWith({ isComposing: true }), false, desktopPointer) === false,
);
check(
  'Enter is held back by the IME keyCode 229 fallback',
  chatActs.enterSends(enterWith({ keyCode: 229 }), false, desktopPointer) === false,
);
check(
  'an ordinary Enter still sends',
  chatActs.enterSends(plainEnter, false, desktopPointer) === true,
);

check(
  'main chat attaches the composition tracker to its input',
  /const imeState = window\.NaotaActs\.trackComposition\(chatInput\);/.test(appJs),
);
const appCacheVersion = Number((indexHtml.match(/app\.js\?v=(\d+)/) || [])[1] || 0);
check('app.js cache version was bumped', appCacheVersion >= 80);

if (failedChecks.length) {
  console.log(
    '\nFAIL - test_chat_ime_enter: ' + failedChecks.length + ' failed: ' + failedChecks.join(', '),
  );
  process.exit(1);
}
console.log('\nOK - test_chat_ime_enter: every check passed');
