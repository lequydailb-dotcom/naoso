/*
 * Reopening an old conversation must land at its LAST message, not at the first question.
 *
 *   node tests/js/test_giu_cho_cuon_khi_doi_trang.js
 *
 * Reported: every old conversation opened at the top, while the owner wanted to arrive at the end.
 *
 * Loading the messages was never the problem: app.js calls scrollBottom(true) once the bubbles are
 * built. What undid that was moving the node right afterwards. The Chat page borrows #chatArea
 * (console.js _borrowChatNodes) and appendChild()s it into its own frame, and a browser resets
 * scrollTop to 0 whenever a scrolled node is moved. Measured in real Chromium before the fix:
 * 4059 -> 0, silently, on every open.
 *
 * After the fix two cases were measured: sitting at the bottom stays at the bottom (0px away),
 * and reading mid-way while the frame width changes (820 -> 560) keeps the same message in view.
 * That second case rules out remembering pixels: the same text wraps differently in a narrower
 * column, so scrollHeight changes. The anchor has to be one specific message. CI only has node,
 * so this file pins the contract that can be read from the source.
 */
const fs = require('fs');
const path = require('path');

const consoleSource = fs.readFileSync(
  path.join(__dirname, '..', '..', 'dashboard', 'console.js'),
  'utf8',
);

const failures = [];
function check(label, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}`);
  if (!passed) failures.push(label);
}

// True when a block of code both takes an anchor and puts it back.
const anchorsAndRestores = (code) => /const (\w+) = _neoCuon\(\);[\s\S]*_thaCuon\(\1\)/.test(code);

check('an anchor-taking helper exists', /function _neoCuon\(\)/.test(consoleSource));
check('an anchor-restoring helper exists', /function _thaCuon\(neo\)/.test(consoleSource));

// Both directions move the node, so both need the anchor. Fixing only the trip into the Chat page
// looks finished, yet going back to the main screen would still jump to the top.
const borrowStart = consoleSource.indexOf('function _borrowChatNodes');
const borrowBody =
  borrowStart < 0 ? '' : consoleSource.slice(borrowStart, consoleSource.indexOf('\n\t}\n', borrowStart));
check('_borrowChatNodes was extracted', borrowBody.length > 100);
check('CANARY: borrowing the nodes keeps the reading position', anchorsAndRestores(borrowBody));

// A fixed length on purpose. Cutting up to "function renderChat" would stop at renderChatbots,
// which comes earlier in the file, yielding an empty slice and a green test that checked nothing.
const returnStart = consoleSource.indexOf('function _returnChatNodes');
const returnBody = consoleSource.slice(returnStart, returnStart + 1200);
check('_returnChatNodes was extracted', returnBody.length > 100);
check(
  'CANARY: handing the nodes back keeps the reading position too',
  anchorsAndRestores(returnBody),
);

// The anchor follows a message, not a pixel offset, because the width changes on every switch.
check(
  'CANARY: the anchor is a specific message rather than a raw scrollTop',
  /neo\.node\.getBoundingClientRect\(\)\.top/.test(consoleSource),
);
check(
  'at the bottom the anchor means "bottom", not a message',
  /return \{ day: true \}/.test(consoleSource) &&
    /neo\.day[\s\S]{0,120}(\w+)\.scrollTop = \1\.scrollHeight/.test(consoleSource),
);
// The anchored message may vanish meanwhile (session switch, chat cleared): fall to the bottom.
check(
  'a vanished anchor falls back to the bottom instead of throwing',
  /!neo\.node\.isConnected/.test(consoleSource),
);
// One measurement is too early: the new page has its DOM but its width is not final yet.
check(
  'CANARY: the position is set again on the next frame, once the width is final',
  /requestAnimationFrame\(dat\)/.test(consoleSource),
);

console.log('');
if (failures.length) {
  console.log(`THẤT BẠI ${failures.length}: ${failures.join(', ')}`);
  process.exit(1);
}
console.log('OK - test_giu_cho_cuon_khi_doi_trang: tất cả pass');
