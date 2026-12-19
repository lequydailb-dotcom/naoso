/*
 * The Team chat handles Enter exactly like the main chat, through one shared helper
 * (NaotaActs.enterSends in chat-acts.js):
 *   - an IME composition never sends;
 *   - a touch screen keeps Enter as a new line and sends with the Send button;
 *   - a computer sends on Enter and breaks the line on Shift+Enter.
 *
 *   node tests/js/test_chat_enter_shared.js
 */
'use strict';
const fs = require('fs');
const path = require('path');

const DASHBOARD = path.join(__dirname, '..', '..', 'dashboard');
const { enterSends, trackComposition } = require(path.join(DASHBOARD, 'chat-acts.js'));
const teamsSource = fs.readFileSync(path.join(DASHBOARD, 'teams.js'), 'utf8');

let failureCount = 0;
function check(label, passed, detail) {
  const note = passed || !detail ? '' : `  ${detail}`;
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}${note}`);
  if (!passed) failureCount++;
}

// Three kinds of window: a touch phone, a mouse computer, and an old browser whose matchMedia throws.
const phone = { matchMedia: (query) => ({ matches: query === '(pointer: coarse)' }) };
const computer = { matchMedia: () => ({ matches: false }) };
const oldBrowser = {
  matchMedia() {
    throw new Error('old browser');
  },
};
const enterKey = (overrides) => ({
  key: 'Enter',
  shiftKey: false,
  keyCode: 13,
  isComposing: false,
  ...overrides,
});

check('computer: Enter sends', enterSends(enterKey(), false, computer) === true);
check(
  'computer: Shift+Enter breaks the line',
  enterSends(enterKey({ shiftKey: true }), false, computer) === false,
);
check('phone: Enter breaks the line', enterSends(enterKey(), false, phone) === false);
check(
  'IME: isComposing, keyCode 229 and our own composing flag all block sending',
  enterSends(enterKey({ isComposing: true }), false, computer) === false &&
    enterSends(enterKey({ keyCode: 229 }), false, computer) === false &&
    enterSends(enterKey(), true, computer) === false,
);
check(
  'a key other than Enter never sends',
  enterSends(enterKey({ key: 'a' }), false, computer) === false,
);
check(
  'a missing or throwing matchMedia is treated as a computer',
  enterSends(enterKey(), false, oldBrowser) === true && enterSends(enterKey(), false, {}) === true,
);

// Composition events bubble, so the Team page listens on its root element; the input itself is
// redrawn too often to hold a listener.
const listeners = {};
const pageRoot = {
  addEventListener: (eventName, handler) => {
    listeners[eventName] = handler;
  },
};
const isComposing = trackComposition(pageRoot);
listeners.compositionstart();
const whileComposing = isComposing();
listeners.compositionend();
check(
  'trackComposition follows compositionstart and compositionend',
  whileComposing === true && isComposing() === false,
);
check(
  'without a root, trackComposition never reports a composition',
  trackComposition(null)() === false,
);

// teams.js is wired to the shared helper and the old rule is gone.
check(
  'the Team onKey handler sends only when the shared helper agrees',
  /acts &&\s*acts\.enterSends\(ev, state\.composing && state\.composing\(\)\)\s*\) \{\s*ev\.preventDefault\(\);\s*sendFn\(\);/.test(
    teamsSource,
  ),
);
check(
  'the Team page tracks IME composition on its root',
  /state\.composing =\s*attachCtl && attachCtl\.trackComposition \? attachCtl\.trackComposition\(node\) : null;/.test(
    teamsSource,
  ),
);
check(
  'the old Team rule that sent on Enter everywhere is gone',
  !/contains\('tm-input'\) && ev\.key === 'Enter' && !ev\.shiftKey && !ev\.isComposing/.test(
    teamsSource,
  ),
);

if (failureCount) {
  console.log(`\nFAIL - test_chat_enter_shared: ${failureCount}`);
  process.exit(1);
}
console.log('\nOK - test_chat_enter_shared');
