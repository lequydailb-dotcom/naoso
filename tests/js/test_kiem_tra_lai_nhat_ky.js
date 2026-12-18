/* Nút "Kiểm tra lại" ở trang Cập nhật phải làm mới CẢ danh sách phiên bản.

       node tests/js/test_kiem_tra_lai_nhat_ky.js

   Lỗi đã gặp: "trên bản update anh chưa thấy bản 28 check lại giúp anh".

   Kiểm rồi: main ĐÚNG (VERSION X.Y.Z, CHANGELOG có mục X.Y.Z trên cùng), GitHub raw cũng
   đã trả X.Y.Z. Lỗi nằm ở trang.

   Trang Cập nhật có HAI phần đọc hai đường khác nhau:
     - Khung trên (phiên bản + nút Cập nhật ngay) gọi /version, có cache no-store, bấm
       "Kiểm tra lại" là nạp lại.
     - Danh sách phiên bản bên dưới gọi /changelog, và nó chỉ được nạp ĐÚNG MỘT LẦN lúc mở
       trang. Nút "Kiểm tra lại" trước đây chỉ gọi loadVersion, không đụng gì tới danh sách.

   Nên bấm bao nhiêu lần cũng không thấy bản mới hiện ra, phải rời trang rồi quay lại hoặc F5.
   Không lỗi nào hiện ra, và khung trên thì vẫn báo "có bản mới" đàng hoàng - nên nhìn như là
   dữ liệu sai chứ không phải nút hỏng.

   Cộng thêm một chỗ nữa cùng loại: lời gọi /changelog là lời gọi DUY NHẤT ở trang này quên
   cache:"no-store", tức là chỗ duy nhất có thể ăn bản cũ trong bộ nhớ đệm trình duyệt.

   ĐÃ ĐO TRÊN TRANG THẬT, server thật (uvicorn + dashboard thật, chặn /changelog để dựng đúng
   tình huống "lúc mở chưa có X.Y.Z, bấm nút sau khi nó đã lên"):
     - code MỚI: bấm nút -> danh sách hiện vX.Y.Z, /changelog được gọi 2 lần.
     - code CŨ:  bấm nút -> danh sách vẫn chỉ v0.27.2, /changelog gọi đúng 1 lần.
   CI chỉ có node nên file này khoá phần hợp đồng đọc được từ mã nguồn. */
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const CON = fs.readFileSync(path.join(ROOT, 'dashboard', 'console.js'), 'utf8');

const fails = [];
const check = (name, cond) => {
  console.log((cond ? 'ok   ' : 'FAIL ') + name);
  if (!cond) fails.push(name);
};

// ============================================================
// 1. Nút phải nạp lại CẢ HAI phần
// ============================================================
check('có hàm nạp riêng cho danh sách phiên bản', /async function napTimeline\(\)/.test(CON));
check(
  'CANARY: hàm đó được truyền vào bộ máy nút bấm',
  /wireUpdateManager\(el, napTimeline\)/.test(CON),
);
// the names the code gives the "Kiểm tra lại" button and the list-reload argument of wireUpdateManager
const NUT = (CON.match(/const (\w+) = q\(['"]updVerCheck['"]\)/) || [])[1] || '?';
const NAP = (CON.match(/function wireUpdateManager\(\w+, (\w+)\)/) || [])[1] || '?';
check(
  "CANARY: bấm 'Kiểm tra lại' gọi CẢ loadVersion LẪN nạp danh sách",
  new RegExp(
    NUT +
      '\\.onclick = async \\(\\) => \\{[\\s\\S]{0,700}await loadVersion\\(\\);[\\s\\S]{0,200}await ' +
      NAP +
      '\\(\\);',
  ).test(CON),
);
// Server giữ bản GitHub 10 phút, nên nút phải dọn cache trang VÀ gửi refresh=1 -
// thiếu một trong hai là bấm nút lại ra đúng dữ liệu cũ, tức lỗi cũ quay lại y nguyên.
check(
  'CANARY: nút dọn cache trang trước khi nạp lại',
  new RegExp(NUT + '\\.onclick = async \\(\\) => \\{[\\s\\S]{0,400}_clReset\\(\\);').test(CON),
);
check('CANARY: nút ép server bỏ cache GitHub (refresh)', /_clFetchPage\(0, true\)/.test(CON));
// Bản cũ gán thẳng loadVersion vào onclick - đó chính là cả cái lỗi.
check(
  'CANARY: không còn gán thẳng loadVersion vào nút',
  !new RegExp(NUT + '\\.onclick = loadVersion;').test(CON),
);

// ============================================================
// 2. Không được ăn bản cũ trong bộ nhớ đệm
// ============================================================
// Mọi lời gọi khác ở trang này đều đã no-store; sót một chỗ là chỗ đó thành nguồn dữ liệu cũ,
// mà lại đúng chỗ hiển thị danh sách phiên bản.
// Danh sách đi qua _clFetchPage (gọi THEO TRANG, dùng chung một lời gọi cho cả
// khung trên lẫn danh sách) - no-store phải nằm ở đó.
check(
  'CANARY: /changelog nạp với cache no-store',
  /const (\w+) =\s*`\/changelog\?[^]{0,200}?fetch\(\1, \{ cache: ['"]no-store['"] \}\)/.test(CON) ||
    /fetch\(['"]\/changelog['"], \{ cache: ['"]no-store['"] \}\)/.test(CON),
);
check('CANARY: không còn lời gọi /changelog trần', !/fetch\(['"]\/changelog['"]\)/.test(CON));
// Lấy cả 680 bản cho một trang vẽ 20 dòng là 923 KB mỗi lần - xem chú thích ở _clFetchPage.
check(
  'CANARY: danh sách lấy THEO TRANG, không lấy cả kho',
  /\/changelog\?offset=\$\{\w+\}&limit=\$\{CL_PAGE_SIZE\}/.test(CON),
);
// Khung trên và danh sách cùng cần những bản mới nhất; gọi mạng hai lần là trả tiền hai lần.
check(
  "CANARY: khung 'có gì mới' dùng chung trang 0 với danh sách",
  /const loadChanges = async \(\) => \{[\s\S]{0,500}_clFetchPage\(0\)/.test(CON),
);
check(
  '/version vẫn giữ no-store như cũ',
  /fetch\(['"]\/version['"], \{ cache: ['"]no-store['"] \}\)/.test(CON),
);

// ============================================================
// 3. Đổi trang giữa chừng thì đừng vẽ đè
// ============================================================
// napTimeline chạy bất đồng bộ; người dùng bấm nút rồi đi trang khác là kết quả về muộn và vẽ
// đè lên trang mới. Bộ đếm _renderGen có sẵn để chặn - phải giữ nó trong hàm mới.
check('CANARY: vẫn kiểm _renderGen trước khi vẽ', /myGen !== _renderGen/.test(CON));

console.log('');
if (fails.length) {
  console.log('THẤT BẠI ' + fails.length + ': ' + fails.join(', '));
  process.exit(1);
}
console.log('OK - test_kiem_tra_lai_nhat_ky: tất cả pass');
