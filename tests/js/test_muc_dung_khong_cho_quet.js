/*
 * The Usage page must NOT wait for the log scan before drawing.
 *
 *   node tests/js/test_muc_dung_khong_cho_quet.js
 *
 * Reported: the Usage page lagged on every visit, stuck on "Đang dựng chỉ số token...".
 *
 * Measured on a real machine: `~/.claude/projects` held 651 files, 602 MB, and a full scan took
 * 27 SECONDS. render() called load(true), that is `/usage/summary?refresh=1`, so not one row was
 * drawn until the scan finished, although the previous figures were already in the index.
 *
 * The contract after the fix, pinned here:
 *   - render() draws straight away from the current index: load(false), not load(true);
 *   - only then is a background scan started through `/usage/refresh`;
 *   - a scan that changed nothing does not redraw (no pointless flicker);
 *   - a user who has left the page meanwhile does not get it drawn over what they are viewing.
 * CI only has node, so the contract is checked in the source.
 */
const fs = require('fs');
const path = require('path');

const usageSource = fs.readFileSync(
  path.join(__dirname, '..', '..', 'dashboard', 'usage.js'),
  'utf8',
);

const failures = [];
function check(label, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}`);
  if (!passed) failures.push(label);
}

// The body of an indented function, from right after its opening line to its closing brace.
function bodyAfter(openingLine) {
  const afterOpening = usageSource.split(openingLine)[1] || '';
  return afterOpening.split('\n\t}')[0];
}

// Every render() check looks inside render() only.
const renderBody = bodyAfter('function render(el) {');
check('render() was found', renderBody.length > 0);

// 1. Draw now, scan later.
check(
  'CANARY: render() draws from the current index (fetchAndPaint(false))',
  /\bfetchAndPaint\(false\)/.test(renderBody),
);
check(
  'CANARY: render() no longer waits for a scan (fetchAndPaint(true))',
  !/\bfetchAndPaint\(true\)/.test(renderBody),
);
check('CANARY: a background scan is started', /scanInBackground\(/.test(renderBody));

// 2. The background scan behaves.
const scanBody = bodyAfter('function scanInBackground(el) {');
check('the background scan has its own function', scanBody.length > 0);
check('CANARY: it goes through /usage/refresh', /fetch\('\/usage\/refresh'/.test(scanBody));
check(
  'CANARY: it does not draw over a page the user has left',
  /const stillHere = el\.isConnected && view\.root === el;/.test(scanBody) &&
    /if \(stillHere && /.test(scanBody),
);
check('CANARY: nothing changed means no redraw', /scanChangedAnything\(/.test(scanBody));
const changeSignals = [/claude_files/, /codex_files/, /api_events/, /quet_lai/];
check(
  'the change test looks at all three sources and the rescan flag',
  changeSignals.every((signal) => signal.test(usageSource)),
);

// 3. load() still sends refresh explicitly. It builds `&refresh=` from its argument; if that
// argument were dropped the server would default to refresh=1 and the page would wait again,
// a regression nobody would notice.
check(
  'CANARY: fetchAndPaint() sends an explicit refresh value to the server',
  /'&refresh=' \+\s*\(rescan \? 1 : 0\)/.test(usageSource),
);

console.log('');
if (failures.length) {
  console.log(`THẤT BẠI ${failures.length}: ${failures.join(', ')}`);
  process.exit(1);
}
console.log('OK - test_muc_dung_khong_cho_quet: tất cả pass');
