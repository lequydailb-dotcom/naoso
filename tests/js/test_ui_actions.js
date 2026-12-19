/* Rào kiểm lệnh ui_action phía trình duyệt (dashboard/ui-actions.js).
   Run: node tests/js/test_ui_actions.js

   Theo mục 6 của đặc tả Voice V1: phía thực hiện không tin hẳn vào server. Dù plugin đã lọc một
   lần, ở đây vẫn chặn lại trang lạ, đường dẫn tuyệt đối, `..`, scheme và mã việc lạ.

   Danh sách trang và nhóm còn phải trùng ở ba chỗ: RAIL_ITEMS / RAIL_GROUPS trong console.js,
   PAGES / GROUPS trong server/ui_targets.py (bảng chung của tool naota_ui và lối tắt giọng nói),
   và bảng của ui-actions.js. Lệch nhau thì "mở trang X" được đầu này nhận mà đầu kia từ chối. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const readRepo = (...parts) => fs.readFileSync(path.join(repoRoot, ...parts), 'utf8');

const UiActions = require(path.join(repoRoot, 'dashboard', 'ui-actions.js'));
const consoleSource = readRepo('dashboard', 'console.js');
const uiTargetsSource = readRepo('server', 'ui_targets.py');
const appSource = readRepo('dashboard', 'app.js');
const mainSource = readRepo('server', 'main.py');
const tasksSource = readRepo('dashboard', 'tasks.js');
const uiActionsSource = readRepo('dashboard', 'ui-actions.js');

let failedLabels = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failedLabels.push(label);
}

const judge = (action, target) => UiActions.validate({ action, target });
const sameList = (left, right) => JSON.stringify(left) === JSON.stringify(right);

// Từng lệnh đơn lẻ: [nhãn, action, target, có được cho qua không].
const verdictCases = [
  ['open_page kanban is allowed', 'open_page', 'kanban', true],
  ['open_page to an unknown page is blocked', 'open_page', 'admin', false],
  ['open_file with .. is blocked', 'open_file', '../x.md', false],
  ['open_file with a Windows absolute path is blocked', 'open_file', 'C:/x.md', false],
  ['open_file with a POSIX absolute path is blocked', 'open_file', '/etc/passwd', false],
  ['open_file with a scheme is blocked', 'open_file', 'file:///x', false],
  ['open_file with an empty target is blocked', 'open_file', '', false],
  ['open_task with a valid id is allowed', 'open_task', 't_2026-09-14_ab12', true],
  ['open_task id containing a space is blocked', 'open_task', 'a b', false],
  ['scroll to top is allowed', 'scroll', 'top', true],
  ['scroll left is blocked', 'scroll', 'left', false],
  ['unknown action is blocked', 'eval', 'x', false],
];
for (const [label, action, target, allowed] of verdictCases) {
  const accepted = judge(action, target).ok;
  check(label, allowed ? accepted : !accepted);
}

check(
  'relative open_file passes and \\ is turned into /',
  judge('open_file', 'Wiki\\a.md').target === 'Wiki/a.md',
);
check('a null frame is blocked without throwing', !UiActions.validate(null).ok);

// Câu báo lỗi giờ lấy từ từ điển (ui.err_*). Chạy ngoài trình duyệt, hàm rào đọc vi.json và điền
// chỗ {ten}, nên model vẫn nhận nguyên câu như trước chứ không phải mã khoá trần.
check(
  'validation errors are readable text with placeholders filled',
  judge('eval', 'x').error === 'action không hỗ trợ: eval' &&
    judge('scroll', 'left').error.indexOf('chat_bottom') > 0,
);

// Danh sách trang phải trùng ở cả ba nơi.
const railItemsBlock = consoleSource.match(/const RAIL_ITEMS = \[\s*([\s\S]*?)\]\.map/);
const railPages = railItemsBlock
  ? railItemsBlock[1].match(/['"]([a-z]+)['"]/g).map((quoted) => quoted.replace(/['"]/g, ''))
  : [];
check('ui-actions PAGES equals console.js RAIL_ITEMS', sameList(railPages, UiActions.PAGES));
const serverPagesBlock = uiTargetsSource.match(/PAGES = \(([\s\S]*?)\)/);
const serverPages = serverPagesBlock
  ? serverPagesBlock[1].match(/"([a-z]+)"/g).map((quoted) => quoted.replace(/"/g, ''))
  : [];
check('ui_targets.py PAGES equals RAIL_ITEMS', sameList(railPages, serverPages));

// Nhóm trên thanh bên: mở một NHÓM là việc khác với mở một TRANG.
check('open_group on a real group is allowed', judge('open_group', 'nang_luc').ok);
check('open_group on an unknown group is blocked', !judge('open_group', 'admin').ok);
// Nhóm Code đã rời thanh bên (Terminal chuyển sang Nâng cao), nên "code" cũ dẫn tới nang_cao.
const legacyCodeGroup = judge('open_group', 'code');
check(
  "open_group 'code' (a removed group) opens Advanced",
  legacyCodeGroup.ok &&
    legacyCodeGroup.target === 'nang_cao' &&
    UiActions.GROUPS.indexOf('code') < 0,
);
check(
  'sidebar open and close are allowed',
  judge('sidebar', 'open').ok && judge('sidebar', 'close').ok,
);
check('sidebar with an unknown target is blocked', !judge('sidebar', 'half').ok);

// Danh sách nhóm cũng phải trùng ở ba nơi, giống PAGES.
const railGroupsBlock = consoleSource.match(/const RAIL_GROUPS = \[([\s\S]*?)\n\t\];/);
const railGroups = railGroupsBlock
  ? (railGroupsBlock[1].match(/id: ['"]([a-z_]+)['"]/g) || []).map((entry) =>
      entry.replace(/id: ['"]|['"]/g, ''),
    )
  : [];
check('ui-actions GROUPS equals console.js RAIL_GROUPS', sameList(railGroups, UiActions.GROUPS));
const serverGroupsBlock = uiTargetsSource.match(/GROUPS = \(([\s\S]*?)\)/);
const serverGroups = serverGroupsBlock
  ? serverGroupsBlock[1].match(/"([a-z_]+)"/g).map((quoted) => quoted.replace(/"/g, ''))
  : [];
check('ui_targets.py GROUPS equals RAIL_GROUPS', sameList(railGroups, serverGroups));

// Mở trang bằng giọng nói phải bung cả nhóm chứa trang đó. NaotaNav.go đi qua store Alpine
// (store.go mới có dòng `this.openGroup = gl`); gọi thẳng navigateTo thì thanh bên vẫn gập.
check(
  'NaotaNav.go goes through the Alpine store so the group expands',
  /go\((\w+)\) \{\s*const \w+ = _navStore\(\);/.test(consoleSource),
);
check(
  'console.js exposes NaotaNav.openGroup and setCollapsed',
  /openGroup\(groupId\)/.test(consoleSource) && /setCollapsed\(\w+\) \{/.test(consoleSource),
);

// Phần nối dây: app.js chuyển frame ui_action cho NaotaUiActions; tasks.js đưa ra NaotaTasks.show
// (việc Kanban nằm ở trang Nhiệm vụ); server có nhánh ui_result.
check(
  'app.js handles the ui_action frame',
  /pkt\.type === 'ui_action'/.test(appSource) && /NaotaUiActions\.handle\(/.test(appSource),
);
check(
  'tasks.js exposes NaotaTasks.show and ready',
  /window\.NaotaTasks = \{[^}]*show: showJob,\s*ready:/.test(tasksSource),
);
check(
  'open_task opens the Tasks page and then calls NaotaTasks.show',
  /go\('tasks'\)/.test(uiActionsSource) &&
    /await board\.show\(id\)/.test(uiActionsSource),
);
check('main.py has a ui_result branch', /action == "ui_result"/.test(mainSource));

if (failedLabels.length) {
  console.log('\nFAIL:', failedLabels.length, failedLabels);
  process.exit(1);
}
console.log('\nOK - ui-actions');
