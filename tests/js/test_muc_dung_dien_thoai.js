/* Trang Mức dùng trên điện thoại: không tràn khung, chọn kỳ bằng một ô thả xuống, mở nhanh.

       node tests/js/test_muc_dung_dien_thoai.js

   Lỗi đã gặp: trên iPhone trang Mức dùng lệch hẳn sang trái, mép trái mất chữ, mép phải
   hở một khoảng. Đo lại: nhãn số ngày cuối dưới biểu đồ ("30") canh giữa một cột hẹp hơn chữ nên thò ra
   ngoài mép trang vài px, thế là khung cuộn của trang trượt ngang được. Kỳ dài còn tệ hơn: 3 tháng hay
   Năm nay là 90-365 cột, mỗi cột tối thiểu 3px cộng khe 3px, rộng gấp mấy màn hình.

   Cùng lần đó yêu cầu tám nút chọn kỳ thành một ô thả xuống "cho gọn", và trang dựng nhanh hơn:
   bảy lượt hỏi cộng lượt quét log chạy song song giành nhau một nhân Python, mỗi lượt 0,05 s thành
   0,7-1,7 s.

   CI chỉ có node nên file này khoá phần hợp đồng đọc được từ mã nguồn; phần đo thật (bề ngang trang trên
   iPhone giả lập ở cả tám kỳ) làm bằng Playwright lúc sửa. */
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const SRC = fs.readFileSync(path.join(ROOT, 'dashboard', 'usage.js'), 'utf8');
const fails = [];
const check = (name, cond) => {
  console.log((cond ? 'ok   ' : 'FAIL ') + name);
  if (!cond) fails.push(name);
};
const fn = (ten) => (SRC.split('function ' + ten + '(')[1] || '').split('\n\t}\n')[0];

// ── 1. Không tràn khung ──
check(
  'CANARY: khối trang chặn mọi thứ thò ra ngoài bề ngang (clip, hidden cho máy cũ)',
  /\.tk-wrap\{[^}]*overflow-x:hidden;overflow-x:clip/.test(SRC),
);
check(
  'nhãn đầu và cuối dưới biểu đồ canh vào trong, không canh giữa cột hẹp',
  /\.tk-x:first-child\{text-align:left\}/.test(SRC) &&
    /\.tk-x:last-child\{text-align:right;direction:rtl\}/.test(SRC),
);
check(
  'CANARY: kỳ dài cho cột co về 0 và khe hẹp lại',
  /\.tk-dai \.tk-col,\.tk-dai \.tk-x,\.tk-dai \.tk-m\{min-width:0\}/.test(SRC) &&
    /count > 45 \? ' tk-dai" style="gap:' \+ \(count > 120 \? 0 : 1\)/.test(SRC),
);
check(
  'ba hàng của biểu đồ (cột, nhãn, mốc) cùng mang lớp kỳ dài, kẻo lệch cột',
  /rowOpen\('tk-chart'\)/.test(SRC) &&
    /rowOpen\('tk-xrow'\)/.test(SRC) &&
    /rowOpen\('tk-mrow'\)/.test(SRC) &&
    /const rowOpen = \(cls\) =>[\s\S]{0,60}count > 45 \? ' tk-dai"/.test(SRC),
);
check(
  'kỳ dài ghi tên tháng thay cho số ngày',
  /if \(count > 62\) \{[\s\S]{0,140}text = monthName\(/.test(SRC) && /month: 'short'/.test(SRC),
);

// ── 2. Chọn kỳ bằng một ô thả xuống ──
const paint = fn('filterBarHtml');
check(
  'CANARY: chọn kỳ là một <select>, không còn hàng nút tk-chip',
  /<select class="tk-sel" data-period-sel/.test(paint) && !/tk-chip/.test(SRC),
);
check(
  'ô có đủ tám kỳ, kỳ đang xem được chọn sẵn',
  /periodOptions\(\)\s*\.map/.test(paint) &&
    /\(id === view\.period \? ' selected' : ''\)/.test(paint),
);
check(
  'đổi ô là nạp lại kỳ mới',
  /periodSelect\.onchange = \(\) => \{\s*view\.period = periodSelect\.value;\s*fetchAndPaint\(false\);\s*\}/.test(
    fn('wirePage'),
  ),
);
check(
  'ô thả xuống có nhãn cho trình đọc màn hình',
  /aria-label="' \+\s*esc\(T\('usage\.ky\.chon'\)\)/.test(paint),
);
check(
  'điện thoại: chữ ô 16px (dưới mức đó iOS tự phóng to trang)',
  /@media\(max-width:640px\)\{\.tk-sel\{font-size:16px/.test(SRC),
);
const vi = JSON.parse(fs.readFileSync(path.join(ROOT, 'dashboard/i18n/vi.json'), 'utf8'));
const en = JSON.parse(fs.readFileSync(path.join(ROOT, 'dashboard/i18n/en.json'), 'utf8'));
check('khoá usage.ky.chon có ở vi và en', !!(vi['usage.ky.chon'] && en['usage.ky.chon']));

// ── 3. Mở nhanh ──
const render = fn('render');
check(
  'CANARY: quét log nền chạy SAU lượt nạp đầu, không giành nhân với nó',
  /fetchAndPaint\(false\)\.then\(\(\) => scanInBackground\(el\)\)/.test(render),
);
const load = fn('fetchAndPaint');
check(
  'fetchAndPaint() trả Promise để render nối quét nền sau nó',
  /return Promise\.all\(\[/.test(load),
);
check(
  'CANARY: đã có số của kỳ đó thì vẽ ngay, số mới về thì vẽ lại',
  /const viewKey = \(\) => view\.period \+ '\|' \+ view\.provider;/.test(SRC) &&
    /const key = viewKey\(\);/.test(load) &&
    /const remembered = view\.shownKey !== key && view\.cache\[key\];/.test(load) &&
    /if \(remembered\) \{\s*view\.overview = remembered\.overview;\s*drawPage\(remembered\.summary, remembered\.insights\);\s*view\.shownKey = key;\s*\}/.test(
      load,
    ),
);
check('kết quả mới được nhớ theo kỳ', /view\.cache\[key\] = fresh;/.test(load));
check(
  'CANARY: số về muộn của kỳ cũ không vẽ đè kỳ người dùng vừa chọn',
  /if \(key !== viewKey\(\)\) return;/.test(load) &&
    load.indexOf('if (key !== viewKey())') < load.indexOf('view.overview = fresh.overview'),
);
check(
  'đang hiện số cũ mà lượt mới lỗi thì giữ số cũ, không thay bằng trang lỗi',
  /if \(!remembered\) showError\(/.test(load),
);
check(
  'mở trang và trang lỗi đều quên kỳ đang hiện, để lần sau vẽ lại từ nhớ',
  /view\.shownKey = null;/.test(render) && /view\.shownKey = null;/.test(fn('showError')),
);

console.log('');
if (fails.length) {
  console.log('THẤT BẠI ' + fails.length + ': ' + fails.join(', '));
  process.exit(1);
}
console.log('OK - test_muc_dung_dien_thoai: tất cả pass');
