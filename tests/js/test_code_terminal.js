/* Terminal page: where it sits on the rail, how it loads, and the spots that break easily.

       node tests/js/test_code_terminal.js

   CI has node but no browser, so this file pins the CONTRACT that can be read from source. A new
   page needs every one of its declarations in console.js (icon, rail entry, group, title,
   route table, render function), and each missing piece fails in its own silent way: no rail
   entry means no way in, no VIEW_META means a blank page title, no renderPage case means the
   "under construction" placeholder.

   Four more things are guarded because users would be angry, not because code would be ugly:
     - Terminal must not be filed under "Brain": an earlier layout did that and it was called
       out immediately, since it is not a Second Brain feature;
     - convertEol must be on in pipe mode, or Windows output drifts into a staircase;
     - xterm.js (285KB) must NOT be in index.html: it loads lazily, otherwise every dashboard
       visit pays for it although nine out of ten never open the terminal;
     - leaving the page cleans up the WebSocket and ResizeObserver but must NOT close the shell,
       or an `npm install` dies the moment someone clicks to another page. */
const fs = require('fs');
const path = require('path');

const REPO = path.join(__dirname, '..', '..');
const readDashboard = (name) => fs.readFileSync(path.join(REPO, 'dashboard', name), 'utf8');
// Rail and page labels come from the i18n dictionary, not from strings in console.js.
const VI_JSON = JSON.parse(readDashboard('i18n/vi.json'));
const CON = readDashboard('console.js');
const CODE = readDashboard('code-term.js');
const HTML = readDashboard('index.html');
const CSS = readDashboard('console.css');

const failures = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failures.push(label);
}
// One check per row: [label, predicate].
function runRows(rows) {
  for (const [label, predicate] of rows) check(label, predicate());
}

// Comments are stripped before searching: these files mention "terminal" while explaining
// things (for example signing in to `agy` from the machine's terminal), and matching those
// explanations would be a false hit.
function withoutComments(source) {
  const noBlocks = source.replace(/\/\*[\s\S]*?\*\//g, '');
  return noBlocks.replace(/(^|[^:])\/\/.*$/gm, '$1');
}
const CON_CODE = withoutComments(CON);
const CODE_CODE = withoutComments(CODE);

// The ids listed in a rail group, found by the group's dictionary KEY (labels are getters).
const advancedGroup = /nav\.group\.nang_cao['"]\)[\s\S]{0,140}?ids:\s*\[([^\]]*)\]/.exec(CON_CODE);
const brainGroup = /nav\.group\.bo_nao['"]\)[\s\S]{0,140}?ids:\s*\[([^\]]*)\]/.exec(CON_CODE);

// ---- 1. Terminal lives in the folded Advanced group ------------------------------------
// The separate "Code" group is gone; Terminal is a rarely used page.
runRows([
  [
    'Terminal is an item of the Advanced group',
    () => !!advancedGroup && /['"]terminal['"]/.test(advancedGroup[1]),
  ],
  [
    'the Code group is gone from the rail, its key and its icon',
    () =>
      !/nav\.group\.code/.test(CON_CODE) &&
      !/GICON\.code\b/.test(CON_CODE) &&
      !VI_JSON['nav.group.code'],
  ],
  // The old layout made "Code" an item of the Brain group, and that was rejected right away.
  [
    'CANARY: nhóm Bộ não KHÔNG chứa Code/Terminal',
    () => !!brainGroup && !/['"](code|terminal)['"]/.test(brainGroup[1]),
  ],
  ["VIEW_ICON có mục 'terminal'", () => /\bterminal:\s*['"]terminal['"]/.test(CON_CODE)],
  // RAIL_ITEMS is a list of ids now; labels come from dashboard/i18n/*.json via t().
  ['RAIL_ITEMS có mục Terminal', () => /['"]terminal['"]/.test(CON_CODE)],
  ['và nhãn Terminal có trong từ điển', () => !!VI_JSON['page.terminal.label']],
  [
    'VIEW_META có tiêu đề + phụ đề cho trang Terminal',
    () => !!VI_JSON['page.terminal.label'] && !!VI_JSON['page.terminal.sub'],
  ],
  [
    'renderPage định tuyến mọi trang thuộc nhóm Code',
    () =>
      /CODE_PAGES\.includes\((\w+)\)\)\s*return renderCode\((\w+), \1\)/.test(CON_CODE) &&
      /const CODE_PAGES = \[[^\]]*['"]terminal['"]/.test(CON_CODE),
  ],
  [
    'có hàm renderCode uỷ quyền cho code-term.js',
    () => /function renderCode\(\w+, \w+\)/.test(CON_CODE) && /window\.NaotaCode/.test(CON_CODE),
  ],
]);

// ---- 2. Lazy loading: xterm stays out of the startup path ------------------------------
// HTML comments are removed first: the line that loads code-term.js carries a note saying
// xterm.js loads lazily, and that note must not count as loading it.
const htmlWithoutComments = HTML.replace(/<!--[\s\S]*?-->/g, '');
const vendoredXterm = ['xterm-5.5.0.min.js', 'xterm-5.5.0.css', 'xterm-addon-fit-0.10.0.min.js'];
runRows([
  ['index.html nạp code-term.js (phần khung, nhẹ)', () => /\/static\/code-term\.js/.test(HTML)],
  [
    'code-term.js nạp TRƯỚC console.js (renderCode cần uỷ quyền được)',
    () => HTML.indexOf('/static/code-term.js') < HTML.indexOf('/static/console.js'),
  ],
  [
    'CANARY: index.html KHÔNG nạp sẵn xterm (285KB phải nạp lười)',
    () => !/xterm/i.test(htmlWithoutComments),
  ],
  [
    'code-term.js tự chèn thẻ script xterm khi mở tab lần đầu',
    () =>
      /vendor\/xterm-5\.5\.0\.min\.js/.test(CODE_CODE) &&
      /createElement\('script'\)/.test(CODE_CODE),
  ],
  [
    'nạp xong thì nhớ lại, lần sau không tải nữa',
    () => /if \(window\.Terminal && window\.FitAddon\) return Promise\.resolve\(\)/.test(CODE_CODE),
  ],
  [
    'file xterm đã vendor sẵn trong repo (app không gọi mạng lúc chạy)',
    () =>
      vendoredXterm.every((name) => fs.existsSync(path.join(REPO, 'dashboard', 'vendor', name))),
  ],
]);

// ---- 3. Leaving the page: drop the sockets, keep the shells ----------------------------
const renderCodeBody = CON_CODE.slice(
  CON_CODE.indexOf('function renderCode'),
  CON_CODE.indexOf('function renderChatbots'),
);
// The cleanup object appears more than once ("stop: function" also shows up as a temporary
// while the terminal is drawn); the LAST one is the real teardown, hence lastIndexOf.
const finalTeardown = CODE_CODE.slice(CODE_CODE.lastIndexOf('stop: function'));
runRows([
  [
    'rời trang Code có gọi dọn (NaotaCode.roi)',
    () => /_pageLeave = \(\) =>/.test(renderCodeBody) && /NaotaCode\.roi\(\)/.test(renderCodeBody),
  ],
  [
    'rời trang Code gỡ lại lớp .cview-flush (cloneNode giữ class -> trang sau mất padding)',
    () => /classList\.remove\(['"]cview-flush['"]\)/.test(renderCodeBody),
  ],
  [
    'huy() đóng WebSocket của MỌI tab và ngắt ResizeObserver',
    () =>
      /stop: function[\s\S]{0,400}dropSocket\(tab\)/.test(CODE_CODE) &&
      /observer\.disconnect\(\)/.test(CODE_CODE),
  ],
  // Handlers come off BEFORE close; otherwise onclose (the reconnect routine) still fires and
  // opens a second socket, and two shells write to one screen.
  [
    'ngatWs() gỡ handler rồi mới đóng (chống hai socket cùng chạy)',
    () =>
      /function dropSocket\(tab\)[\s\S]{0,260}socket\.onclose = socket\.onmessage = socket\.onerror = null[\s\S]{0,160}socket\.close\(\)/.test(
        CODE_CODE,
      ),
  ],
  [
    'huy() gỡ luôn listener đổi tông (không thì mỗi lần vào tab lại chồng một cái)',
    () => /removeEventListener\('naota-theme-change'/.test(CODE_CODE),
  ],
  [
    'CANARY: rời trang KHÔNG gọi /terminal/close (shell mọi tab phải chạy tiếp)',
    () => !/\/terminal\/close/.test(finalTeardown),
  ],
  [
    "nút 'Khởi động lại' (termNew) đóng hẳn phiên của tab đang xem",
    () =>
      /termNew[\s\S]{0,700}closeServerSession\(previous\)/.test(CODE_CODE) &&
      /function closeServerSession\(sessionId\)[\s\S]{0,200}\/terminal\/close/.test(CODE_CODE),
  ],
  [
    'mất kết nối thì tự nối lại (shell vẫn sống ở server)',
    () => /onclose[\s\S]{0,320}connect\(tab\)/.test(CODE_CODE),
  ],
]);

// ---- 4. Pipe mode (Windows): be honest, and do the tty's job ---------------------------
// A real bug that reached users: a whole `git help` screen slanted to the right. Pipe mode has
// no tty driver turning "\n" into "\r\n", and for xterm a bare "\n" moves down WITHOUT
// returning to column 0, so each line starts where the previous one ended.
// The warning text lives in the dictionary (code-term.js calls window.t("term.simple_title")),
// and both halves are checked: the UI calls the key and the key carries the sentence.
runRows([
  ['có nhận biết chế độ ống', () => /status\.che_do === 'ong'/.test(CODE_CODE)],
  [
    'CANARY: convertEol bật ở chế độ ống (không thì output Windows thành bậc thang)',
    () => /convertEol:\s*pipeMode\b/.test(CODE_CODE),
  ],
  [
    "CANARY: convertEol KHÔNG bật cứng (bật ở pty là cướp mất '\\n' trần của chương trình TUI)",
    () => !/convertEol:\s*true/.test(CODE_CODE),
  ],
  [
    'chế độ ống hiện lời cảnh báo cho người dùng, không im lặng',
    () =>
      CODE.indexOf("'term.simple_title'") !== -1 &&
      (VI_JSON['term.simple_title'] || '').indexOf('Chế độ đơn giản (Windows)') !== -1,
  ],
  [
    'chế độ ống tự hiện chữ vừa gõ + Backspace + gom dòng rồi mới gửi',
    () => /\\x7f/.test(CODE_CODE) && /lineBuffer \+ '\\n'/.test(CODE_CODE),
  ],
  [
    'Ctrl-C ở chế độ ống đi bằng gói tín hiệu riêng',
    () => /type: 'sig', name: 'int'/.test(CODE_CODE),
  ],
]);

// ---- 5. Several session tabs: one shell each, survives F5 ------------------------------
// Closing a TAB (the x) means "done with this shell", so the server session is closed too,
// unlike leaving the page (just stop watching). Otherwise orphan shells eat the 4-session cap.
// Hidden tabs must keep a size so xterm can measure rows and columns: visibility, never
// display:none.
runRows([
  [
    'có dải tab phiên (term-tabs) và nút mở thêm tab',
    () => /term-tabs/.test(CODE_CODE) && /termTabAdd/.test(CODE_CODE) && /\.term-tabs/.test(CSS),
  ],
  [
    'trần số tab lấy từ server (max_phien), không viết cứng',
    () => /status\.max_phien/.test(CODE_CODE),
  ],
  [
    "chạm trần thì nút '+' bị khoá chứ không lặng lẽ mở thêm",
    () => /tabs\.length >= tabLimit/.test(CODE_CODE) && /disabled/.test(CODE_CODE),
  ],
  [
    'danh sách tab lưu ở sessionStorage để F5/đổi trang quay lại còn nguyên',
    () => /naota\.code\.tabs/.test(CODE_CODE) && /function saveTabs\(\)/.test(CODE_CODE),
  ],
  [
    'di cư được khoá một-phiên cũ (naota.code.phien) sang tab đầu tiên',
    () => /naota\.code\.phien/.test(CODE_CODE) && /function readSavedTabs\(\)/.test(CODE_CODE),
  ],
  [
    'đóng tab (dấu x) gọi /terminal/close để giết shell của tab đó',
    () => /function closeTab\(index\)[\s\S]{0,700}closeServerSession\(tab\.sid\)/.test(CODE_CODE),
  ],
  [
    'đóng tab cuối cùng thì tự mở tab mới (luôn còn ít nhất một tab)',
    () => /if \(!tabs\.length\) \{\s*addTab\(\);\s*return;\s*\}/.test(CODE_CODE),
  ],
  [
    'tab khuất ẩn bằng visibility (xterm cần khung có kích thước để đo)',
    () => /\.term-hosts \.term-host:not\(\.act\) \{ visibility: hidden; \}/.test(CSS),
  ],
]);

// ---- 6. Extensible frame and CSS -------------------------------------------------------
// Each Code feature is its own rail item, so an in-page NAVIGATION tab strip would be a second
// layer for the same thing. (term-tabs in section 5 are terminal SESSION tabs, not navigation.)
runRows([
  [
    'danh sách chức năng khai thành mảng (thêm chức năng sau = thêm một dòng)',
    () => /var FEATURES = \[/.test(CODE_CODE) && /CHUC_NANG: FEATURES/.test(CODE_CODE),
  ],
  ['Terminal là chức năng đầu tiên', () => /\{ id: 'terminal'/.test(CODE_CODE)],
  ['render nhận id để biết mở chức năng nào', () => /function render\(el, id\)/.test(CODE_CODE)],
  [
    'CANARY: không còn dải tab điều hướng trong trang (điều hướng nằm ở rail)',
    () => !/code-tabs/.test(CODE_CODE) && !/code-tabs/.test(CSS),
  ],
  [
    'CSS có khung trang Code + terminal',
    () =>
      /\.cview-body\.cview-flush/.test(CSS) && /\.code-page/.test(CSS) && /\.term-host/.test(CSS),
  ],
  [
    'terminal chiếm hết chiều cao khung (không thì xterm tính hụt số dòng)',
    () => /\.code-page \{[^}]*height: 100%/.test(CSS),
  ],
  [
    'bảng màu terminal có cả tông sáng lẫn tối',
    () => /naotaTheme && window\.naotaTheme\.isLight/.test(CODE_CODE),
  ],
]);

console.log();
if (failures.length) {
  console.log(failures.length + ' test HỎNG: ' + failures.join(', '));
  process.exit(1);
}
console.log('Tất cả test code_terminal đã qua.');
