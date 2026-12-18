//: Full stays the default level for background work,
// but the Add-work form says in one line what the picked level may do, and naota_schedule tells the model to say it.
//
//     node tests/js/test_level_note_0275.js
'use strict';
const fs = require('fs');
const path = require('path');
const root = path.join(__dirname, '..', '..');
// the forms moved to the Tasks page (dashboard/tasks.js): the loop edit form and the reminder options.
const cs = fs.readFileSync(path.join(root, 'dashboard', 'tasks.js'), 'utf8');
const plug = fs.readFileSync(
  path.join(root, 'system', 'plugins', 'naota-schedule', 'plugin.py'),
  'utf8',
);
const vi = JSON.parse(fs.readFileSync(path.join(root, 'dashboard', 'i18n', 'vi.json'), 'utf8'));
const en = JSON.parse(fs.readFileSync(path.join(root, 'dashboard', 'i18n', 'en.json'), 'utf8'));
let fails = 0;
function check(name, cond) {
  console.log((cond ? 'ok   ' : 'FAIL ') + name);
  if (!cond) fails++;
}

check(
  'defaults stay Full for loops and task reminders',
  /lmode: loop\.mode \|\| 'full'/.test(cs) &&
    /const lv = file\.mq \|\| 'full';/.test(cs) &&
    /muc_quyen: file\.mq \|\| 'full'/.test(cs) &&
    /_LOOP_MODE_MAC_DINH = "full"/.test(plug),
);
check('a note sits under both level rows', (cs.match(/class="nv-hint/g) || []).length === 2);
check(
  'the note follows the picked level in both forms',
  /phrase\(LEVEL_NOTES\[file\.lmode\] \|\| LEVEL_NOTES\.full\)/.test(cs) &&
    /phrase\(LEVEL_NOTES\[lv\]\)/.test(cs) &&
    /LEVEL_NOTES = \{\s*suggest: 'cs\.si_level_note_suggest',\s*auto: 'cs\.si_level_note_auto',\s*full: 'cs\.si_level_note_full',\s*\}/.test(
      cs,
    ),
);
const keys = ['cs.si_level_note_full', 'cs.si_level_note_auto', 'cs.si_level_note_suggest'];
check(
  'notes in vi and en, one short line each (no (i) needed)',
  keys.every((k) => vi[k] && en[k] && vi[k].length <= 100 && en[k].length <= 100),
);
check(
  'the Full note says it edits files and acts outside without asking',
  /sửa file/.test(vi['cs.si_level_note_full']) && /không hỏi lại/.test(vi['cs.si_level_note_full']),
);
check(
  'naota_schedule asks the model to explain a Full job in plain words, for loops and reminders',
  /FULL_LEVEL_NOTE if mode == "full"/.test(plug) && /FULL_LEVEL_NOTE if mq == "full"/.test(plug),
);
check(
  'no em or en dash',
  [cs, plug].every(
    (t) => t.indexOf(String.fromCharCode(0x2014)) < 0 && t.indexOf(String.fromCharCode(0x2013)) < 0,
  ),
);
process.exit(fails ? 1 : 0);
