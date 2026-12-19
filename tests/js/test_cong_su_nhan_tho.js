/* Nhãn trên trang Cộng sự phải ra chữ, không được dừng ở mã khoá kiểu `ws.tab_agent`.

   Chạy: node tests/js/test_cong_su_nhan_tho.js

   Triệu chứng anh gặp: thỉnh thoảng sau khi tải lại bản mới, các nút trên trang như biến mất.
   Thật ra nút vẫn ở đó, chỉ là chữ trên nút hiện thành `ws.tab_agent`, `ws.tab_workflow`,
   `ws.files_links`, `sess.new_chat`, `ws.tab_history`, `sess.tab_files`, `ws.tab_settings`.

   Nguyên nhân: lúc mở app, console.js mở lại ngay trang dùng lần trước, trong khi bộ chữ i18n
   tải sau (i18n/index.js chạy bất đồng bộ). Nếu bộ chữ về trễ (vừa cập nhật, server vừa bật lại,
   mạng chậm), workspace.js dựng khung khi bộ chữ còn trống, và t() đành trả lại chính mã khoá.
   Trang Trò chuyện thoát được nhờ `data-i18n` và việc nghe sự kiện "naota:i18n"; workspace.js
   thiếu cả hai, nên khung giữ mã khoá mãi. Phần danh sách vẽ muộn hơn thì đúng chữ, vì thế trang
   nhìn nửa chữ thật nửa mã khoá.

   Đã tái hiện: cho /static/i18n/vi.json trả chậm 1,5 giây, mở trang Cộng sự, đợi 4,7 giây mà
   nhãn vẫn là mã khoá.

   Bản sửa: workspace.js ghi lại rằng khung được dựng khi bộ chữ chưa có; console.js nghe
   "naota:i18n" và dựng lại trang Cộng sự một lần khi bộ chữ về, bằng renderPage như lúc đổi
   brain, không mở thêm đường dựng nào. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const REPO = path.join(__dirname, '..', '..');
const readDashboard = (name) => fs.readFileSync(path.join(REPO, 'dashboard', name), 'utf8');
const WORKSPACE_JS = readDashboard('workspace.js');
const CONSOLE_JS = readDashboard('console.js');
const APP_JS = readDashboard('app.js');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// ===== Phần 1: chạy workspace.js thật trong hộp cát, DOM là đồ giả =====

// Một nút DOM giả chấp nhận mọi thuộc tính và mọi lời gọi. render() có thể vấp giữa chừng vì đồ
// giả thiếu thứ gì đó; không sao, vì cờ cần đo được đặt trước khi render đụng tới DOM.
function fakeNode() {
  const classListStub = { add() {}, remove() {}, toggle() {}, contains: () => false };
  const node = new Proxy(function () {}, {
    get(target, key) {
      if (key === Symbol.toPrimitive) return () => '';
      if (key === 'length') return 0;
      if (key === 'classList') return classListStub;
      return node;
    },
    set: () => true,
    apply: () => node,
  });
  return node;
}

// Dựng hộp cát, chạy workspace.js trong đó rồi gọi render một lần.
// windowExtra và documentExtra là phần khác nhau giữa các tình huống.
function renderWorkspace(windowExtra, documentExtra) {
  const sandbox = {
    console,
    window: {
      t: (key) => key,
      ic: () => '',
      addEventListener() {},
      removeEventListener() {},
      matchMedia: () => ({ matches: false }),
      ...windowExtra,
    },
    document: {
      getElementById: () => null,
      createElement: () => fakeNode(),
      body: { classList: { add() {}, remove() {}, toggle() {} } },
      addEventListener() {},
      querySelector: () => null,
      querySelectorAll: () => [],
      ...documentExtra,
    },
    localStorage: { getItem: () => null, setItem() {} },
    setTimeout,
    clearTimeout,
    Promise,
    Date,
    Math,
    JSON,
    Object,
    Array,
    String,
    Number,
    RegExp,
    Error,
  };
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(WORKSPACE_JS, sandbox);
  const workspace = sandbox.window.NaotaWorkspace;
  try {
    workspace.render(fakeNode(), {});
  } catch (err) {
    // đồ giả không đủ để dựng trọn trang; điều cần đo đã xong trước chỗ vấp
  }
  return workspace;
}

function renderWithDictionary(dictionaryReady) {
  return renderWorkspace(
    { NaotaI18n: { ready: () => dictionaryReady } },
    { removeEventListener() {} },
  );
}

const earlyRender = renderWithDictionary(false);
check(
  'workspace.js có hàm dungKhiChuaCoTuDien()',
  typeof earlyRender.dungKhiChuaCoTuDien === 'function',
);
check(
  'khung dựng khi bộ chữ chưa về thì được ghi nhận để dựng lại sau',
  typeof earlyRender.dungKhiChuaCoTuDien === 'function' &&
    earlyRender.dungKhiChuaCoTuDien() === true,
);
const lateRender = renderWithDictionary(true);
check(
  'khung dựng khi bộ chữ đã có thì không xin dựng lại (vào trang không tốn công thừa)',
  typeof lateRender.dungKhiChuaCoTuDien === 'function' &&
    lateRender.dungKhiChuaCoTuDien() === false,
);

// Trang không tải được NaotaI18n thì sự kiện bộ chữ sẽ không bao giờ tới, nên đừng xin dựng lại.
const noI18n = renderWorkspace({}, {});
check(
  'không có NaotaI18n thì không xin dựng lại',
  noI18n.dungKhiChuaCoTuDien && noI18n.dungKhiChuaCoTuDien() === false,
);

// ===== Phần 2: console.js dựng lại trang Cộng sự khi bộ chữ về =====

// Cắt thân bộ nghe "naota:i18n": từ dòng mở tới dòng "});" đầu tiên có cùng thụt lề.
function listenerBody(source) {
  const opening = /window\.addEventListener\(['"]naota:i18n['"], \(\) => \{/.exec(source);
  if (!opening) return '';
  const start = opening.index;
  const indent = source.slice(source.lastIndexOf('\n', start) + 1, start);
  return source.slice(start, source.indexOf('\n' + indent + '});', start));
}
const i18nListener = listenerBody(CONSOLE_JS);

check('console.js có bộ nghe naota:i18n', i18nListener.length > 0);
check(
  'bộ nghe hỏi workspace.js xem khung có dựng sớm không',
  /NaotaWorkspace\.dungKhiChuaCoTuDien\(\)/.test(i18nListener),
);
check(
  'chỉ dựng lại khi người dùng đang ở trang Cộng sự',
  /\.active === ['"]workspace['"]/.test(i18nListener),
);
check(
  'dựng lại qua renderPage, đúng đường đổi brain đang dùng',
  /renderPage\(['"]workspace['"]\)/.test(i18nListener),
);
// Lỗi khi dựng lại không được chặn việc còn lại của bộ nghe (đổi ô ngôn ngữ, quét nhãn tĩnh).
const askAt = i18nListener.indexOf('dungKhiChuaCoTuDien');
check(
  'phần dựng lại có try/catch riêng và đứng trước phần quét nhãn tĩnh',
  askAt !== -1 &&
    /try \{[^]*dungKhiChuaCoTuDien[^]*\} catch\b/.test(i18nListener) &&
    i18nListener.indexOf('applyDom') > askAt,
);

// ===== Phần 3: số note và liên kết trên thanh trên (app.graph_stats) =====
// Cùng một gốc: số liệu đồ thị về trước bộ chữ thì t() trả mã khoá. Phát hiện khi tái hiện lỗi trên.
const statsWrites = APP_JS.match(/graphStats\.textContent = window\.t\('app\.graph_stats'/g) || [];
check(
  'app.graph_stats chỉ được ghi ở hai chỗ: drawGraphStats và bộ nghe i18n',
  statsWrites.length === 2,
);
check(
  'drawGraphStats giữ lại cặp số vừa vẽ',
  /function drawGraphStats\(num, linkCount\) \{\s*lastGraphStats = \{ n: num, l: linkCount \};/.test(
    APP_JS,
  ),
);
const viaGraphLoad = /drawGraphStats\(statNums\.total_notes, statNums\.total_links\)/.test(APP_JS);
const viaNewNote = /drawGraphStats\(str\.nodes, str\.links\)/.test(APP_JS);
check('tải đồ thị và note mới sinh đều vẽ số qua drawGraphStats', viaGraphLoad && viaNewNote);
check(
  'bộ chữ về thì vẽ lại cặp số đã giữ',
  /addEventListener\('naota:i18n', \(\) => \{\s*if \(lastGraphStats\) graphStats\.textContent = window\.t\('app\.graph_stats', lastGraphStats\);/.test(
    APP_JS,
  ),
);
check(
  'tải đồ thị hỏng thì bỏ cặp số đã giữ, để dòng báo lỗi không bị ghi đè',
  /catch \(err\) \{\s*lastGraphStats = null;\s*graphStats\.textContent = window\.t\('models\.err'\)/.test(
    APP_JS,
  ),
);

// ===== Phần 4: luật CLAUDE.md cấm dấu gạch dài =====
const ownText = fs.readFileSync(__filename, 'utf8');
check('file test này không chứa dấu gạch dài', !ownText.includes(String.fromCharCode(0x2014)));

if (failed.length) {
  console.log('\nĐỎ: ' + failed.length + ': ' + failed.join(' | '));
  process.exit(1);
}
console.log('\nOK - test_cong_su_nhan_tho: tất cả pass');
