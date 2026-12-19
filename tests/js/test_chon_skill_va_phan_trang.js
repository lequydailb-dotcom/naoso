/* The skill picker on the Agent edit screen, plus paging for the log panels.

       node tests/js/test_chon_skill_va_phan_trang.js

   Two small features share one file because they share one lesson: never grow a second copy
   of something that already exists.

   The skill picker hides a trap that only real use reveals, and it loses data silently. The
   picker has a filter; if saving reads the ticks back from the DOM, every skill filtered out of
   view loses its tick. Someone searches "email", ticks one skill, presses Save, and the 54 skills
   assigned earlier are gone with no message at all. So the selection lives in a Set and the
   DOM only mirrors it.

   The paging half guards against copied blocks. Paging used to exist only on the Recurring
   jobs page, written straight into its render function. Copying it out twice more would give
   three versions that drift apart at the very first edit. */
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const readDashboard = (name) => fs.readFileSync(path.join(dashboardDir, name), 'utf8');
const studioJs = readDashboard('studio.js');
const consoleJs = readDashboard('console.js');
const styleCss = readDashboard('style.css');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}
const has = (source, needle) => source.indexOf(needle) !== -1;

// ---------------------------------------------------------------------------------------------
// A. Skill picker
// ---------------------------------------------------------------------------------------------
check(
  'the picker has its own render function',
  /function drawSkillPicker\(box, skills, chosen\)/.test(studioJs),
);
const PICKER_CONTROLS = [
  ['the Agent form has a skill search box', 'id="spSearch"'],
  ['a counter shows how many are picked', 'id="spCount"'],
  ['a button clears every pick', 'id="spClear"'],
];
for (const [label, marker] of PICKER_CONTROLS) check(label, has(studioJs, marker));

// Groups come from the existing `group` field, the one the Skills page uses, so there is no
// second way of classifying the same skill that could disagree with the first.
check(
  'skills are grouped by their existing group field',
  /const groupName = \(skill\) => skill\.group \|\| 'Chung';/.test(studioJs) &&
    /const group = groupName\(skill\);/.test(studioJs),
);
check(
  "search ignores accents ('viet email' finds 'Viết email')",
  /function foldAccents\(text\)/.test(studioJs),
);
check(
  'search covers name, slug, group and description',
  /foldAccents\(\s*`\$\{skill\.name\} \$\{skill\.slug\} \$\{skill\.group \|\| ''\} \$\{skill\.description \|\| ''\}`,?\s*\)/.test(
    studioJs,
  ),
);

// The lost-tick trap.
check(
  'CANARY: the selection is held in a Set, not read from the DOM',
  /const chosen = new Set\(agent \? agent\.skills \|\| \[\] : \[\]\);/.test(studioJs),
);
check(
  'CANARY: saving reads the Set (not querySelectorAll input:checked)',
  /skills: \[\.\.\.chosen\]\.join\(','\),/.test(studioJs),
);
check(
  'CANARY: no path left that reads ticks from the DOM on save',
  !has(studioJs, '#skillPick input:checked'),
);

// How groups open and close.
check(
  'while searching, matching groups open on their own',
  /const open = searching \|\| openGroups\.has\(group\);/.test(studioJs) &&
    /groupBlock\(group, groups\.get\(group\), !!words\)/.test(studioJs),
);
check(
  'groups holding a ticked skill start open when the form loads',
  /new Set\(skills\.filter\(\(skill\) => chosen\.has\(skill\.slug\)\)\.map\(groupName\)\)/.test(
    studioJs,
  ),
);
check(
  'there is CSS for the skill groups',
  /\.sp-g-head \{/.test(styleCss) && /\.sp-groups \{/.test(styleCss),
);
check(
  'the skill list has a height cap (55+ skills do not push Save off the screen)',
  /\.sp-groups \{[^}]*max-height:/.test(styleCss),
);

// ---------------------------------------------------------------------------------------------
// B. Paging
// ---------------------------------------------------------------------------------------------
check(
  'one shared paging helper exists',
  /function pager\(box, \w+, perPage, renderPage, \w+(, opts)?\)/.test(consoleJs),
);
check('the pager bar CSS lives in one place', /\.nt-pager \{/.test(styleCss));

// Every user goes through the helper; none draws its own Prev/Next buttons.
// Count real code only (comments stripped): the definition, the calls in console.js, and the other
// pages that reach it as window.NaotaPager.
const stripLineComments = (source) => source.replace(/^\s*\/\/.*$/gm, '');
const pagerCalls =
  (stripLineComments(consoleJs).match(/\bpager\(/g) || []).length +
  fs
    .readdirSync(dashboardDir)
    .filter((name) => name.endsWith('.js') && name !== 'console.js')
    .reduce(
      (count, name) =>
        count + (stripLineComments(readDashboard(name)).match(/NaotaPager\(/g) || []).length,
      0,
    );
check(
  'used in at least 4 places (loops, learning log, learning commits, recent runs table)',
  pagerCalls >= 4,
);
check(
  'CANARY: the old paging block of the Recurring jobs page is gone, no second copy',
  !has(consoleJs, 'lpLogPrev') && !has(consoleJs, 'lp-pager'),
);

// Paging is pointless if the source still stops at 10 entries.
check(
  'CANARY: the learning log loads far deeper (no more limit=10)',
  /\/learn\/log\?brain=\$\{encodeURIComponent\(fbrain\(\)\)\}&limit=200/.test(consoleJs),
);
check(
  'CANARY: learning commits load deeper (no more limit=12)',
  /\/learn\/review\?brain=\$\{encodeURIComponent\(fbrain\(\)\)\}&limit=60/.test(consoleJs),
);
// The "recent runs" table went away with the Savings page: it listed task_id, execution_path
// and estimate drift, which is operator talk, not what someone paying for tokens needs. The
// guard against hard row cuts stays for the remaining tables.
check(
  'CANARY: no table hard-cuts at 60 rows and drops the rest',
  !has(consoleJs, 'tasks.slice(0, 60)'),
);
check(
  'CANARY: the Savings page merged into Usage, no diagnostic table left',
  !has(consoleJs, 'id="rtTasks"') && !has(consoleJs, 'renderRuntime'),
);

// --- run the real helper to be sure it pages correctly ---------------------------------------
// The pager text now comes from the i18n dictionary through window.t("cs.pager_*"). The stub
// below looks keys up in the real vi.json (filling {name} slots) instead of echoing the key, so
// the checks still prove both halves: the helper asks for the right key and the key holds the
// right Vietnamese sentence.
const viStrings = JSON.parse(readDashboard(path.join('i18n', 'vi.json')));
global.window = {
  t(key, values) {
    const template = String(viStrings[key] == null ? key : viStrings[key]);
    return template.replace(/\{(\w+)\}/g, (slot, name) =>
      values && values[name] != null ? String(values[name]) : slot,
    );
  },
};

const pagerStart = consoleJs.slice(consoleJs.indexOf('function pager(box, '));
const pagerText = pagerStart.slice(0, pagerStart.indexOf('\n\t}\n') + 4);
const pager = new Function('return ' + pagerText.trim())();

// A button only "exists" when the HTML just drawn contains its data-pg attribute. The same
// object is handed back for the same selector so the helper's onclick stays reachable.
const box = { innerHTML: '' };
function watchButtons() {
  const buttons = {};
  box.querySelector = (selector) =>
    has(box.innerHTML, selector.replace(/[[\]]/g, ''))
      ? (buttons[selector] = buttons[selector] || {})
      : null;
  return buttons;
}
const asItalics = (pageItems) => pageItems.map((item) => `<i>${item}</i>`).join('');
const startsWith = (prefix) => box.innerHTML.indexOf(prefix) === 0;
function drawList(items, perPage) {
  const buttons = watchButtons();
  pager(box, items, perPage, asItalics, '<em>trống</em>');
  return buttons;
}

drawList([], 3);
check('an empty list shows the empty text and no buttons', box.innerHTML === '<em>trống</em>');
drawList([1, 2], 3);
check('a single page draws no pager bar', !has(box.innerHTML, 'nt-pager'));
const buttons = drawList([1, 2, 3, 4, 5], 2);
const NEXT = '[data-pg="next"]';
const PREV = '[data-pg="prev"]';
check(
  'with several pages the first shows only its own items',
  startsWith('<i>1</i><i>2</i>') && !has(box.innerHTML, '<i>3</i>'),
);
check('the bar shows the total item count', /Trang 1\/3 · 5 mục/.test(box.innerHTML));
check('on the first page Prev is disabled', /data-pg="prev" disabled/.test(box.innerHTML));
buttons[NEXT].onclick();
check('Next moves to the following page', startsWith('<i>3</i><i>4</i>'));
buttons[NEXT].onclick();
check('the last page holds only the remainder', startsWith('<i>5</i>'));
check('on the last page Next is disabled', /data-pg="next" disabled/.test(box.innerHTML));
buttons[PREV].onclick();
check('Prev goes back one page', startsWith('<i>3</i><i>4</i>'));

// --- remembered page: the Skills page redraws after a toggle without jumping back to page 1 --
let reportedPage = -1;
const rememberPage = (page) => {
  reportedPage = page;
};
const memoryButtons = watchButtons();
pager(box, [1, 2, 3, 4, 5], 2, asItalics, '', { page: 1, onPage: rememberPage });
check('it opens straight on the requested page', startsWith('<i>3</i><i>4</i>'));
check('it reports the page being viewed', reportedPage === 1);
memoryButtons[NEXT].onclick();
check('turning the page reports the new one', reportedPage === 2 && startsWith('<i>5</i>'));
pager(box, [1, 2, 3], 2, asItalics, '', { page: 9, onPage: rememberPage });
check(
  'a remembered page past the end (the list just got shorter) falls back to the last page',
  startsWith('<i>3</i>') && reportedPage === 1,
);

if (failed.length) {
  console.log(
    '\nFAIL - test_chon_skill_va_phan_trang: ' + failed.length + ' lỗi: ' + failed.join(', '),
  );
  process.exit(1);
}
console.log('\nOK - test_chon_skill_va_phan_trang: tất cả pass');
