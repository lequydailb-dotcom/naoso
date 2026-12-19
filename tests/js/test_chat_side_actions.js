/* Rê chuột lên một hội thoại ở cột bên: nút "..." phải mở menu của hàng (đổi tên, xoá, ghim...),
   còn bấm chỗ khác trên hàng thì mở hội thoại.

       node tests/js/test_chat_side_actions.js

   Anh Vương báo: rê vào hội thoại trong khung chat mà không xoá, không sửa tiêu đề được. Nút
   hiện ra khi rê chuột, nhưng bấm vào lại mở luôn hội thoại.

   Lý do: ruột nút là một <svg> (ic() trả về chuỗi SVG, không phải font icon), nên bấm trúng icon
   thì e.target là cái svg chứ không phải <span class="del">. Handler cũ hỏi
   e.target.classList.contains("del"), lần nào cũng trượt và rơi xuống nhánh mở hội thoại. Chỗ
   bấm trúng được chỉ còn cái viền 1 tới 2px quanh icon.

   Lỗi kiểu này chỉ hiện ra khi chạy: đọc mã thấy có xử lý xoá là tưởng ổn. Nên ở đây lấy đúng
   handler trong mã nguồn ra chạy, trên một cây node đặt icon nằm trong nút như thật.

   Sau này bốn icon của hàng (ghim, chuyển, đổi tên, xoá) gom lại thành một nút "..." mở menu,
   và cái bẫy vẫn y nguyên: ruột nút vẫn là <svg>. */
const fs = require('fs');
const path = require('path');

const dashboardFile = (name) =>
  fs.readFileSync(path.join(__dirname, '..', '..', 'dashboard', name), 'utf8');
const sessionsJs = dashboardFile('sessions-ui.js');
const styleCss = dashboardFile('style.css');

const failures = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failures.push(label);
}

// DOM giả, chỉ đủ cha con, classList và closest. closest làm đúng như trình duyệt với kiểu
// selector đang dùng (các lớp cách nhau bởi dấu phẩy): xét chính node trước rồi mới đi lên cha.
// Làm sai chỗ này là test tự lừa mình.
function fakeNode(classNames, parent) {
  const own = (classNames || '').split(/\s+/).filter(Boolean);
  const self = {
    _cls: own,
    parentNode: parent || null,
    classList: { contains: (name) => own.indexOf(name) !== -1 },
    closest(selector) {
      const wanted = selector
        .split(',')
        .map((part) => part.trim().replace(/^\./, ''))
        .filter(Boolean);
      for (let cursor = self; cursor; cursor = cursor.parentNode) {
        if (wanted.some((name) => cursor._cls.indexOf(name) !== -1)) return cursor;
      }
      return null;
    },
  };
  return self;
}

// Lấy thân handler onRowClick trong mã nguồn ra chạy.
const handlerMatch = sessionsJs.match(
  /function onRowClick\(evt, rowEl, chat, open\) \{\n([\s\S]*?)\n\t\}/,
);
check('đọc được handler bấm vào hàng hội thoại', !!handlerMatch);
if (!handlerMatch) {
  console.log('\nFAIL - test_chat_side_actions: không đọc được handler');
  process.exit(1);
}
check(
  'cả hàng danh sách lẫn hàng kết quả tìm đều gắn handler này',
  sessionsJs.includes('rowEl.onclick = (evt) => onRowClick(evt, rowEl, chat, open);') &&
    sessionsJs.includes('mountRow(rowEl, chat, () => openChat(chat.id));'),
);
const rowClick = new Function(
  'evt',
  'chat',
  'rowEl',
  'toggleRowMenu',
  'open',
  handlerMatch[1] + '\n',
);

// Bấm vào một node, trả về danh sách việc handler đã làm: 'menu', 'open', 'stop'.
function clickOn(target, rowState) {
  const actions = [];
  const event = { target, stopPropagation: () => actions.push('stop') };
  rowClick(
    event,
    { id: 'sess-1' },
    rowState || {},
    () => actions.push('menu'),
    () => actions.push('open'),
  );
  return actions;
}
const didMenu = (target, row) => clickOn(target, row).includes('menu');
const didOpen = (target, row) => clickOn(target, row).includes('open');

// Cây giống renderList dựng: .cside-item > .ci-meta > button.ci-more > svg.ic
const row = fakeNode('cside-item');
const moreButton = fakeNode('ci-more', fakeNode('ci-meta', row));
const moreIcon = fakeNode('ic', moreButton); // svg do ic("ellipsis") tạo
const rowTitle = fakeNode('ci-title', row);

function checkClicks() {
  check('bấm đúng nút ... thì mở menu hàng', didMenu(moreButton));
  // Đây là lỗi cũ: cú bấm trúng icon nằm trong nút.
  check('CANARY: bấm vào icon svg trong nút ... vẫn mở menu', didMenu(moreIcon));
  check('bấm icon ... thì không mở hội thoại', !didOpen(moreIcon));
  check(
    'mở menu thì chặn nổi bọt để hàng cha không nhận cú bấm',
    clickOn(moreIcon).includes('stop'),
  );
  check('bấm vào tiêu đề thì mở hội thoại', didOpen(rowTitle));
  check('bấm vào tiêu đề thì không mở menu', !didMenu(rowTitle));
  check('bấm vào nền hàng thì mở hội thoại', didOpen(row));
}

// Nhấn giữ đã mở menu rồi, nên cú nhấc tay kết thúc nhấn giữ không được mở thêm hội thoại.
function checkLongPress() {
  const pressed = { _nhanGiu: true };
  check('nhấc tay sau nhấn giữ thì không mở hội thoại', !didOpen(rowTitle, pressed));
  check(
    'cờ nhấn giữ chỉ bỏ qua đúng một cú chạm',
    pressed._nhanGiu === false && didOpen(rowTitle, pressed),
  );
}

function checkSourceAndStyle() {
  check(
    'CANARY: không hỏi e.target.classList nữa (cách cũ trượt khi bấm icon)',
    sessionsJs.indexOf('evt.target.classList.contains(') === -1 &&
      sessionsJs.indexOf('e.target.classList.contains(') === -1,
  );
  // Chốt thứ hai nằm ở CSS: icon trong nút không nhận chuột.
  check(
    'CSS tắt pointer-events cho icon trong nút ...',
    /\.ci-more \.ic, \.ci-more svg \{[^}]*pointer-events:\s*none/.test(styleCss),
  );
  check(
    'rê chuột lên hàng thì nút ... hiện',
    /\.cside-item:hover \.ci-more[^{]*\{[^}]*opacity:\s*1/.test(styleCss),
  );
  check(
    'màn cảm ứng không có hover thì nút ... luôn hiện',
    /@media \(hover: none\) \{\s*\.ci-more \{[^}]*opacity:\s*1/.test(styleCss),
  );
  const contextMenu =
    /rowEl\.oncontextmenu = \(evt\) => \{\s*evt\.preventDefault\(\);\s*showRowMenu\(rowEl, chat, false\);\s*\};/.test(
      sessionsJs,
    );
  const touchStart = sessionsJs.indexOf("rowEl.addEventListener(\n\t\t\t'touchstart'") !== -1;
  check('chuột phải hay nhấn giữ cũng mở menu', contextMenu && touchStart);
}

// Hàng đã ghim phải nhận ra ngay, không cần rê chuột: một dấu ghim nhỏ trước tiêu đề, luôn hiện,
// không còn vạch màu bên trái.
function checkPinnedRow() {
  check('hàng ghim có lớp riêng', sessionsJs.includes("chat.pinned && 'ghim',"));
  check(
    'hàng ghim có dấu ghim đứng trước tiêu đề',
    /chat\.pinned &&\s*`<span class="ci-pin"/.test(sessionsJs),
  );
  check('dấu ghim dùng màu nhấn', /\.ci-pin \{[^}]*color:\s*var\(--accent\)/.test(styleCss));
  check(
    'CANARY: hàng ghim không còn vạch màu bên trái (bản thiết kế duyệt 09/11)',
    !/\.cside-item\.ghim \{[^}]*border-left/.test(styleCss),
  );
}

checkClicks();
checkLongPress();
checkSourceAndStyle();
checkPinnedRow();

if (failures.length) {
  console.log(
    '\nFAIL - test_chat_side_actions: ' + failures.length + ' lỗi: ' + failures.join(', '),
  );
  process.exit(1);
}
console.log('\nOK - test_chat_side_actions: tất cả pass');
