/* review pass after the Tasks page phases. What the old Kanban and Scheduled pages had and the Tasks page
   lacked comes back, and the old renderers leave console.js.

       node tests/js/test_tasks_review_0426.js */
'use strict';
const fs = require('fs');
const path = require('path');
const ROOT = path.join(__dirname, '..', '..');
const read = (f) => fs.readFileSync(path.join(ROOT, f), 'utf8');
const js = read('dashboard/tasks.js');
const cons = read('dashboard/console.js');
const uia = read('dashboard/ui-actions.js');
const css = read('dashboard/tasks.css');
const vi = JSON.parse(read('dashboard/i18n/vi.json'));
const en = JSON.parse(read('dashboard/i18n/en.json'));

let fails = 0;
function check(name, ok) {
  console.log((ok ? 'ok   ' : 'FAIL ') + name);
  if (!ok) fails++;
}

// ---- loops: Edit opens a form with the loop's own fields and saves through POST /loops
check(
  'loops get Edit in the menu',
  /\|\| sources === 'loop'\)\s*out\.push\(\['edit', 'pencil', 'nv\.a\.edit'\]\)/.test(js),
);
check(
  "the form starts from the loop's name, body, level and interval",
  /state\.form = \{\s*loop: entry\.ref,\s*name: loop\.name \|\| entry\.ref,\s*text: loop\.body \|\| '',\s*lmode: loop\.mode \|\| 'full',\s*iv: String\(loop\.interval_min \|\| 60\),\s*\}/.test(
    js,
  ),
);
check(
  'the form has name, body, level and interval fields',
  js.includes('id="nvLn"') &&
    js.includes("seg('lmode'") &&
    js.includes('id="nvIv" type="number" min="5"'),
);
check(
  'save posts the loop by its slug with mode and an interval of at least 5',
  /sendForm\('\/loops', \{\s*brain: b,\s*slug: file\.loop,[\s\S]{0,120}mode: file\.lmode \|\| 'full',\s*interval_min: String\(Math\.max\(5, Number\(file\.iv\) \|\| 60\)\)/.test(
    js,
  ),
);
check(
  'typed name and interval survive a re-render',
  /state\.form\.name = grp\('#nvLn'\)\.value/.test(js) &&
    /state\.form\.iv = grp\('#nvIv'\)\.value/.test(js),
);

// ---- reminder options
check(
  'options only when it will be a reminder',
  /if \(file\.script \|\| \(!file\.edit && !file\.date && !file\.rule && file\.mode !== 'remind'\)\)\s*return '';/.test(
    js,
  ),
);
check(
  'create sends level, call, read aloud and remember last',
  /makeReminder\(textValue, file\.mode, file\.date, file\.time, file\.rule, \{\s*muc_quyen: file\.mq \|\| 'full',\s*call: !!file\.call,\s*speak: !!file\.speak,\s*remember_last: file\.mode === 'do' && !!file\.last,\s*\}\)/.test(
    js,
  ),
);
check(
  'createReminder merges the options before the schedule',
  /opts \|\| \{\},\s*reminderSchedule\(rule/.test(js),
);
check(
  'edit loads the stored options',
  /mq: raw\.muc_quyen \|\| 'full',\s*call: raw\.call \? '1' : '',\s*speak: raw\.speak \? '1' : '',\s*last: raw\.remember_last \? '1' : '',/.test(
    js,
  ),
);

// ---- Naota shows a job on screen
check(
  'tasks.js exports show() and ready()',
  /window\.NaotaTasks = \{\s*mount: mountPage,\s*unmount: unmountPage,\s*show: showJob,\s*ready:/.test(js),
);
check(
  'open_task goes to the Tasks page and waits for its data',
  /NaotaNav\.go\("tasks"\)/.test(uia) && /nv\.ready\(\)/.test(uia),
);
check(
  'a job that is not there says so',
  /tw\("ui\.err_task_missing"\)/.test(uia) &&
    vi['ui.err_task_missing'] &&
    en['ui.err_task_missing'],
);

// ---- what the old pages also had
check(
  "a job queued now keeps 'review the result when done', explanation behind (i)",
  /needs_approval: file\.appr \? '1' : '0'/.test(js) &&
    /J\.body\(escapeHtml\(phrase\('kanban\.need_approve_info'\)\)\)/.test(js),
);
check(
  'details show the level a reminder or loop runs at',
  /pairHtml\(\s*phrase\('nv\.lp\.mode'\),\s*\[\s*`<span class="nv-lvl/.test(js),
);
check(
  'editing a script job sends no type or options',
  /const fields = file\.script\s*\? \{ id: file\.edit, brain: b, text: textValue \}\s*:/.test(js),
);
check(
  'no report channel: the Naota tab says results reach no one, with a way to Channels',
  /const nt = state\.notify \|\| \{\},\s*bad = nt\.ok === false/.test(js) &&
    /case 'gochan':/.test(js) &&
    /state\.notify = \(res\[2\] && res\[2\]\.notify\)/.test(js),
);

// ---- granting real actions asks first
check(
  'grant asks before acting',
  /case 'grant':\s*if \(!window\.confirm\(phrase\('kanban\.confirm_grant'\)\)\) return;/.test(js) &&
    vi['kanban.confirm_grant'],
);

// ---- the form's buttons stay in reach
check(
  'Cancel and Save stick to the bottom of the form',
  /\.nv-modal \.nv-acts\.end \{ position: sticky; bottom: -18px;/.test(css),
);

// ---- old renderers are gone
check(
  'renderKanban and renderSelfImprove left console.js',
  !/function renderKanban|function renderSelfImprove|NaotaKanbanShow/.test(cons + uia),
);
check(
  'old ids still open the Tasks page',
  /kanban: ['"]tasks['"],\s*selfimprove: ['"]tasks['"]/.test(cons),
);

const keys = [
  'nv.lp.edit',
  'nv.lp.name',
  'nv.lp.body',
  'nv.lp.mode',
  'nv.lp.m_suggest',
  'nv.lp.m_auto',
  'nv.lp.m_full',
  'nv.lp.every',
  'nv.f.call',
  'nv.f.speak',
  'nv.f.last',
  'nv.nochan.head',
  'nv.nochan.body',
  'nv.chanerr.head',
  'nv.nochan.go',
  'cs.si_level_note_full',
  'cs.si_level_note_auto',
  'cs.si_level_note_suggest',
];
check(
  'strings in both languages',
  keys.every((k) => vi[k] && en[k]),
);
check(
  'no long dashes in them',
  keys.every((k) => !/[–—]/.test(vi[k] + en[k])),
);

if (fails) {
  console.log(`\n${fails} FAILED`);
  process.exit(1);
}
console.log('\nPASS');
