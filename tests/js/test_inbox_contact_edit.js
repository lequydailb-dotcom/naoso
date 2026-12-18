// Phone and email of a customer chat on two lines of the Info panel, each edited in place.
//
//   node tests/js/test_inbox_contact_edit.js
const fs = require('fs');
const path = require('path');
const ROOT = path.join(__dirname, '..', '..');
const read = (f) => fs.readFileSync(path.join(ROOT, f), 'utf8');
const CV = read('dashboard/conversations.js');
const CSS = read('dashboard/inbox-v5.css');
const vi = JSON.parse(read('dashboard/i18n/vi.json'));
const en = JSON.parse(read('dashboard/i18n/en.json'));

let fails = 0;
function check(name, ok, extra) {
  console.log((ok ? 'ok   ' : 'FAIL ') + name + (!ok && extra ? '  [' + extra + ']' : ''));
  if (!ok) fails++;
}
const fn = (src, head) => {
  const i = src.indexOf(head);
  return i < 0 ? '' : src.slice(i, src.indexOf('\n\t}\n', i) + 4);
};
const line = fn(CV, '\tfunction contactLine(conv, field, current) {');
check(
  'two lines, phone then email, instead of one contact line',
  /contactLine\(conv, 'phone', phoneNo\) : ''\) \+\s*\(conv\.chat_type !== 'group' \|\| mail \? contactLine\(conv, 'email', mail\)/.test(
    CV,
  ) && !/ib\.i_no_contact/.test(CV),
);
check(
  'the phone keeps its icon, the email is marked with @',
  /field === 'phone' \? ic\('phone'\) : '<span class="ib-at" aria-hidden="true">@<\/span>'/.test(
    line,
  ),
);
check(
  'each line has its pencil, named for screen readers',
  /ib-ct-edit" title="' \+\s*esc\(caption\) \+\s*'" aria-label="' \+\s*esc\(caption\)/.test(line) &&
    /ic\('pencil'\)/.test(line),
);
check(
  'the pencil turns the value into a box right there (tel / email keyboards)',
  /class="ib-ct-in" type="' \+\s*\(field === 'phone' \? 'tel' : 'email'\)/.test(line),
);
const wire = fn(CV, '\tfunction wireContact(panel, conv, caret) {');
check(
  'Enter saves, Escape puts it back, leaving the box saves',
  /evt\.key === 'Enter' && !evt\.isComposing\) \{\s*evt\.preventDefault\(\);\s*saveContact\(conv\.id\);\s*\}/.test(
    wire,
  ) &&
    /evt\.key === 'Escape'\) \{\s*evt\.preventDefault\(\);\s*_ctEdit = null;\s*paintInfo\(\);\s*\}/.test(
      wire,
    ) &&
    /input\.onblur = /.test(wire),
);
const save = fn(CV, '\tasync function saveContact(convId) {');
check(
  'saving posts the one field to /contact',
  /'\/conversations\/' \+ convId \+ '\/contact', \{\s*method: 'POST',\s*body: fd\(\{ field: editing\.f, value:/.test(
    save,
  ),
);
check(
  'a refused value keeps the box open with what was typed',
  /editing\.busy = false;\s*toast\(err\.message\);/.test(save),
);
check(
  "what is typed survives the panel's redraws and is dropped when another chat opens",
  /_noteEdit = null;\s*_ctEdit = null;/.test(CV) &&
    /conv\.contact \|\| '',\s*conv\.email \|\| ''/.test(CV) &&
    /input\.value = _ctEdit\.text;/.test(wire),
);
check(
  'the @ mark and the box are styled',
  /\.ib-at \{/.test(CSS) && /\.ib-ct-in \{/.test(CSS) && /\.ib-ct-edit, \.ib-ct-ok \{/.test(CSS),
);
check(
  'every new label in both languages',
  [
    'ib.i_no_phone',
    'ib.i_no_email',
    'ib.i_phone_edit',
    'ib.i_email_edit',
    'ib.i_phone_ph',
    'ib.i_email_ph',
    'ib.t_phone',
    'ib.t_email',
  ].every((k) => vi[k] && en[k]),
);

console.log();
if (fails) {
  console.log('FAIL - test_inbox_contact_edit: ' + fails);
  process.exit(1);
}
console.log('OK - test_inbox_contact_edit: all pass');
