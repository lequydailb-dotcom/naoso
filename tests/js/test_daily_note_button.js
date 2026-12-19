/* Vault toolbar "Today's note" button plus its Ctrl/Cmd+D shortcut.

   Run: node tests/js/test_daily_note_button.js

   One click locates the Daily Log folder and opens the note for today, writing it from a template
   first if it does not exist yet. Each of these can go wrong without any visible error:

     - Which folder. Vaults in the wild call it "01 - Daily Log", "Daily Log" or just "Daily"
       (STANDARD_STRUCTURE on the server accepts all of them). Picking one fixed name would make a
       twin folder beside the real one and split the daily notes across both.
     - Which day. toISOString() works in UTC; in Vietnam (UTC+7) an evening click would open
       the note for the next day. The date has to be taken from local time.
     - Overwriting. Writing the template on a second click of the day would erase what the user
       has typed since morning. */
const fs = require('fs');
const path = require('path');
const vm = require('node:vm');

const REPO = path.join(__dirname, '..', '..');
const readDashboard = (rel) => fs.readFileSync(path.join(REPO, 'dashboard', rel), 'utf8');
const CONSOLE_JS = readDashboard('console.js');
const INDEX_HTML = readDashboard('index.html');
const DICT_VI = JSON.parse(readDashboard('i18n/vi.json'));
const DICT_EN = JSON.parse(readDashboard('i18n/en.json'));
const STANDARD_FOLDER = '01 - Daily Log';

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// Source text between two markers of console.js (end searched after start).
function sliceBetween(startMarker, endMarker) {
  const from = CONSOLE_JS.indexOf(startMarker);
  const to = CONSOLE_JS.indexOf(endMarker, from);
  return { from, to, text: CONSOLE_JS.slice(from, to) };
}

// ---------- Part 1: the helper functions, evaluated from the real console.js ----------
const helperBlock = sliceBetween('const _VT_DAILY_RE', 'let _vtDailyOpening');
check(
  'console.js still has the daily-note helper block in one piece',
  helperBlock.from > 0 && helperBlock.to > helperBlock.from,
);
const helpers = vm.runInNewContext(
  helperBlock.text + '; ({ _VT_DAILY_RE, _vtTodayDate, _vtDailyFolder, _vtDailyTemplate })',
  { window: { t: (key) => '<' + key + '>' }, LOC: () => 'vi-VN' },
);

// Folder lookup: [label, directory listing, expected folder].
const folder = (name) => ({ name, type: 'dir' });
const FOLDER_CASES = [
  ['a numbered folder is found', [folder('01 - Daily Log')], '01 - Daily Log'],
  ['a folder without the number is found', [folder('Daily Log')], 'Daily Log'],
  ['the short form is found', [folder('daily')], 'daily'],
  [
    'CANARY: no daily folder yet means the standard name, so /files/write makes it',
    [folder('wiki'), folder('sources')],
    STANDARD_FOLDER,
  ],
  [
    'a file called Daily Log is not mistaken for the folder',
    [{ name: 'Daily Log', type: 'file' }],
    STANDARD_FOLDER,
  ],
  [
    'names that only resemble it are not picked',
    [folder('Daily Logs'), folder('My Daily Log')],
    STANDARD_FOLDER,
  ],
  ['a null listing is handled without throwing', null, STANDARD_FOLDER],
];
for (const [label, listing, expected] of FOLDER_CASES) {
  check(label, helpers._vtDailyFolder(listing) === expected);
}

// Dates are made with the local-time Date constructor so the result is the same in any CI zone.
// Example of the trap: 23:30 local in UTC+7 is still the same day in UTC, but 00:30 local on the
// 12th is the 11th in UTC.
check(
  'the day comes from local time and is zero padded',
  helpers._vtTodayDate(new Date(2026, 8, 5, 23, 30)) === '2026-09-05',
);
check(
  'CANARY: half past midnight stays on the same calendar day',
  helpers._vtTodayDate(new Date(2026, 0, 1, 0, 30)) === '2026-01-01',
);
check('called with nothing it returns today', /^\d{4}-\d{2}-\d{2}$/.test(helpers._vtTodayDate()));

const template = helpers._vtDailyTemplate('2026-09-11');
check(
  'the template opens with frontmatter type: daily',
  /^---\ntype: daily\ndate: 2026-09-11\n/.test(template),
);
check('the heading of the template is the date', template.includes('# 2026-09-11'));
check('the heading adds the weekday in the UI language', /# 2026-09-11 - \S/.test(template));
check('there is a checkbox task line for dataview', template.includes('- [ ] '));
check(
  'template wording is taken from the dictionary',
  template.includes('<cs.vt_daily_tasks>') && template.includes('<cs.vt_daily_notes>'),
);

// ---------- Part 2: the toolbar button and what it calls ----------
const htmlAt = (id) => INDEX_HTML.indexOf('id="' + id + '"');
check(
  'index.html has the vtDaily button on the Vault toolbar',
  INDEX_HTML.includes('id="vtDaily"'),
);
check(
  'it is placed after the new-file button and before refresh',
  htmlAt('vtNewFile') < htmlAt('vtDaily') && htmlAt('vtDaily') < htmlAt('vtRefresh'),
);
check('its tooltip is translated', INDEX_HTML.includes('data-i18n-title="vault.daily"'));
check('_vtWire looks the button up', /getElementById\(['"]vtDaily['"]\)/.test(CONSOLE_JS));
check(
  'a click runs _vtOpenTodayNote',
  /dailyBtn\.onclick = \(\) => _vtOpenTodayNote\(\)/.test(CONSOLE_JS),
);

// The opener must read first and only write inside the "missing" branch.
const opener = sliceBetween('async function _vtOpenTodayNote', 'function _vtWire()').text;
const readAt = opener.indexOf('/files/read');
check(
  '/files/read comes before /files/write',
  readAt > 0 && readAt < opener.indexOf('/files/write'),
);
check('CANARY: a note that exists is left as it is', /if \(!exists\) \{/.test(opener));
check('the note is opened in the editor at the end', /openNote\(relPath,/.test(opener));
check(
  'a failed write is reported rather than opening a blank file',
  opener.includes('cs.vt_daily_fail') && /return;/.test(opener),
);
check(
  'the note opens inside the frame, not maximised',
  /openNote\(relPath, \{[^}]*\}, \{ inPlace: true \}\)/.test(opener),
);
// Files open in the frame by default; only opts.full or the maximise button go full screen, and
// inPlace pulls the editor back into the frame even if it was left maximised.
check(
  'openNote maximises only on request and inPlace always means the frame',
  /if \(options && options\.full\) editor\.classList\.add\(['"]ne-full['"]\);\s*else if \(!wasOpen \|\| \(options && options\.inPlace\)\) editor\.classList\.remove\(['"]ne-full['"]\);/.test(
    CONSOLE_JS,
  ),
);
check(
  'CANARY: only a 404 counts as missing, other errors never trigger a write',
  /exists = resp\.status !== 404/.test(opener),
);

// ---------- Part 2b: Ctrl/Cmd+D, using the real key handler ----------
const keyBlock = sliceBetween(
  'function _vtDailyKey',
  "document.addEventListener('keydown', _vtDailyKey)",
);
check(
  'the key handler exists and is attached to document',
  keyBlock.from > 0 && keyBlock.to > keyBlock.from,
);

let openCount = 0;
const fakeNavigator = { platform: 'Win32' };
const onKey = vm.runInNewContext(keyBlock.text + '; _vtDailyKey', {
  _vtOpenTodayNote: () => {
    openCount++;
  },
  navigator: fakeNavigator,
});

// Key targets: inside the note editor or Vault panel, or anywhere else (chat box, other pages).
const insideEditor = { closest: (selector) => (/#noteEditor/.test(selector) ? {} : null) };
const elsewhere = { closest: () => null };

// Send a "d" keydown with the given overrides; returns true if the handler called preventDefault.
function pressD(overrides) {
  let prevented = false;
  const event = {
    key: 'd',
    code: 'KeyD',
    target: insideEditor,
    preventDefault: () => {
      prevented = true;
    },
  };
  onKey(Object.assign(event, overrides));
  return prevented;
}

// [label, platform, event overrides, should the key be taken, expected opens].
const KEY_CASES = [
  ['Ctrl+D opens the note and stops the bookmark dialog', 'Win32', { ctrlKey: true }, true, 1],
  [
    'the Vietnamese layout still matches on the key code',
    'Win32',
    { ctrlKey: true, key: 'đ' },
    true,
    1,
  ],
  [
    'auto-repeat from a held key opens nothing more',
    'Win32',
    { ctrlKey: true, repeat: true },
    true,
    0,
  ],
  ['Ctrl+Shift+D is left to the browser', 'Win32', { ctrlKey: true, shiftKey: true }, false, 0],
  ['typing a plain d is ignored', 'Win32', {}, false, 0],
  [
    'CANARY: Ctrl+D outside the editor and Vault panel still bookmarks',
    'Win32',
    { ctrlKey: true, target: elsewhere },
    false,
    0,
  ],
  [
    'an event without a target element is ignored',
    'Win32',
    { ctrlKey: true, target: null },
    false,
    0,
  ],
  ['on Windows and Linux, Win+D is not taken', 'Win32', { metaKey: true }, false, 0],
  ['on a Mac, Cmd+D opens the note', 'MacIntel', { metaKey: true }, true, 1],
  [
    'CANARY: on a Mac, Ctrl+D is not taken (Cmd is the modifier there)',
    'MacIntel',
    { ctrlKey: true },
    false,
    0,
  ],
];
for (const [label, platform, overrides, taken, opens] of KEY_CASES) {
  fakeNavigator.platform = platform;
  openCount = 0;
  const prevented = pressD(overrides);
  check(label, prevented === taken && openCount === opens);
}
fakeNavigator.platform = 'Win32';
check(
  'both tooltips mention the shortcut',
  /Ctrl\+D/.test(DICT_VI['vault.daily']) && /Cmd\+D/.test(DICT_EN['vault.daily']),
);

// ---------- Part 3: dictionary keys ----------
for (const key of ['vault.daily', 'cs.vt_daily_tasks', 'cs.vt_daily_notes', 'cs.vt_daily_fail']) {
  check(`${key} is defined in vi and en`, key in DICT_VI && key in DICT_EN);
}

console.log('');
if (failed.length) {
  console.log('RED ' + failed.length + ' checks');
  process.exit(1);
}
console.log('All green.');
