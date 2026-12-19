/* Trang Trò chuyện, khi mở một file .md: trình sửa không được lấn sang che cột hội thoại.

       node tests/js/test_trinh_sua_de_len_cot_hoi_thoai.js

   Đã gặp: chữ ở cột hội thoại bên phải bị mất mép trái (hiện thành "n giản đến mức bạn").
   Cột hội thoại vẫn nằm đúng ô grid; thứ sai là trình sửa bị phình rộng hơn cột trái và nằm đè
   lên. Đo trên Chromium: cột trái 350px nhưng trình sửa rộng 434px, lấn sang 70px.

   Lỗi cần đủ ba điều kiện cùng lúc, bỏ chặn một điều là lỗi quay lại:

     1. `.chatpage-edit` là flex mặc định, tức xếp theo HÀNG ngang, trình sửa thành một item
        trong hàng đó.
     2. Item của hàng ngang có `min-width:auto` (bằng min-content) nên không chịu co nhỏ hơn
        thế. Ô grid `minmax(0,1fr)` co được nhưng item thì không, phần thừa tràn sang phải, và
        vì trình sửa có nền đục nên che mất chữ phía dưới.
     3. Min-content ~434px đến từ `.ne-bar` (hàng 8 nút Sửa/Nguồn/Lưu/xoá/Tải/...) không xuống
        dòng. Luật cho xuống dòng chỉ có trong @media(max-width:700px), mà media query đo cửa
        sổ chứ không đo cột: cột hẹp trong một cửa sổ rộng thì luật đó không bao giờ áp dụng.

   Cách sửa: xếp dọc và min-width:0 ở cả hai tầng (điều 1 và 2), cho `.ne-bar` xuống dòng ngay
   trong luật gốc thay vì chỉ trong media query (điều 3). */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const readDashboard = (name) => fs.readFileSync(path.join(repoRoot, 'dashboard', name), 'utf8');
const consoleSource = readDashboard('console.js');
const styleSheet = readDashboard('style.css');
const indexHtml = readDashboard('index.html');

const failures = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failures.push(label);
}
const firstMatch = (text, pattern) => (text.match(pattern) || [''])[0];

// Chỉ lấy khối CSS do trang Trò chuyện chèn vào, để không đọc nhầm luật của trang Tệp tin.
const chatCssStart = consoleSource.indexOf('function _injectChatCss()');
const chatCssEnd = consoleSource.indexOf('function _neoCuon', chatCssStart);
const chatCss = consoleSource.slice(chatCssStart, chatCssEnd);
check('console.js có _injectChatCss', chatCssStart !== -1 && chatCssEnd > chatCssStart);

// Điều 1: khung chứa trình sửa phải xếp theo cột dọc.
const frameRule = firstMatch(chatCss, /\.chatpage-edit\{[^}]*\}/);
check('có luật .chatpage-edit', !!frameRule);
check(
  'khung trình sửa xếp dọc (flex-direction:column)',
  /flex-direction:\s*column/.test(frameRule),
  frameRule,
);
check(
  'CANARY: khung trình sửa phải ghi rõ flex-direction (để mặc định row là gây lỗi)',
  frameRule.indexOf('flex-direction') !== -1,
);
check('khung trình sửa co nhỏ được (min-width:0)', /min-width:\s*0/.test(frameRule), frameRule);

// Điều 2: bản thân trình sửa cũng phải co nhỏ hơn min-content.
const editorRule = firstMatch(chatCss, /\.chatpage-edit > \.note-editor:not\(\.ne-full\)\{[^}]*\}/);
check('có luật cho trình sửa trong khung chat', !!editorRule);
check(
  'CANARY: trình sửa có min-width:0, thiếu thì item giữ bề rộng min-content và lấn sang cột hội thoại',
  /min-width:\s*0/.test(editorRule),
  editorRule,
);
check(
  'trình sửa là khối bình thường trong khung (position:static), không phải lớp nổi',
  /position:\s*static/.test(editorRule),
);
check(
  'khi phóng to toàn màn hình thì luật này không áp dụng (vẫn còn :not(.ne-full))',
  chatCss.indexOf('.chatpage-edit > .note-editor:not(.ne-full)') !== -1,
);

// Điều 3: hàng nút phải tự xuống dòng khi thanh hẹp.
const barIndex = styleSheet.indexOf('.ne-bar {');
const barRule = firstMatch(styleSheet.slice(barIndex), /^\.ne-bar \{[^}]*\}/m);
check('style.css có luật gốc .ne-bar', barIndex !== -1 && !!barRule);
check(
  'hàng nút xuống dòng được (flex-wrap:wrap) ngay trong luật gốc',
  /flex-wrap:\s*wrap/.test(barRule),
  barRule,
);

// Chỗ dễ sửa sai nhất: đặt wrap trong một media query nhìn tưởng đã đủ, nhưng media query đo cửa
// sổ chứ không đo cột chứa trình sửa. Đếm số ngoặc nhọn còn mở trước vị trí luật: 0 là luật ở tầng
// gốc, lớn hơn 0 là đang nằm trong một khối @media nào đó.
function openBracesBefore(text, position) {
  let depth = 0;
  for (let i = 0; i < position; i++) {
    if (text[i] === '{') depth++;
    else if (text[i] === '}') depth--;
  }
  return depth;
}
check(
  'CANARY: luật wrap ở tầng gốc, không nằm trong @media (media query đo cửa sổ, không đo cột)',
  barIndex !== -1 && openBracesBefore(styleSheet, barIndex) === 0,
  'boc trong ' + openBracesBefore(styleSheet, barIndex) + ' ngoac',
);
// Ngược lại, luật màn hình hẹp cũ vẫn phải nằm trong media query như trước.
const narrowTitleIndex = styleSheet.indexOf('.ne-title { order: -1; flex: 1 0 100%; }');
check(
  'luật màn hẹp cũ vẫn còn (tên file xuống dòng riêng trên điện thoại)',
  narrowTitleIndex !== -1 && openBracesBefore(styleSheet, narrowTitleIndex) === 1,
  narrowTitleIndex,
);
// Tên file dài phải bị cắt bằng dấu ba chấm, không được đẩy thanh rộng ra.
check(
  'tên file cắt bằng ba chấm và co được về 0',
  /\.ne-title \{[^}]*text-overflow:\s*ellipsis/.test(styleSheet) &&
    /\.ne-title \{[^}]*min-width:\s*0/.test(styleSheet),
);

// Bố cục grid đã chốt phải còn nguyên sau khi sửa.
const gridRules = [
  [
    'cột hội thoại vẫn ở ô grid bên phải',
    '.chatpage-main.edit-on > .chatpage-slot > .transcript{ grid-row:2; grid-column:2',
  ],
  [
    'trình sửa vẫn ở cột trái, có min-width:0 ở tầng grid',
    '.chatpage-main.edit-on > .chatpage-edit{ grid-row:2; grid-column:1; min-width:0; }',
  ],
  [
    'ô nhập vẫn trải hết bề ngang ở dưới cùng',
    '.chatpage-main.edit-on > .chatpage-slot > .hud-voice{ grid-row:6; grid-column:1 / -1; }',
  ],
];
for (const [label, rule] of gridRules) check(label, chatCss.indexOf(rule) !== -1);

// Số ?v= trong index.html phải tăng để trình duyệt không dùng bản cũ trong bộ nhớ đệm.
function cacheVersion(fileName) {
  const pattern = new RegExp(fileName.replace('.', '\\.') + '\\?v=(\\d+)');
  return Number((indexHtml.match(pattern) || [])[1] || 0);
}
check(
  'console.js đã tăng ?v= (>= 118)',
  cacheVersion('console.js') >= 118,
  cacheVersion('console.js'),
);
check('style.css đã tăng ?v= (>= 70)', cacheVersion('style.css') >= 70, cacheVersion('style.css'));

console.log();
if (failures.length) {
  console.log('THAT BAI ' + failures.length + ': ' + failures.join(', '));
  process.exit(1);
}
console.log('OK - test_trinh_sua_de_len_cot_hoi_thoai: tat ca pass');
