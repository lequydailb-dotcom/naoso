/*
 * Two phone bugs a real user hit in the same chat session.
 *
 *   node tests/js/test_mobile_enter_va_hoi_suc_pwa.js
 *
 * 1. A touch keyboard has no Shift+Enter, so desktop-style "Enter sends" left no way at all to
 *    write a multi-line message. On touch, Enter adds a line and the Send button sends.
 * 2. iOS freezes a home-screen app in the background: the socket dies, messages that arrive
 *    meanwhile never reach the live stream, and a standalone app has no reload button. On wake
 *    the app has to heal itself: reconnect the socket and fetch the conversation again.
 */
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const fromDashboard = (name) => path.join(ROOT, 'dashboard', name);
const appSource = fs.readFileSync(fromDashboard('app.js'), 'utf8');
const indexHtml = fs.readFileSync(fromDashboard('index.html'), 'utf8');

const failures = [];
function check(label, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}`);
  if (!passed) failures.push(label);
}

// Part 1: Enter on a touch screen. The rules live in chat-acts.js (NaotaActs.enterSends) so the
// Team chat uses the same ones, and they are exercised directly here.
const { enterSends } = require(fromDashboard('chat-acts.js'));
const touchScreen = { matchMedia: (query) => ({ matches: query === '(pointer: coarse)' }) };
const mouseScreen = { matchMedia: () => ({ matches: false }) };
const plainEnter = { key: 'Enter', shiftKey: false, keyCode: 13 };
const withKeys = (extra) => ({ ...plainEnter, ...extra });

check(
  'on a coarse pointer, Enter does not send',
  enterSends(plainEnter, false, touchScreen) === false,
);
// Decided by the pointer, not the width: a touch laptop used with a mouse still sends on Enter.
check('enterSends ignores the screen width', !/innerWidth/.test(enterSends.toString()));
check(
  'with a mouse, Enter sends and Shift+Enter breaks the line',
  enterSends(plainEnter, false, mouseScreen) === true &&
    enterSends(withKeys({ shiftKey: true }), false, mouseScreen) === false,
);
check(
  'an IME composition never sends, whatever the device',
  enterSends(withKeys({ keyCode: 229 }), false, mouseScreen) === false &&
    enterSends(plainEnter, true, mouseScreen) === false,
);
check(
  'the main chat keydown handler calls the shared rules',
  /if \(window\.NaotaActs\.enterSends\(ev, imeState\(\)\)\) \{\s*ev\.preventDefault\(\);\s*sendMessage\(\);\s*\}/.test(
    appSource,
  ),
);

// Part 2: healing after a background freeze.
check(
  'connect() refuses a second socket (it is reached from the 3s retry and from waking up)',
  /readyState === WebSocket\.OPEN \|\| chatSocket\.readyState === WebSocket\.CONNECTING\)\s*\)\s*return;/.test(
    appSource,
  ),
);
check(
  'visibilitychange tells the app it woke up',
  /addEventListener\('visibilitychange'/.test(appSource),
);
check(
  'pageshow catches a page restored from bfcache',
  /addEventListener\('pageshow'/.test(appSource),
);
check(
  'waking reconnects at once instead of waiting for the retry',
  /resumeAfterSleep/.test(appSource) && /try \{\s*dialSocket\(\);\s*\}/.test(appSource),
);
check(
  'the open conversation is fetched again to recover missed messages',
  /loadSession\(activeSid\)/.test(appSource),
);
// A few seconds away (flicking between apps) should not trigger a reload, hence a threshold.
check(
  'a minimum sleep length gates the refetch',
  /pageHiddenAt < 20000|20000 > /.test(appSource) || /pageHiddenAt < 20 \* 1000/.test(appSource),
);

// Cache busting: phones must fetch the new app.js.
const appVersionMatch = indexHtml.match(/app\.js\?v=(\d+)/);
const appVersion = Number((appVersionMatch && appVersionMatch[1]) || 0);
check('app.js carries a bumped ?v= (90 or more)', appVersion >= 90);

if (failures.length) {
  console.log(
    `\nFAIL - test_mobile_enter_va_hoi_suc_pwa: ${failures.length} lỗi: ${failures.join(', ')}`,
  );
  process.exit(1);
}
console.log('\nOK - test_mobile_enter_va_hoi_suc_pwa: tất cả pass');
