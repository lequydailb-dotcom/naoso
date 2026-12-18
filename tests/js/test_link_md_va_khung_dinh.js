/* Link trong file .md phải bấm được, và mở ra thì dùng khung sửa DÍNH chứ không bật popup.

       node tests/js/test_link_md_va_khung_dinh.js

   Lỗi thật đã gặp: "các link trong nội dung .md hiện không hover/click để
   mở và nhảy tới file được".

   Nguyên nhân không nằm ở chỗ thiếu xử lý - xử lý CÓ, nhưng nằm SAU hàng rào
   "đang soạn trong editor thì đừng mở gì cả". Mà bản render của trình sửa CHÍNH LÀ
   contenteditable, nên mọi link markdown trong một file .md đều rơi vào hàng rào đó. Trong
   khi [[wikilink]] ngay cạnh nó thì đi được, vì nhánh wikilink nằm TRƯỚC hàng rào. Hai thứ
   nhìn y hệt nhau mà hành xử khác nhau - đúng loại lỗi đọc code không thấy.

   Nên thứ file này canh là THỨ TỰ trong handler, không phải sự tồn tại của mã. */
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const D = (f) => fs.readFileSync(path.join(ROOT, 'dashboard', f), 'utf8');
const CR = D('chat-render.js');
const CONSOLE = D('console.js');
const CSS = D('style.css');

const fails = [];
const check = (name, cond) => {
  console.log((cond ? 'ok   ' : 'FAIL ') + name);
  if (!cond) fails.push(name);
};

// ---- Khối handler click chính (khối có cả wikilink lẫn link file) ----
// Các nhánh của handler click nằm trong mảng CLICK_ROUTES và chạy theo đúng thứ tự viết.
const iTuyen = CR.indexOf('var CLICK_ROUTES = [');
const tuyen = iTuyen < 0 ? '' : CR.slice(iTuyen, CR.indexOf('];', iTuyen));
const iWiki =
  tuyen.indexOf('openWikiTarget,') > 0 && /closestTo\(event, 'a\.nt-wikilink'\)/.test(CR)
    ? tuyen.indexOf('openWikiTarget,')
    : -1;
const iFloc =
  tuyen.indexOf('openBrainLink,') > 0 && /closestTo\(event, 'a\.nt-floc'\)/.test(CR)
    ? tuyen.indexOf('openBrainLink,')
    : -1;
const iRao =
  tuyen.indexOf('stopInsideEditor,') > 0 &&
  /const stopInsideEditor = \(event\) => insideEditor\(event\.target\)/.test(CR)
    ? tuyen.indexOf('stopInsideEditor,')
    : -1;

check('tìm được nhánh wikilink', iWiki > 0);
check('tìm được nhánh link file vault', iFloc > 0);
check('tìm được hàng rào contenteditable', iRao > 0);

// ============================================================
// 1. ĐÂY LÀ LỖI THẬT: thứ tự
// ============================================================
check('CANARY: nhánh link file nằm TRƯỚC hàng rào contenteditable', iFloc < iRao);
check('nhánh wikilink cũng vẫn trước hàng rào (không được đổi ngược lại)', iWiki < iRao);

// Hàng rào cũ dò bằng chuỗi selector lặp lại ở nhiều chỗ; gom về một hàm để sửa một nơi.
check('hàng rào gom thành hàm dùng chung', /const insideEditor = \(node\) =>/.test(CR));
check(
  'hàm đó dò đúng ba loại khung sửa',
  /insideEditor = [\s\S]{0,260}contenteditable="true"[\s\S]{0,80}\.jvfe-modal[\s\S]{0,40}\.note-editor/.test(
    CR,
  ),
);

// ============================================================
// 2. Ảnh trong bản render KHÔNG được cướp cú bấm
// ============================================================
// Ảnh phải kéo thả và xoá được như một ký tự khi đang soạn; cướp click là không sửa được nữa.
check(
  'CANARY: ảnh trong bản render giữ nguyên hành vi cũ',
  /if \(hasImage && insideEditor\(event\.target\)\) return false;/.test(CR),
);

// ============================================================
// 3. Link ngoài trong bản render cũng phải mở được
// ============================================================
// Trong contenteditable, thẻ <a target="_blank"> KHÔNG tự mở tab - trình duyệt chỉ đặt con trỏ.
check(
  'link http trong bản render được mở hộ',
  /if \(!outside \|\| !insideEditor\(event\.target\)\) return false;\s*if \(!\/\^\(https\?:\|mailto:\)\/i\.test/.test(
    CR,
  ),
);
check(
  'mở tab mới kèm noopener',
  /window\.open\(outside\.getAttribute\('href'\), '_blank', 'noopener'\)/.test(CR),
);

// ============================================================
// 4. Hover phải nói được là bấm được
// ============================================================
check(
  'CSS cho con trỏ link trong bản render',
  /\.ne-prev a:not\(:has\(img\)\)[\s\S]{0,120}cursor: pointer/.test(CSS),
);
check('CSS đó chừa ảnh ra (ảnh vẫn để sửa)', /:not\(:has\(img\)\)/.test(CSS));

// ============================================================
// 5. Mở file = khung sửa DÍNH, popup chỉ là đường lui
// ============================================================
check('có hàm mở file dùng chung', /const openBrainFile = \(relPath\) =>/.test(CR));
// Cắt rộng tay: Thân hàm dài thêm vì có nhánh chính mới + khối chú thích giải thích
// vì sao. Cắt 700 ký tự như trước là hai indexOf dưới đây cùng ra -1 rồi "-1 < -1" thành sai -
// test đỏ trong khi hợp đồng không hề đổi.
const mo = CR.slice(
  CR.indexOf('const openBrainFile = (relPath)'),
  CR.indexOf('const openBrainFile = (relPath)') + 1600,
);
// dời QUYẾT ĐỊNH sang console.js (openVaultPath) để deep-link `#open=` và cú bấm thường
// dùng chung một luật - trước đó hai đường xử khác nhau nên cùng một file .html lúc mở ra sửa
// được lúc thì bị quăng về thư mục. Chuỗi rơi cũ giữ nguyên bên dưới làm đường lui cho bản
// console.js cũ, nên hai check kế tiếp vẫn còn nguyên giá trị.
check(
  'CANARY: quyết định mở ở đâu nằm ở MỘT chỗ dùng chung, không phải bản sao trong chat-render',
  mo.indexOf('window.NaotaOpenVaultPath(relPath)') >= 0 &&
    mo.indexOf('window.NaotaOpenVaultPath(relPath)') < mo.indexOf('window.NaotaOpenNote(relPath)'),
);
check(
  'CANARY: đường lui vẫn ưu tiên NaotaOpenNote (khung dính) chứ không phải popup',
  mo.indexOf('window.NaotaOpenNote(relPath)') >= 0 &&
    mo.indexOf('window.NaotaOpenNote(relPath)') < mo.indexOf('window.NaotaEditFile(relPath)'),
);
check(
  'màn hẹp thì vẫn dùng popup (không đủ chỗ cho khung dính)',
  /matchMedia\('\(max-width: 860px\)'\)/.test(mo),
);
check('popup vẫn còn làm đường lui khi console.js chưa nạp', mo.indexOf('NaotaEditFile') !== -1);
check('wikilink cũng đi qua đúng hàm đó', /openBrainFile\(match\.rel\)/.test(CR));
check('link file cũng đi qua đúng hàm đó', /openBrainFile\(cleanPath\)/.test(CR));
// Không được quay lại gọi thẳng popup từ nhánh link - đó chính là hành vi cũ.
check(
  'CANARY: nhánh link file không còn gọi thẳng NaotaEditFile',
  CR.indexOf('window.NaotaEditFile(cleanPath)') === -1 &&
    CR.indexOf('window.NaotaEditFile(trimmed)') === -1,
);

// ============================================================
// 6. Cây thư mục tự sổ tới file vừa mở
// ============================================================
check('console.js phơi hàm xổ cây ra ngoài', /window\.NaotaRevealInTree = /.test(CONSOLE));
check(
  'CANARY: đi tới file bằng link thì cây sổ theo',
  /window\.NaotaOpenNote = function \(relInBrain\)[\s\S]{0,1600}_vtRevealInTree\(ceilingRel\)/.test(
    CONSOLE,
  ),
);
// Đặt trong openNote thì chính cây gọi openNote khi bấm node cũng dựng lại cây - thừa và chớp.
check(
  'KHÔNG nhét lệnh xổ cây vào trong openNote',
  !/async function openNote\(rel\b[^)]*\)[\s\S]{0,1200}_vtRevealInTree/.test(CONSOLE),
);
check(
  'xổ cây bọc try/catch (cây chưa dựng thì không được làm hỏng việc mở file)',
  /try \{\s*_vtRevealInTree\(ceilingRel\);\s*\} catch (\(\w+\) )?\{\}/.test(CONSOLE),
);

if (fails.length) {
  console.log('\nFAIL - test_link_md_va_khung_dinh: ' + fails.length + ' lỗi: ' + fails.join(', '));
  process.exit(1);
}
console.log('\nOK - test_link_md_va_khung_dinh: tất cả pass');
