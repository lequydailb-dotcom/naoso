// Kho cài đặt (dashboard/packs.js): nạp module thật và gọi thật các hàm nó đưa ra.
// Run: node tests/js/test_kho_cai_dat.js
//
// Khác với phần lớn test JS trong thư mục này: chúng dò CHỮ trong mã nguồn bằng regex, nên biết
// khi ai đó xoá mất một đoạn, nhưng không thấy lỗi lúc chạy. Từng có lần biến `_loaiCho` được
// dùng ở hai chỗ mà chưa bao giờ khai báo: `node --check` qua, test dò chữ qua, test Python qua,
// CI xanh, vậy mà bấm nút "Kho cài đặt" lần đầu là ReferenceError. Chỉ mở trình duyệt mới thấy.
//
// Vì vậy ở đây ta chạy module và gọi hàm. Repo không có jsdom (không package.json, không
// node_modules), nên DOM chỉ là bản giả tối thiểu: đủ để module chạy hết phần khai báo và đủ
// để gọi các hàm nó đưa ra ngoài.
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');
const dashboardPath = (name) => path.join(repoRoot, 'dashboard', name);
const readDashboard = (name) => fs.readFileSync(dashboardPath(name), 'utf8');

const failedLabels = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failedLabels.push(label);
}

// Chạy fn, trả về lỗi nó ném (hoặc null). Có lỗi thì in kèm thông báo để dễ dò.
function errorFrom(fn) {
  try {
    fn();
    return null;
  } catch (err) {
    return err;
  }
}
function showError(err) {
  if (err) console.log('     ->', err.message);
}

// window và document giả. `navigated` ghi lại mọi trang mà store Alpine được bảo chuyển tới.
function buildFakePage() {
  const navigated = [];
  const fakeWindow = {
    ic: () => '',
    Alpine: { store: () => ({ go: (pageId) => navigated.push(pageId) }) },
  };
  const blankElement = () => ({
    style: {},
    classList: { add() {}, remove() {} },
    querySelectorAll: () => [],
    appendChild() {},
  });
  const fakeDocument = {
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: blankElement,
    body: { appendChild() {} },
  };
  return { fakeWindow, fakeDocument, navigated };
}

const packsSource = readDashboard('packs.js');
const { fakeWindow, fakeDocument, navigated } = buildFakePage();

// Trên trình duyệt `window.Alpine` và `Alpine` trần là một, và mã (cả console.js) viết dựa vào
// điều đó: `window.Alpine && Alpine.store(...)`. Hộp cát phải giống y vậy; nếu không test sẽ đỏ
// vì một môi trường không có thật, mà đỏ oan còn tệ hơn xanh oan vì nó khiến người ta sửa mã
// đang chạy đúng.
const savedGlobalAlpine = globalThis.Alpine;
globalThis.Alpine = fakeWindow.Alpine;

const loadError = errorFrom(() => {
  const runPacks = new Function('window', 'document', 'fetch', packsSource);
  runPacks(fakeWindow, fakeDocument, () => Promise.resolve({}));
});
check('packs.js loads without throwing while defining itself', !loadError);
showError(loadError);

const packs = fakeWindow.NaotaPacks || {};
check(
  'exports render, moKho and LOAI',
  typeof packs.render === 'function' && typeof packs.moKho === 'function' && !!packs.LOAI,
);

// Lỗi từng xảy ra thật: moKho ném ReferenceError vì một biến chưa khai báo.
const openError = errorFrom(() => packs.moKho('skill'));
check('calling moKho really runs and does not throw', !openError);
showError(openError);
check('and it navigates to the store page', navigated.includes('packs'));

const unknownKindError = errorFrom(() => packs.moKho('khong-co-that'));
check(
  'an unknown kind breaks nothing and still opens the store',
  !unknownKindError && navigated.length === 2,
);

// Hai bảng ở hai file phải khớp nhau: console.js nói trang nào ứng với loại nào, packs.js nói
// loại nào có nhãn gì. Lệch nhau thì tab dẫn sang kho với một loại không có, và không báo gì.
const consoleSource = readDashboard('console.js');
const storeKindBlock = (consoleSource.match(/const LOAI_KHO = \{([\s\S]*?)\};/) || [])[1] || '';
const kindsFromConsole = Array.from(storeKindBlock.matchAll(/:\s*['"]([a-z]+)['"]/g), (hit) => hit[1]);
const packsKnows = (kind) => Object.prototype.hasOwnProperty.call(packs.LOAI, kind);

// Ba trang chứ không phải năm: Trợ lý và Quy trình đã nhập vào trang Cộng sự, trang này có nút
// Naota Store riêng (workspace.js gọi thẳng NaotaPacks.moKho theo tab đang mở), nên không cần
// đi qua bảng LOAI_KHO.
check(
  'console.js maps exactly three capability pages to store tabs',
  kindsFromConsole.length === 3,
);
check(
  'every kind named in console.js exists in the packs.js table',
  kindsFromConsole.length > 0 && kindsFromConsole.every(packsKnows),
);
check(
  "kind table has all five kinds plus the catch-all 'bundle'",
  ['agent', 'skill', 'workflow', 'tool', 'connector', 'bundle'].every(packsKnows),
);

globalThis.Alpine = savedGlobalAlpine;

// `NaotaI18n.lang` là HÀM. Quên cặp ngoặc thì `v[lang]` tra bằng chính cái hàm, không bao giờ
// trúng, và mọi tên đều rơi về tiếng Anh trên giao diện tiếng Việt. Hỏng âm thầm: vẫn có chữ hiện
// ra nên trông như gói thiếu bản dịch chứ không như lỗi. Đã gặp thật trong packs.js từ 0.55.22.
for (const fileName of ['packs.js', 'console.js', 'studio.js', 'chatbots.js']) {
  const filePath = dashboardPath(fileName);
  if (!fs.existsSync(filePath)) continue;
  const source = fs.readFileSync(filePath, 'utf8');
  // Bắt `NaotaI18n.lang` không có `(` theo sau. Dạng `lang:` (khai báo trong i18n) vẫn được.
  const bareUses = Array.from(source.matchAll(/NaotaI18n\.lang(?!\s*\()/g));
  check(
    `${fileName} calls NaotaI18n.lang() with parentheses, never the bare function`,
    bareUses.length === 0,
  );
}

console.log('');
if (failedLabels.length) {
  console.log(`FAIL - test_kho_cai_dat: ${failedLabels.length} loi: ${failedLabels.join('; ')}`);
  process.exit(1);
}
console.log('OK - test_kho_cai_dat: tat ca pass');
