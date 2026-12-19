/* Bấm link trong một file .md đang mở phải đi tới đích, và đích mở trong khung sửa dính bên cạnh.

       node tests/js/test_link_md_va_khung_dinh.js

   Chuyện đã xảy ra: người dùng báo link trong nội dung .md không rê chuột, không bấm được, không
   nhảy sang file kia. Mã xử lý link vẫn còn đó, chỉ có điều nó đứng SAU dòng chặn "đang gõ trong
   trình sửa thì bỏ qua". Bản xem trước của trình sửa lại là một vùng contenteditable, thế là mọi
   link markdown đều bị chặn, còn [[wikilink]] thì vẫn chạy vì nhánh của nó đứng trước dòng chặn.

   Vì vậy phần cốt lõi ở đây là so VỊ TRÍ các nhánh trong cùng một handler, không chỉ hỏi mã có
   tồn tại hay không. */
const fs = require('fs');
const path = require('path');

const REPO = path.join(__dirname, '..', '..');
const readDashboard = (name) => fs.readFileSync(path.join(REPO, 'dashboard', name), 'utf8');
const renderSrc = readDashboard('chat-render.js');
const consoleSrc = readDashboard('console.js');
const styleSrc = readDashboard('style.css');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// Handler click lớn của chat-render nay là một dãy tuyến CLICK_ROUTES chạy lần lượt (tuyến nào
// nhận cú bấm thì dừng). Thứ tự các tuyến trong dãy chính là thứ tự các nhánh trước kia.
const routesAt = renderSrc.indexOf('var CLICK_ROUTES = [');
const routesList = routesAt >= 0 ? renderSrc.slice(routesAt, renderSrc.indexOf('];', routesAt)) : '';
check(
  'dãy tuyến được gắn vào đúng một handler click của document',
  /document\.addEventListener\(\s*'click'[\s\S]{0,400}CLICK_ROUTES\.some\(\(route\) => route\(event\)\)/.test(
    renderSrc,
  ),
);
const wikiAt = routesList.indexOf('openWikiTarget');
const fileLinkAt = routesList.indexOf('openBrainLink');
const guardAt = routesList.indexOf('stopInsideEditor');

check(
  'thấy nhánh xử lý wikilink',
  wikiAt > 0 && /const openWikiTarget = [\s\S]{0,120}closestTo\(event, 'a\.nt-wikilink'\)/.test(renderSrc),
);
check(
  'thấy nhánh xử lý link tới file trong vault',
  fileLinkAt > 0 && /const openBrainLink = [\s\S]{0,120}closestTo\(event, 'a\.nt-floc'\)/.test(renderSrc),
);
check(
  'thấy dòng chặn khi đang ở trong vùng soạn',
  guardAt > 0 && /const stopInsideEditor = \(event\) => insideEditor\(event\.target\);/.test(renderSrc),
);

// ---- 1. Thứ tự nhánh: đây chính là chỗ đã hỏng ----
check('CANARY: link file được xử lý TRƯỚC dòng chặn vùng soạn', fileLinkAt < guardAt);
check('wikilink cũng vẫn đứng trước dòng chặn, không bị đảo lại', wikiAt < guardAt);

// Selector dò vùng soạn từng bị chép ở nhiều nơi; nay chỉ còn một hàm để sửa một lần.
check('dòng chặn đã gom về một hàm dùng chung', /const insideEditor = \(node\) =>/.test(renderSrc));
check(
  'hàm đó nhận ra đủ ba kiểu khung soạn',
  /const insideEditor = [\s\S]{0,260}contenteditable="true"[\s\S]{0,80}\.jvfe-modal[\s\S]{0,40}\.note-editor/.test(
    renderSrc,
  ),
);

// ---- 2. Ảnh trong bản xem trước không bị giành mất cú bấm ----
// Khi soạn, ảnh cần kéo đi và xoá được như một ký tự; giành click là hết sửa.
check(
  'CANARY: ảnh trong vùng soạn giữ cách xử lý như trước',
  /if \(hasImage && insideEditor\(event\.target\)\) return false;/.test(renderSrc),
);

// ---- 3. Link ra ngoài trong vùng soạn ----
// Trong contenteditable, <a target="_blank"> chỉ đặt con trỏ chứ không mở tab, nên phải mở hộ.
const outsideAt = routesList.indexOf('openOutsideLinkInEditor');
check(
  'link http/mailto trong vùng soạn được mở thay',
  /if \(!outside \|\| !insideEditor\(event\.target\)\) return false;\s*if \(!\/\^\(https\?:\|mailto:\)\/i\.test/.test(
    renderSrc,
  ) &&
    outsideAt > 0 &&
    outsideAt < guardAt,
);
check(
  'tab mới mở kèm noopener',
  /window\.open\(outside\.getAttribute\('href'\), '_blank', 'noopener'\)/.test(renderSrc),
);

// ---- 4. Rê chuột phải cho thấy link bấm được ----
check(
  'style.css đặt con trỏ bàn tay cho link trong bản xem trước',
  /\.ne-prev a:not\(:has\(img\)\)[\s\S]{0,120}cursor: pointer/.test(styleSrc),
);
check('quy tắc đó bỏ qua link bọc ảnh (ảnh vẫn để sửa)', /:not\(:has\(img\)\)/.test(styleSrc));

// ---- 5. Mở file: khung sửa dính là đường chính, popup chỉ là đường lui ----
const OPEN_FN = 'const openBrainFile = (relPath) =>';
check('có một hàm mở file dùng chung', renderSrc.indexOf(OPEN_FN) >= 0);

// Lấy rộng 1600 ký tự: thân hàm có thêm nhánh chính và một khối chú thích dài. Lấy hẹp quá thì
// các indexOf phía dưới cùng ra -1, phép so -1 < -1 thành sai và test đỏ dù hành vi không đổi.
const openFnStart = renderSrc.indexOf(OPEN_FN);
const openFnBody = openFnStart >= 0 ? renderSrc.slice(openFnStart, openFnStart + 1600) : '';
const posIn = (needle) => openFnBody.indexOf(needle);

// Việc chọn chỗ mở do console.js (openVaultPath) quyết, để link `#open=` và cú bấm thường theo
// cùng một luật. Trước kia hai đường tự xử riêng, cùng một file .html lúc mở được để sửa, lúc lại
// bị đẩy về thư mục. Các lời gọi cũ vẫn nằm dưới làm đường lui khi console.js còn là bản cũ.
check(
  'CANARY: quyết định mở ở đâu nằm ở một chỗ chung, chat-render không tự giữ bản sao',
  posIn('window.NaotaOpenVaultPath(relPath)') >= 0 &&
    posIn('window.NaotaOpenVaultPath(relPath)') < posIn('window.NaotaOpenNote(relPath)'),
);
check(
  'CANARY: ở đường lui, khung dính NaotaOpenNote vẫn được thử trước popup',
  posIn('window.NaotaOpenNote(relPath)') >= 0 &&
    posIn('window.NaotaOpenNote(relPath)') < posIn('window.NaotaEditFile(relPath)'),
);
check(
  'màn hình hẹp vẫn dùng popup vì không đủ chỗ cho khung dính',
  /matchMedia\('\(max-width: 860px\)'\)/.test(openFnBody),
);
check('popup còn đó làm đường lui khi console.js chưa nạp', posIn('NaotaEditFile') !== -1);
check('wikilink mở qua đúng hàm chung', /if \(match\) openBrainFile\(match\.rel\)/.test(renderSrc));
check('link file mở qua đúng hàm chung', /openBrainFile\(cleanPath\)/.test(renderSrc));
// Gọi thẳng popup từ nhánh link file là quay về đúng hành vi cũ.
check(
  'CANARY: nhánh link file không gọi thẳng NaotaEditFile nữa',
  renderSrc.indexOf('window.NaotaEditFile(cleanPath)') === -1 &&
    renderSrc.indexOf('window.NaotaEditFile(trimmed)') === -1,
);

// ---- 6. Cây thư mục tự mở ra tới file vừa được mở ----
check('console.js đưa hàm mở cây ra window', /window\.NaotaRevealInTree = /.test(consoleSrc));
check(
  'CANARY: đi tới file bằng link thì cây cũng mở theo',
  /window\.NaotaOpenNote = function \(relInBrain\)[\s\S]{0,1600}_vtRevealInTree\(ceilingRel\)/.test(
    consoleSrc,
  ),
);
// openNote cũng là hàm cây gọi khi bấm một node; đặt lệnh mở cây ở đó thì cây bị dựng lại thừa.
check(
  'lệnh mở cây không nằm trong openNote',
  /async function openNote\(rel, entry/.test(consoleSrc) &&
    !/async function openNote\(rel[^)]*\)[\s\S]{0,1200}_vtRevealInTree/.test(consoleSrc),
);
check(
  'lệnh mở cây có try/catch, cây chưa dựng xong cũng không làm hỏng việc mở file',
  /try \{\s*_vtRevealInTree\(ceilingRel\);\s*\} catch( \(e\))? \{\}/.test(consoleSrc),
);

if (failed.length) {
  console.log(
    '\nFAIL - test_link_md_va_khung_dinh: ' + failed.length + ' lỗi: ' + failed.join(', '),
  );
  process.exit(1);
}
console.log('\nOK - test_link_md_va_khung_dinh: tất cả pass');
