/*
 * The Tasks page on a phone: the owner asked for the add-task button to sit lower, because it
 * stuck to the loop switch. The round + floated 76px above the bottom and covered the "Đang bật"
 * switch, the last row of a loop's details.
 *
 *   node tests/js/test_nut_them_viec_dien_thoai.js
 */
'use strict';
const fs = require('fs');
const path = require('path');

const tasksCss = fs.readFileSync(
  path.join(__dirname, '..', '..', 'dashboard', 'tasks.css'),
  'utf8',
);

let failureCount = 0;
function check(label, passed, detail) {
  const note = passed || !detail ? '' : `  ${detail}`;
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}${note}`);
  if (!passed) failureCount++;
}

const phoneMatch = /@media \(max-width: 760px\) \{([\s\S]*?)\n\}/.exec(tasksCss);
const phoneRules = (phoneMatch && phoneMatch[1]) || '';
check('the phone block was found', phoneRules.length > 0);

// The first captured number of `pattern` in the phone block, or NaN.
function phonePixels(pattern) {
  const found = pattern.exec(phoneRules);
  return found ? Number(found[1]) : NaN;
}

const buttonBottom = phonePixels(
  /\.nv-fab \{ bottom: calc\((\d+)px \+ env\(safe-area-inset-bottom, 0px\)\); \}/,
);
const pageBottomPadding = phonePixels(
  /\.nv-pbody \{ padding-bottom: calc\((\d+)px \+ env\(safe-area-inset-bottom, 0px\)\); \}/,
);
const sizeMatch = /\.nv-fab \{[^}]*width: (\d+)px/.exec(tasksCss);
const buttonSize = Number(sizeMatch ? sizeMatch[1] : undefined);
const neededPadding = buttonBottom + buttonSize + 12;

check('on a phone the + sits low, close to the corner', buttonBottom <= 24, String(buttonBottom));
check(
  'on a phone the page ends with room for the whole button, so the last row scrolls past it',
  pageBottomPadding >= neededPadding,
  `${pageBottomPadding} < ${neededPadding}`,
);
check(
  'the button still stays clear of the iPhone home bar',
  /\.nv-fab \{ bottom: calc\(\d+px \+ env\(safe-area-inset-bottom/.test(phoneRules),
);

process.exit(failureCount ? 1 : 0);
