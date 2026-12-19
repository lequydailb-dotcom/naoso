/* Các module dashboard được nạp ngoài trình duyệt: hàm dịch bọc ngoài phải kiểm `window` đúng
   cách và không bao giờ gọi lại chính nó.

       python tests/run.py i18n_ngoai_trinh_duyet

   Nhiều module (chat-render, dataview, file-editor, background-strip, chat-ask, graph,
   chat-acts, task-suggest, chat-slash, editor-cmds, ui-actions) được test node require() trực
   tiếp. Dưới node `window` không hề được khai báo, nên viết `window.t` là ném ReferenceError chứ
   không ra undefined; chỉ `typeof` mới hỏi an toàn. Vì thế mỗi file có một hàm bọc riêng.

   Lỗi thật đã xảy ra: có lần hàm bọc bị sửa thành gọi lại chính nó ở nhánh trình duyệt.

       function tw(k, b) { if (typeof window !== "undefined" && window.t) return tw(k, b); }

   Trên trình duyệt `window.t` lúc nào cũng có (i18n/index.js nạp trước), nên lời gọi nào cũng
   rơi vào vòng gọi vô tận và ném RangeError, kéo chết khung chat, dải việc nền, trình sửa file.
   Vậy mà cả 302 test vẫn xanh, vì dưới node nhánh đó không bao giờ chạy tới.

   Do đó test này không chỉ đọc mã: nó dựng một window giả rồi gọi hàm thật, để nhánh trình duyệt
   chắc chắn được chạy qua ít nhất một lần. */
const fs = require('node:fs');
const path = require('node:path');

const dashboardDir = path.join(path.resolve(__dirname, '../..'), 'dashboard');
const modulePath = (file) => path.join(dashboardDir, file);
const readModule = (file) => fs.readFileSync(modulePath(file), 'utf8');

let failCount = 0;
function check(label, passed, detail = '') {
  console.log(`${passed ? 'ok  ' : 'FAIL'} ${label}${passed ? '' : '  ' + detail}`);
  if (!passed) failCount++;
}
const shortError = (err) => String((err && err.message) || err).slice(0, 90);

const viDict = JSON.parse(readModule(path.join('i18n', 'vi.json')));

// Mỗi file và tên hàm dịch bọc ngoài của nó.
const guardByFile = {
  'background-strip.js': 'tw',
  'chat-acts.js': 'tw',
  'chat-ask.js': 'tw',
  'chat-render.js': 'tw',
  'chat-slash.js': 'tw',
  'dataview.js': 'tw',
  'file-editor.js': 'tw',
  'task-suggest.js': 'tw',
  'ui-actions.js': 'tw',
  'reactions.js': 'tw',
  'chat-reactions.js': 'tw',
  'editor-cmds.js': 'translateKey',
  'graph.js': 'graphTw',
};
const guardEntries = Object.entries(guardByFile);

// Phần 1: đọc mã. Hàm bọc dùng typeof, và nhánh trình duyệt trả về window.t(...) chứ không gọi
// lại chính nó. Đây là canary chính của file.
function checkGuardSource(file, guard) {
  const source = readModule(file);
  check(
    `${file}: khai báo hàm bọc ${guard}()`,
    source.includes(`function ${guard}(`) || source.includes(`const ${guard} = (`),
  );
  check(
    `${file}: kiểm window bằng typeof (đọc trực tiếp sẽ ReferenceError dưới node)`,
    /typeof window !== (["'])undefined\1 && window\.t/.test(source),
  );
  const callsItself = new RegExp(`window\\.t\\)\\s*return\\s+${guard}\\(`);
  check(
    `CANARY: ${file} không tự gọi lại ${guard}() ở nhánh trình duyệt`,
    !callsItself.test(source),
    'return ' + guard + '( ngay sau khi thấy window.t',
  );
}

// Phần 2: chạy thật trong một window giả. Đọc mã chỉ bắt được một kiểu viết sai, chạy thật thì
// bắt được mọi kiểu.
function installFakeWindow() {
  global.window = {
    t: (key) => '«' + key + '»',
    ic: () => '',
    matchMedia: () => ({ matches: false, addEventListener() {} }),
  };
}

function checkLoadsWithWindow(file) {
  let loadError = '';
  try {
    delete require.cache[require.resolve(modulePath(file))];
    require(modulePath(file));
  } catch (err) {
    loadError = String((err && err.message) || err);
  }
  check(
    `${file}: require() được khi có window (nhánh trình duyệt)`,
    !loadError,
    loadError.slice(0, 90),
  );
}

// Chạy một hàm chắc chắn đụng tới từ điển; lỗi ném ra cũng tính là một lần FAIL.
function checkRuns(label, run) {
  try {
    check(label, run());
  } catch (err) {
    check(label, false, shortError(err));
  }
}

for (const [file, guard] of guardEntries) checkGuardSource(file, guard);

installFakeWindow();
for (const file of Object.keys(guardByFile)) {
  // graph.js không export gì và cần DOM thật mới nạp được.
  if (file === 'graph.js') continue;
  checkLoadsWithWindow(file);
}
checkRuns('background-strip: quyetDinh() lấy chữ qua window.t', () => {
  const strip = require(modulePath('background-strip.js'));
  const decision = strip.quyetDinh({
    items: [{ id: 1, title: 'x' }],
    running_count: 2,
    orchestration: 'off',
  });
  return String(decision.dau).includes('«');
});
checkRuns('chat-render: mdToHtml() chạy hết khi có window', () => {
  const html = require(modulePath('chat-render.js')).mdToHtml('mở `Naota/loops/x.md` nhé');
  return typeof html === 'string' && html.length > 0;
});
delete global.window;

// Phần 3: mọi khoá đi qua hàm bọc phải có trong vi.json. test_i18n.mjs chỉ quét `t("...")` và
// `window.t("...")`, còn `tw(` có chữ w đứng sau t nên lọt hết. Hầu hết module trên nay gọi qua
// `tw`, nên chốt chặn kia hở đúng phần mã mới nhất; ở đây bịt lại.
const missingKeys = [];
for (const [file, guard] of guardEntries) {
  // Nháy kép, nháy đơn (prettier) hay chuỗi mẫu không có ${} đều là khoá.
  const keyCall = new RegExp(`(?<![\\w.$])${guard}\\(\\s*(["'\`])([a-z0-9_.]+)\\1(?=\\s*[,)])`, 'g');
  for (const [, , key] of readModule(file).matchAll(keyCall)) {
    if (key.includes('.') && !(key in viDict)) missingKeys.push(`${file}:${key}`);
  }
}
check(
  'khoá nào gọi qua hàm bọc cũng có trong vi.json',
  missingKeys.length === 0,
  missingKeys.slice(0, 6).join(', '),
);

console.log('');
if (failCount) {
  console.log(`THẤT BẠI ${failCount} mục`);
  process.exit(1);
}
console.log('OK - test_i18n_ngoai_trinh_duyet: tất cả pass');
