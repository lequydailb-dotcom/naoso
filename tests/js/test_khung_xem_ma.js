/* Khung xem mã (artifact) là HỘP THOẠI GIỮA MÀN HÌNH, và mã XUỐNG DÒNG.
 *
 *       node tests/js/test_khung_xem_ma.js
 *
 * Lỗi đã gặp: mở một khối mã trong file .md thì khung dính mép phải màn hình, chữ
 * chạy thẳng sang phải vô hạn, phải kéo ngang từng dòng mới đọc được, và bấm ra ngoài không
 * đóng được.
 *
 * Ba tính chất được canh ở đây, vì cả ba đều dễ bị một lần dọn CSS sau này làm hỏng lặng lẽ:
 *
 *   1. GIỮA MÀN HÌNH: lớp phủ căn giữa, hộp thật nằm trong. Không phải "ngăn kéo rộng hơn".
 *   2. XUỐNG DÒNG MẶC ĐỊNH, kèm `overflow-wrap` - thiếu vế sau thì một chuỗi dài không có dấu
 *      cách (URL, base64, đường dẫn) vẫn đẩy ngang một dòng duy nhất ra khỏi hộp, tức là
 *      "đã xuống dòng" mà vẫn phải kéo ngang.
 *   3. BẤM RA NGOÀI LÀ ĐÓNG - chỉ đúng vì khung này thuần để XEM; ở một hộp xác nhận thì bấm
 *      nhầm ra ngoài mà coi là đồng ý sẽ là chuyện khác hẳn.
 *
 * Thứ tự tầng (z-index) so với trình sửa phóng to do test_phong_to_md_che_het_rail.js canh. */
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const JS = fs.readFileSync(path.join(ROOT, 'dashboard', 'chat-render.js'), 'utf8');
const CSS = fs.readFileSync(path.join(ROOT, 'dashboard', 'style.css'), 'utf8');
const VI = JSON.parse(fs.readFileSync(path.join(ROOT, 'dashboard', 'i18n', 'vi.json'), 'utf8'));
const EN = JSON.parse(fs.readFileSync(path.join(ROOT, 'dashboard', 'i18n', 'en.json'), 'utf8'));

const fails = [];
const check = (ten, ok, them) => {
  console.log(
    (ok ? 'ok   ' : 'FAIL ') + ten + (ok || them === undefined ? '' : '  [' + them + ']'),
  );
  if (!ok) fails.push(ten);
};
/** Thân của luật CSS đầu tiên khớp selector (so đúng chuỗi selector + " {"). */
function luat(sel) {
  const i = CSS.indexOf(sel + ' {');
  return i === -1 ? '' : CSS.slice(i, CSS.indexOf('}', i));
}

// ============================================================
// 1. Giữa màn hình, không còn là ngăn kéo mép phải
// ============================================================
const lop = luat('.nt-artpanel');
check('lớp phủ phủ kín màn hình', /position:\s*fixed/.test(lop) && /inset:\s*0/.test(lop), lop);
check(
  'và căn GIỮA',
  /align-items:\s*center/.test(lop) && /justify-content:\s*center/.test(lop),
  lop,
);
check('có màn che mờ phía sau', /background:\s*var\(--scrim\)/.test(lop), lop);
// CANARY: đúng ba thứ làm nên cái ngăn kéo cũ. Còn sót là nó lại dính mép phải.
check(
  'CANARY: không còn dính mép phải (right/bottom/border-left của ngăn kéo cũ)',
  !/right:\s*0/.test(lop) && !/border-left/.test(lop),
  lop,
);
const hop = luat('.nt-ap-box');
check(
  'hộp thật là .nt-ap-box, có bo góc và trần chiều cao',
  /border-radius/.test(hop) && /max-height/.test(hop),
  hop,
);
check('hộp dựng trong JS đúng lớp đó', /class="nt-ap-box"/.test(JS));
check(
  'và khai báo là hộp thoại cho trình đọc màn hình',
  /role="dialog" aria-modal="true"/.test(JS),
);
// Đoạn mã ngắn nằm trong hộp cao 84% màn hình thì chín phần mười hộp trống trơn; nhưng tab
// xem trước chứa <iframe> cao 100%, mà iframe trong hộp cao-theo-nội-dung thì xẹp còn 0.
check(
  'xem mã thì hộp ôm nội dung, xem trước thì cao đủ cho iframe',
  /\.nt-artpanel:not\(\.nt-ap-oncode\) \.nt-ap-box \{[^}]*height:/.test(CSS),
);
check(
  'khoá cuộn nền khi hộp đang mở',
  /body\.nt-artpanel-open \{[^}]*overflow:\s*hidden/.test(CSS),
);

// ============================================================
// 2. Xuống dòng
// ============================================================
const ma = luat('.nt-ap-code');
check('mã XUỐNG DÒNG mặc định', /white-space:\s*pre-wrap/.test(ma), ma);
check('và chuỗi dài không dấu cách cũng ngắt được', /overflow-wrap:\s*anywhere/.test(ma), ma);
// Luật chung .code-block đặt `white-space: pre`, nên luật của khung này phải đứng SAU nó
// trong file mới thắng (hai bên cùng độ ưu tiên 0,1,0).
check(
  'luật của khung đứng sau .code-block nên thắng được luật chung',
  CSS.indexOf('.nt-ap-code {') > CSS.indexOf('.code-block {'),
);
// Nút "Xuống dòng" đã bỏ (không rõ để làm gì). Canary: đừng ai dựng lại nửa vời.
check(
  'CANARY: không còn nút bật/tắt xuống dòng',
  !/data-act="wrap"/.test(JS) && !/wrapMa/.test(JS) && !/nt-ap-tog|nt-ap-nowrap/.test(CSS),
);
check('khoá i18n của nút cũ đã dọn', !VI['crender.ap_wrap'] && !EN['crender.ap_wrap']);
check(
  'dòng nhắc dưới khung chỉ hiện khi xem mã',
  /\.nt-artpanel\.nt-ap-oncode \.nt-ap-foot \{[^}]*display:\s*block/.test(CSS) &&
    /\.nt-ap-foot \{[^}]*display:\s*none/.test(CSS) &&
    /classList\.toggle\('nt-ap-oncode', onCode\)/.test(JS),
);
['crender.ap_edit_hint', 'crender.art_lines_n'].forEach((k) => {
  check('khoá ' + k + ' có ở cả vi và en', !!VI[k] && !!EN[k]);
});

// ============================================================
// 2b. Mã SỬA ĐƯỢC ngay trong khung (lỗi đã gặp: "mở file không có chỗ edit")
// ============================================================
check(
  'khối mã trong khung là contenteditable',
  /setAttribute\('contenteditable', 'plaintext-only'\)/.test(JS),
);
check(
  'sửa xong thì đọc lại bằng textContent (span tô màu bị xẻ lẻ không ảnh hưởng)',
  /item\.code = codeEl\.textContent/.test(JS),
);
check(
  'khung làm việc trên BẢN SAO, không đụng registry (tin nhắn gốc và lần mở sau giữ nguyên)',
  /shownArtifact = \{ type: item\.type, lang: item\.lang, code: item\.code \};/.test(JS),
);
check(
  'Copy và Tải xuống đọc curArt.code nên lấy đúng bản đã sửa',
  /copyWithTick\(shownArtifact\.code, control\)/.test(JS) &&
    /saveArtifact\(shownArtifact\)/.test(JS),
);

// ============================================================
// 3. Bấm ra ngoài là đóng
// ============================================================
check(
  'bấm trúng LỚP PHỦ (không phải hộp) thì đóng',
  /if \(event\.target === viewer\) return hideViewer\(\);/.test(JS),
);
check(
  'Esc vẫn đóng được như cũ',
  /event\.key !== 'Escape' \|\| !viewer \|\| !viewer\.classList\.contains\('open'\)\) return;\s*event\.stopPropagation\(\);\s*hideViewer\(\);/.test(
    JS,
  ),
);
check(
  'mở hộp thì tiêu điểm vào trong hộp (Tab không lạc ra trang bị che)',
  /querySelector\('\.nt-ap-close'\)[\s\S]{0,60}\.focus\(\)/.test(JS),
);

// Nút Copy đổi thành icon SVG, mà textContent của icon là chuỗi rỗng: nhớ lại bằng
// textContent thì sau một giây nút trống không, không còn gì để bấm.
check(
  'nút Copy khôi phục bằng innerHTML chứ không phải textContent',
  /var before = button\.innerHTML;[\s\S]{0,140}button\.innerHTML = before;/.test(JS) &&
    !/button\.textContent = before;\s*\}, 1000\)/.test(JS),
);

if (fails.length) {
  console.log(`\nFAIL ${fails.length} muc: ` + fails.join(', '));
  process.exit(1);
}
console.log('\nOK - test_khung_xem_ma: tat ca pass');
