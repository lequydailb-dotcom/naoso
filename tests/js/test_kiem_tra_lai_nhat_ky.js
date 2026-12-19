// Trang Cập nhật: bấm "Kiểm tra lại" phải nạp lại cả khung phiên bản lẫn danh sách bên dưới.
//
// Chạy: node tests/js/test_kiem_tra_lai_nhat_ky.js
//
// Chuyện đã xảy ra: anh báo "bản 28 chưa thấy trên trang cập nhật". Nhánh main và GitHub raw
// đều đã có bản mới, nên lỗi nằm ở phía trang chứ không phải dữ liệu.
//
// Trang có hai nguồn đọc riêng. Khung trên cùng (số phiên bản, nút Cập nhật ngay) lấy từ
// /version và được nạp lại mỗi lần bấm nút. Danh sách phiên bản lấy từ /changelog nhưng chỉ
// nạp một lần khi mở trang, vì nút cũ chỉ gọi loadVersion. Kết quả: khung trên báo có bản mới,
// danh sách thì đứng yên, nhìn như dữ liệu sai chứ không ai nghĩ là nút hỏng.
// Thêm nữa, /changelog là chỗ duy nhất trên trang quên cache "no-store", nên còn có thể lấy
// bản cũ từ bộ nhớ đệm của trình duyệt.
//
// Bản sửa đã được thử trên server thật (chặn /changelog để lúc mở chưa có bản mới, rồi bấm nút
// sau khi bản mới lên): mã mới gọi /changelog hai lần và hiện bản mới, mã cũ chỉ gọi một lần.
// CI chỉ có node, nên ở đây ta khoá những điều đó bằng cách đọc thẳng mã nguồn console.js.
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const consoleSource = fs.readFileSync(path.join(repoRoot, 'dashboard', 'console.js'), 'utf8');

const failedLabels = [];

function expectTrue(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failedLabels.push(label);
}

function sourceHas(pattern) {
  return pattern.test(consoleSource);
}

// Tên mà mã đặt cho nút 'Kiểm tra lại' và cho tham số nạp lại danh sách của wireUpdateManager.
const checkButtonName = (consoleSource.match(/const (\w+) = q\(['"]updVerCheck['"]\)/) || [])[1] || '?';
const reloadArgName =
  (consoleSource.match(/function wireUpdateManager\(\w+, (\w+)\)/) || [])[1] || '?';
const onCheckClick = (body) =>
  new RegExp(checkButtonName + '\\.onclick = async \\(\\) => \\{' + body);

// Phần 1: nút phải nạp lại cả hai nơi.
// Server giữ bản lấy từ GitHub trong 10 phút, nên nút vừa phải xoá bộ nhớ của trang vừa phải
// xin server bỏ cache (refresh). Thiếu một trong hai thì bấm vẫn ra dữ liệu cũ.
const buttonReloadsBoth = [
  ['danh sách phiên bản có hàm nạp riêng', /async function napTimeline\(\)/],
  [
    'CANARY: hàm nạp danh sách được giao cho phần điều khiển nút',
    /wireUpdateManager\(el, napTimeline\)/,
  ],
  [
    "CANARY: 'Kiểm tra lại' chạy loadVersion rồi mới nạp lại danh sách",
    onCheckClick(
      '[\\s\\S]{0,700}await loadVersion\\(\\);[\\s\\S]{0,200}await ' + reloadArgName + '\\(\\);',
    ),
  ],
  [
    'CANARY: nút xoá bộ nhớ của trang trước khi nạp',
    onCheckClick('[\\s\\S]{0,400}_clReset\\(\\);'),
  ],
  ['CANARY: nút xin server bỏ cache GitHub', /_clFetchPage\(0, true\)/],
];

for (const [label, pattern] of buttonReloadsBoth) expectTrue(label, sourceHas(pattern));

// Gán thẳng loadVersion vào onclick chính là lỗi gốc, không được quay lại.
expectTrue(
  'CANARY: nút không còn trỏ thẳng vào loadVersion',
  !sourceHas(new RegExp(checkButtonName + '\\.onclick = loadVersion;')),
);

// Phần 2: không lấy bản cũ từ bộ nhớ đệm trình duyệt.
// Danh sách và khung "có gì mới" cùng đi qua _clFetchPage (lấy từng trang một), nên no-store
// phải nằm ở đó. Cách gọi thẳng "/changelog" vẫn được chấp nhận nếu có no-store.
expectTrue(
  'CANARY: /changelog luôn đi kèm cache no-store',
  sourceHas(/const (\w+) =\s*`\/changelog\?[^]{0,200}?fetch\(\1, \{ cache: ['"]no-store['"] \}\)/) ||
    sourceHas(/fetch\(['"]\/changelog['"], \{ cache: ['"]no-store['"] \}\)/),
);
expectTrue(
  'CANARY: không còn chỗ gọi /changelog thiếu tuỳ chọn',
  !sourceHas(/fetch\(['"]\/changelog['"]\)/),
);

// Lấy hết khoảng 680 bản để vẽ 20 dòng là gần 1 MB mỗi lần, nên phải lấy theo trang.
// Khung trên cũng cần đúng những bản mới nhất, dùng chung trang 0 để khỏi gọi mạng hai lần.
const cacheAndPaging = [
  ['CANARY: danh sách lấy từng trang', /\/changelog\?offset=\$\{\w+\}&limit=\$\{CL_PAGE_SIZE\}/],
  [
    "CANARY: khung 'có gì mới' dùng lại trang 0 của danh sách",
    /const loadChanges = async \(\) => \{[\s\S]{0,500}_clFetchPage\(0\)/,
  ],
  ['/version vẫn giữ cache no-store', /fetch\(['"]\/version['"], \{ cache: ['"]no-store['"] \}\)/],
];

for (const [label, pattern] of cacheAndPaging) expectTrue(label, sourceHas(pattern));

// Phần 3: napTimeline chạy bất đồng bộ. Người dùng bấm nút rồi chuyển trang thì kết quả về
// muộn sẽ vẽ đè lên trang mới, trừ khi hàm vẫn so bộ đếm _renderGen trước khi vẽ.
expectTrue('CANARY: so _renderGen trước khi vẽ', sourceHas(/myGen !== _renderGen/));

console.log('');
if (failedLabels.length) {
  console.log('THẤT BẠI ' + failedLabels.length + ': ' + failedLabels.join(', '));
  process.exit(1);
}
console.log('OK - test_kiem_tra_lai_nhat_ky: tất cả pass');
