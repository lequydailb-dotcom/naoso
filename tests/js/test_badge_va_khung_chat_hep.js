/*
 * The Chat page header has to stay on one line on a narrow screen.
 *
 *   node tests/js/test_badge_va_khung_chat_hep.js
 *
 * On a narrow screen the header broke apart: the static title wrapped onto FOUR lines and the
 * "Thu nhỏ" (minimise) label onto two, pushing the chat far down. The minimise button caused it:
 * the row was already full and one more text button was too much.
 *
 * The other half of this file was dropped in 0.52.13. It watched the engine+model badge at the
 * top of the conversation (the eight-brain label table and the `_mainProviderModel` lookup). The
 * repo owner removed that badge, since the model already shows in the bar under the chat box,
 * and test_bo_badge_engine.js makes sure the whole chain went with it. Guarding the old table
 * here would guard something that no longer exists.
 *
 * One line of that old half stays: the label table of the Usage panel (_PROV_LABEL). It is a
 * DIFFERENT table, still used by the Usage page.
 */
const fs = require('fs');
const path = require('path');

const dashboardFile = (name) =>
  fs.readFileSync(path.join(__dirname, '..', '..', 'dashboard', name), 'utf8');
const appSource = dashboardFile('app.js');
const consoleSource = dashboardFile('console.js');
const indexHtml = dashboardFile('index.html');
// The Vietnamese text moved into the i18n dictionary, so checks cover both ends: the UI asks for
// the right key, and vi.json holds the right sentence under it.
const vietnamese = JSON.parse(dashboardFile(path.join('i18n', 'vi.json')));

const failures = [];
function check(label, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}`);
  if (!passed) failures.push(label);
}

// The ?v= number index.html loads a dashboard file with, or -1 when absent.
function cacheVersion(fileName) {
  const pattern = new RegExp(fileName.replace('.', '\\.') + '\\?v=(\\d+)');
  const found = indexHtml.match(pattern);
  return found ? Number(found[1]) : -1;
}

// Without these labels the Usage panel would print bare provider ids.
check(
  'the Usage panel label table knows Groq and Gemini',
  /PROVIDER_NAMES = \{[^}]*groq: 'Groq'/.test(appSource) &&
    /PROVIDER_NAMES = \{[^}]*gemini: 'Gemini'/.test(appSource),
);

// Part 1: a one-line header on a narrow screen.
const queryStart = consoleSource.indexOf('@media (max-width:860px)');
check('the Chat page media query was found', queryStart !== -1);
const narrowRules = consoleSource.slice(queryStart, queryStart + 900);
check(
  'CANARY: on a narrow screen the minimise button shows only its icon',
  /\.cp-min span\{\s*display:none/.test(narrowRules),
);
// The three .cp-title rules (no wrap, ellipsis, min-width:0) are gone with the static title,
// which was removed from the bar on request. The project chip in its place now carries the
// one-line, ellipsis requirement; tests/js/test_khung_project.js covers it.
check('the header has no static title left to truncate', !/cp-title/.test(consoleSource));
// The label can only be hidden because it sits in a <span>; bare text could not hide alone.
check(
  'CANARY: the minimise label sits in a <span> so it can be hidden',
  /<span(?:\s+data-i18n="cs\.cp_min")?>[^<]*cs\.cp_min['"][^<]*<\/span>/.test(consoleSource) &&
    vietnamese['cs.cp_min'] === 'Thu nhỏ',
);
// With the text hidden a screen reader needs another label for the button.
check(
  'the button keeps a screen-reader label while its text is hidden',
  /id="cpMinBtn"[\s\S]{0,200}aria-label="'\s*\+\s*esc\(window\.t\(['"]cs\.cp_min_title['"]\)\)/.test(
    consoleSource,
  ) && (vietnamese['cs.cp_min_title'] || '').includes('Thu nhỏ'),
);

// Part 2: browsers must fetch the edited files again.
check('app.js has a bumped version', cacheVersion('app.js') >= 76);
check('console.js has a bumped version', cacheVersion('console.js') >= 91);

if (failures.length) {
  console.log(
    `\nFAIL - test_badge_va_khung_chat_hep: ${failures.length} lỗi: ${failures.join(', ')}`,
  );
  process.exit(1);
}
console.log('\nOK - test_badge_va_khung_chat_hep: tất cả pass');
