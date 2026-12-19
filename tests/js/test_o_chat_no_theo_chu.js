/*
 * The chat box GROWS WITH ITS TEXT, as on claude.ai: a long message or extra lines make the input
 * taller so the whole text shows, instead of scrolling inside a three-line box.
 *
 *   node tests/js/test_o_chat_no_theo_chu.js
 *
 * The root cause: app.js had sized the box from scrollHeight for a long time, but the CSS rule
 * for .voice-input pinned max-height:90px, so on desktop the growth stopped hard at about three
 * lines although the JS computed the right height. Both layers have to be checked together.
 */
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const projectFile = (relative) => fs.readFileSync(path.join(ROOT, relative), 'utf8');
const stylesheet = projectFile('dashboard/style.css');
const appSource = projectFile('dashboard/app.js');
const indexHtml = projectFile('dashboard/index.html');

const failures = [];
function check(label, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}`);
  if (!passed) failures.push(label);
}

// The ?v= number index.html loads an asset with (0 when absent).
function assetVersion(pattern) {
  const found = indexHtml.match(pattern);
  return Number((found && found[1]) || 0);
}

// CSS layer. Only the BASE (desktop) .voice-input block counts; the phone block inside a media
// query is a different rule.
const baseInputRule = (stylesheet.match(/\n\.voice-input \{[^}]*\}/) || [''])[0];
check('the base .voice-input block was found', Boolean(baseInputRule));
check(
  'the base rule no longer pins max-height:90px against the autosize',
  !baseInputRule.includes('max-height: 90px'),
);
check(
  'the base rule keeps only a screen-relative safety cap (max-height 45vh)',
  baseInputRule.includes('max-height: 45vh'),
);
// The card is a one-row grid now; "end" keeps the buttons on the last line just as flex-end did.
check(
  'the input row keeps its buttons at the bottom as the box grows (align-items: end)',
  /\.hud-voice \{[^}]*align-items: (flex-)?end/s.test(stylesheet),
);

// JS layer. The ceiling depends on where the box is: 40% of the screen on the Chat page,
// 200px on the main screen.
check('the autosize still follows scrollHeight', appSource.includes('chatInput.scrollHeight'));
check(
  'on the Chat page the box grows up to 40% of the screen, measured while typing',
  appSource.includes('Math.round(window.innerHeight * 0.4)'),
);
check(
  'the main screen ceiling is 200px, not 90px',
  /innerHeight \* 0\.4\)\s*:\s*200;/.test(appSource),
);
check(
  'after sending, the box shrinks back to one line (height reset)',
  appSource.includes("chatInput.style.height = 'auto'"),
);
check(
  'the input is a rows=1 textarea so it can shrink to one line',
  /<textarea id="chatInput"[^>]*rows="1"/.test(indexHtml),
);

// Cache busting.
check('app.js carries a bumped ?v= (93 or more)', assetVersion(/app\.js\?v=(\d+)/) >= 93);
check('style.css carries a bumped ?v= (67 or more)', assetVersion(/style\.css\?v=(\d+)/) >= 67);

console.log();
if (failures.length) {
  console.log(`THAT BAI ${failures.length}: ${failures.join(', ')}`);
  process.exit(1);
}
console.log('OK - test_o_chat_no_theo_chu: tat ca pass');
