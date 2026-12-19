/* Typing a new password twice before Naota saves it.

       node tests/js/test_password_confirm.js

   Password boxes hide the letters, so a single typo in a lone "new password" box saves a
   password no one knows and locks the owner out of their own Naota. The standard cure applies:
   add a second "confirm" box and have the dashboard send nothing until both boxes agree.

   The password can be changed from two places (test_2fa_loi_vao.js explains why there are two):

   - the Account page, renderAccount in console.js, boxes #acPass and #acPass2;
   - the "Login account" part of #quickSet in index.html, wired up in app.js, boxes
     #setAuthPass and #setAuthPass2.

   For both, the checks are: the confirm box comes right after the new-password box, and the save
   handler compares the two values before calling /auth/password or /auth/setup. Comparing after
   the request would store the typo first and only then complain. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');
const readDashboard = (...parts) =>
  fs.readFileSync(path.join(repoRoot, 'dashboard', ...parts), 'utf8');

const indexHtml = readDashboard('index.html');
const consoleJs = readDashboard('console.js');
const appJs = readDashboard('app.js');
const viDict = JSON.parse(readDashboard('i18n', 'vi.json'));
const enDict = JSON.parse(readDashboard('i18n', 'en.json'));

const failures = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failures.push(label);
}

const MISMATCH_TEST = 'pass !== pass2';
// What each save handler actually writes for that comparison.
const ACCOUNT_MISMATCH_TEST = 'pwd !== pass2';
const SETTINGS_MISMATCH_TEST = 'passEl !== passAgainEl';

// Positions of every fetch("<url>" in the text. app.js writes its strings in single quotes, so
// the quote can be passed in.
function fetchPositions(text, url, quote = '"') {
  const needle = `fetch(${quote}${url}${quote}`;
  const found = [];
  for (let pos = text.indexOf(needle); pos >= 0; pos = text.indexOf(needle, pos + 1)) {
    found.push(pos);
  }
  return found;
}

// True when there is at least one fetch to `url` and each of them has the two-box comparison
// somewhere earlier in the handler. Each file names the two values its own way, so the
// comparison text can be passed in too.
function comparedBeforeEachFetch(handler, url, mismatchTest = MISMATCH_TEST, quote = '"') {
  const fetches = fetchPositions(handler, url, quote);
  if (handler.indexOf(mismatchTest) < 0 || fetches.length === 0) return false;
  return fetches.every((pos) => handler.lastIndexOf(mismatchTest, pos) >= 0);
}

const countMatches = (text, pattern) => (text.match(pattern) || []).length;

function checkAccountPage() {
  const from = consoleJs.indexOf('async function renderAccount(');
  const to = consoleJs.indexOf('async function renderSecurity(', from);
  // console.js writes JS strings in single quotes: read them as double so one pattern fits both files.
  const page = consoleJs.slice(from, to).replace(/'/g, '"');
  check('console.js: located renderAccount', from > 0 && to > from);
  check(
    'Account page: #acPass2 is a new-password input',
    /id="acPass2" type="password" autocomplete="new-password"/.test(page),
  );
  const newBox = page.indexOf('id="acPass"');
  const confirmBox = page.indexOf('id="acPass2"');
  check(
    'Account page: confirm box follows the new-password box, before Save',
    newBox > 0 && confirmBox > newBox && confirmBox < page.indexOf('id="acSave"'),
  );
  check(
    'Account page: confirm label differs for first set and for change',
    /cs\.ac_new_pw2/.test(page) && /cs\.ac_pw2"/.test(page),
  );

  const onSave = page.slice(page.indexOf('getElementById("acSave").onclick'));
  check(
    'Account page: save handler reads #acPass2',
    /const pass2 = document\.getElementById\("acPass2"\)\.value/.test(onSave),
  );
  check(
    'Account page: changing compares both boxes before /auth/password',
    comparedBeforeEachFetch(onSave, '/auth/password', ACCOUNT_MISMATCH_TEST),
  );
  const setupAt = onSave.indexOf('fetch("/auth/setup"');
  check(
    'Account page: first-time set compares both boxes before /auth/setup',
    onSave.lastIndexOf(ACCOUNT_MISMATCH_TEST, setupAt) > onSave.indexOf('fetch("/auth/password"'),
  );
  check(
    'Account page: a mismatch has its own message',
    countMatches(onSave, /cs\.ac_pw_mismatch/g) >= 2,
  );
  check(
    'Account page: #acPass2 is emptied once the change succeeds',
    /getElementById\("acPass2"\)\.value = ""/.test(onSave),
  );
}

function checkSettingsBlock() {
  const block = indexHtml.slice(indexHtml.indexOf('id="quickSet"'));
  const newBox = block.indexOf('id="setAuthPass"');
  const confirmBox = block.indexOf('id="setAuthPass2"');
  check('Settings block: has the #setAuthPass2 confirm box', confirmBox > 0);
  check(
    'Settings block: #setAuthPass2 comes after #setAuthPass and before Save',
    newBox > 0 && confirmBox > newBox && confirmBox < block.indexOf('id="savePassword"'),
  );
  check(
    'Settings block: confirm box is a password input with translated label and placeholder',
    /<label data-i18n="setm\.pass2">[^<]+<\/label><input id="setAuthPass2" type="password" autocomplete="new-password"[^>]*data-i18n-ph="setm\.pass2_ph"/.test(
      block,
    ),
  );

  const from = appJs.indexOf("getElementById('savePassword').addEventListener");
  const to = appJs.indexOf("getElementById('logoutBtn')", from);
  const onSave = appJs.slice(from, to);
  check('app.js: located the savePassword handler', from > 0 && to > from);
  check(
    'Settings block: handler reads #setAuthPass2',
    /getElementById\('setAuthPass2'\)/.test(onSave),
  );
  check(
    'Settings block: changing compares both boxes before /auth/password',
    comparedBeforeEachFetch(onSave, '/auth/password', SETTINGS_MISMATCH_TEST, "'"),
  );
  check(
    'Settings block: first-time set compares both boxes before /auth/setup',
    comparedBeforeEachFetch(onSave, '/auth/setup', SETTINGS_MISMATCH_TEST, "'"),
  );
  check(
    'Settings block: a mismatch has its own message',
    countMatches(onSave, /app\.pw_mismatch/g) >= 2,
  );
  check(
    'Settings block: confirm box is emptied after saving',
    countMatches(onSave, /confirmEl\.value = ''/g) >= 2,
  );
}

const SCREEN_KEYS = [
  'setm.pass2',
  'setm.pass2_ph',
  'app.pw_mismatch',
  'cs.ac_new_pw2',
  'cs.ac_pw2',
  'cs.ac_pw2_ph',
  'cs.ac_pw_mismatch',
];

function checkTranslations() {
  for (const key of SCREEN_KEYS) {
    check(`i18n: ${key} exists in both vi.json and en.json`, !!viDict[key] && !!enDict[key]);
  }
  check(
    "i18n: Vietnamese confirm label starts with 'Nhập lại'",
    /^Nhập lại/.test(viDict['cs.ac_new_pw2'] || ''),
  );
  check(
    "i18n: Vietnamese mismatch text contains 'không khớp'",
    /không khớp/.test(viDict['cs.ac_pw_mismatch'] || ''),
  );
}

checkAccountPage();
checkSettingsBlock();
checkTranslations();

if (failures.length) {
  console.log(`\n${failures.length} check(s) failed`);
  process.exit(1);
}
console.log('\nall ok');
