/*
 * The "Add link" form in the document drawer (project, case, assistant) always reports the result.
 *
 *   node tests/js/test_them_link_bao_ro.js
 *
 * The server side always worked. What failed were three SILENT exits in attachLink:
 *   - an empty URL box hit `if (!u) return;` and said nothing;
 *   - a link already in the list came back ok with the old id, the box was cleared and the list
 *     did not change, so the click looked ignored;
 *   - a pasted link without https:// (copied as "docs.google.com/...") was refused by an alert.
 * Now each case shows a line inside the form, a duplicate row flashes, and a missing scheme is
 * added automatically.
 */
const fs = require('fs');
const path = require('path');

const DASHBOARD = path.join(__dirname, '..', '..', 'dashboard');
const readDashboard = (...parts) => fs.readFileSync(path.join(DASHBOARD, ...parts), 'utf8');
const sessionsUi = readDashboard('sessions-ui.js');
const styles = readDashboard('style.css');
const dictionaries = {
  vi: JSON.parse(readDashboard('i18n', 'vi.json')),
  en: JSON.parse(readDashboard('i18n', 'en.json')),
};

const failures = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : `  [${detail}]`;
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}${note}`);
  if (!passed) failures.push(label);
}

// The body of a tab-indented (async) function in sessions-ui.js, or '' when it is missing.
function functionBody(name) {
  const found = sessionsUi.match(new RegExp('(async )?function ' + name + '\\([\\s\\S]*?\\n\\t\\}'));
  return found ? found[0] : '';
}
const addLink = functionBody('attachLink');

// Part 1: no silent exit is left.
check('attachLink has a body', addLink.length > 0);
check(
  'an empty box no longer returns silently',
  !/if \(!address\) return;/.test(addLink),
  addLink.slice(0, 160),
);
check(
  'an empty box is reported in the form',
  /if \(!address\) \{\s*showLinkFormMessage\(phrase\('proj\.link_need_url'\), true\)/.test(addLink),
);
const duplicateAt = addLink.indexOf('proj.link_dup');
check(
  'a duplicate is caught BEFORE the server is called',
  duplicateAt > 0 && duplicateAt < addLink.indexOf('postAsset('),
);
check('a duplicate makes the existing row flash', /flashRow\(existing\.id\)/.test(addLink));
check(
  'a server error is shown in the form instead of an alert',
  !/alert\(/.test(addLink) && /showLinkFormMessage\(`\$\{phrase\('proj\.err_add_link'\)\}/.test(addLink),
);
check(
  'a successful add is reported as well',
  /showLinkFormMessage\(phrase\('proj\.link_added'\), false\)/.test(addLink),
);
check(
  'the form has a slot for the status line',
  sessionsUi.includes('\'<div class="pd-fmsg" role="status" hidden></div>\''),
);
check(
  'typing again clears the previous status line',
  /field\.oninput = \(\) => showLinkFormMessage\(''\);/.test(sessionsUi),
);

// Part 2: a missing https:// is added; odd schemes pass through for the server to refuse.
const normalizeUrl = new Function(functionBody('withScheme') + '\nreturn withScheme;')();
const urlCases = {
  'docs.google.com/spreadsheets/d/x/edit': 'https://docs.google.com/spreadsheets/d/x/edit',
  'https://a.com/x': 'https://a.com/x',
  'http://a.com': 'http://a.com',
  'example.com:8080/x': 'https://example.com:8080/x',
  'javascript:alert(1)': 'javascript:alert(1)',
  'file:///etc/passwd': 'file:///etc/passwd',
  'chỉ là chữ': 'chỉ là chữ',
};
for (const [typed, expected] of Object.entries(urlCases)) {
  const actual = normalizeUrl(typed);
  check(`withScheme(${typed})`, actual === expected, actual);
}

// Part 3: dictionary entries and styles.
for (const key of ['proj.link_need_url', 'proj.link_dup', 'proj.link_added']) {
  for (const [lang, words] of Object.entries(dictionaries)) {
    check(`${lang} has ${key}`, typeof words[key] === 'string' && words[key].length > 0);
  }
}
check(
  'link_dup leaves room for the link name',
  dictionaries.vi['proj.link_dup'].includes('{ten}') &&
    dictionaries.en['proj.link_dup'].includes('{ten}'),
);
check('the status line is styled', /\.pd-fmsg \{/.test(styles) && /\.pd-fmsg\.loi \{/.test(styles));
check(
  'the flashing row is styled',
  /\.pd-row\.nhay \{ animation: pdNhay/.test(styles) && /@keyframes pdNhay/.test(styles),
);

if (failures.length) {
  console.log(`\n${failures.length} FAIL`);
  process.exit(1);
}
console.log('\nOK');
