/* Đường dẫn file trong chat: bấm vào file sửa được thì mở trình sửa, bấm vào thư mục thì sang
   trang Tệp tin.

       node tests/js/test_mo_file_tu_chat.js

   Anh Vương gặp: Naota làm xong file .html và gửi link trong chat, anh muốn bấm là sửa ngay
   "nhưng thi thoảng nó vẫn bị gửi về folder của quản lý file".

   Gốc lỗi (test canh đúng điểm này): một thẻ <a> có hai cách dẫn tới đích.
     - Bấm thường: chat-render.js bắt cú bấm, gọi moFileVault(), mở trình sửa.
     - Deep-link #open=: Ctrl+bấm, bấm chuột giữa ra tab mới, hay F5 khi hash còn trên URL;
       console.js đọc hash lúc khởi động.
   Cách thứ hai từng gọi thẳng openFilesAt() nên rơi vào thư mục. Hai cách theo hai luật, vì thế
   cùng một file .html lúc sửa được lúc không. Nay cả hai cùng qua openVaultPath().

   Đã thử trong Chromium thật trước khi chốt (mdToHtml, bấm thật, console.js giả):
     exports/bao-cao.html   nt-floc, "Mở ra sửa", tới NaotaOpenVaultPath
     notes/ghi-chu.md       nt-floc, "Mở ra sửa", tới NaotaOpenVaultPath
     anh/hinh.png           nt-fdownload, "Tải file về", tải xuống chứ không mở
     exports/               nt-floc, "Mở vị trí trong Tệp tin", tới NaotaOpenFiles
     Naota/loops            nt-floc, "Mở vị trí trong Tệp tin", tới NaotaOpenFiles
   CI chỉ có node, nên ở đây chỉ khoá phần thỏa thuận đọc được từ mã nguồn. */
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const load = (...parts) => fs.readFileSync(path.join(dashboardDir, ...parts), 'utf8');
const consoleJs = load('console.js');
const chatRenderJs = load('chat-render.js');
// Chữ giao diện nay nằm trong từ điển i18n. Muốn chắc một câu hiện đúng thì phải kiểm hai đầu:
// mã gọi đúng khoá, và khoá đó trong vi.json có đúng câu.
const viDict = JSON.parse(load('i18n', 'vi.json'));

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// Thân hàm openVaultPath trong console.js, rỗng nếu không thấy.
const openVaultBody = (consoleJs.match(/function openVaultPath\s*\([\s\S]*?\n\t\}/) || [''])[0];
// Câu hiện ra phải khớp cả hai đầu: chat-render gọi khoá, vi.json chứa câu.
const labelWired = (key, sentence) => chatRenderJs.includes(key) && viDict[key].includes(sentence);

function oneSharedDecision() {
  check('console.js định nghĩa openVaultPath', /function openVaultPath\s*\(/.test(consoleJs));
  check(
    'openVaultPath được gắn ra window cho file khác gọi',
    /window\.NaotaOpenVaultPath\s*=\s*openVaultPath/.test(consoleJs),
  );
  check(
    'CANARY: deep-link #open= gọi openVaultPath, không gọi openFilesAt (lối từng rơi vào thư mục)',
    /#open=\(\.\+\)\$\/\.exec[\s\S]{0,400}?openVaultPath\(decodeURIComponent/.test(consoleJs),
  );
  check(
    'chat-render dùng chính hàm đó thay vì luật riêng',
    /const openBrainFile = [\s\S]{0,400}?window\.NaotaOpenVaultPath/.test(chatRenderJs),
  );
}

function routingRules() {
  check(
    'thư mục được nhận ra vì tên không có dấu chấm (như openFilesAt)',
    /laThuMuc/.test(openVaultBody) && /indexOf\(['"]\.['"]\)\s*<\s*0/.test(openVaultBody),
  );
  check(
    'file sửa được thì vào trình sửa',
    /VT_TEXT_EXTS\.includes\(\w+\)/.test(openVaultBody) && /NaotaOpenNote/.test(openVaultBody),
  );
  check(
    'màn hẹp chuyển sang modal file-editor, không bỏ ngang',
    /NaotaEditFile/.test(openVaultBody),
  );
  check(
    'CANARY: sang trang Tệp tin chỉ là lối lui cuối, không phải mặc định',
    openVaultBody.lastIndexOf('openFilesAt') > openVaultBody.lastIndexOf('NaotaEditFile'),
  );
  check(
    'trình sửa cây nhận .html là file sửa được',
    /VT_TEXT_EXTS = \[[^\]]*['"]\.html['"]/.test(consoleJs),
  );
}

// Chữ trên link phải nói đúng việc cú bấm sẽ làm.
function linkTitles() {
  check('title phân biệt đuôi sửa được', /var EDITABLE_TYPES\s*=/.test(chatRenderJs));
  check("file sửa được mang chữ 'Mở ra sửa'", labelWired('crender.open_edit', 'Mở ra sửa'));
  check(
    "thư mục mang chữ 'Mở vị trí trong Tệp tin'",
    labelWired('crender.open_loc', 'Mở vị trí trong Tệp tin'),
  );
  check(
    "CANARY: không còn gắn một câu 'mở vị trí' cho mọi link (link .html lại hứa mở thư mục)",
    !/class="nt-floc[^"]*"[^']*title="Mo vi tri trong Tep tin"/.test(chatRenderJs),
  );
  check(
    'cả html lẫn htm đều sửa được',
    /html\?/.test(chatRenderJs) || /\bhtml\b[\s\S]{0,40}\bhtm\b/.test(chatRenderJs),
  );
}

function downloadsAndImages() {
  check(
  'ảnh, video, pdf, file nén vẫn đi nhánh tải về',
  /var DOWNLOAD_TYPES\s*=/.test(chatRenderJs),
);
  check(
    'CANARY: .html không nằm trong nhóm tải về',
    /var DOWNLOAD_TYPES\s*=/.test(chatRenderJs) &&
      !/DOWNLOAD_TYPES =\s*[^\n]*\bhtml\b/.test(chatRenderJs),
  );
  // Ảnh tới openVaultPath (wikilink [[hinh.png]], deep-link #open=) từng rơi xuống openFilesAt và
  // đổi hẳn sang trang Tệp tin; ở trang Cộng sự, việc đó kéo người dùng khỏi cuộc trò chuyện chỉ
  // để xem một tấm ảnh. Nay ảnh mở lightbox ngay tại chỗ.
  check(
    'ảnh mở lightbox tại chỗ, không đổi trang',
    /VT_IMG_EXTS\.includes\(\w+\) && window\.NaotaLightbox/.test(openVaultBody) &&
      /window\.NaotaLightbox\.open\(_vtRaw\(\w+\), \w+\)/.test(openVaultBody),
  );
  check(
    'CANARY: nhánh ảnh nằm trước lối lui về trang Tệp tin',
    openVaultBody.lastIndexOf('NaotaLightbox') < openVaultBody.lastIndexOf('openFilesAt'),
  );
  check(
    'lightbox dùng lại bản của chat-render, không có khung xem thứ hai',
    /window\.NaotaLightbox = \{ open: openOverlay/.test(chatRenderJs),
  );
}

oneSharedDecision();
routingRules();
linkTitles();
downloadsAndImages();

console.log();
if (failed.length) {
  console.log(failed.length + ' test HỎNG: ' + failed.join(', '));
  process.exit(1);
}
console.log('OK - test_mo_file_tu_chat: tất cả pass');
