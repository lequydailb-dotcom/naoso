/* Lệnh của trình soạn ghi chú .md: hàng nút, phím tắt và menu bật lên khi gõ "/".

   Chạy: node tests/js/test_editor_cmds.js

   Vì sao có file này: người dùng xin phím tắt cho tiêu đề 1-3, hai kiểu danh sách, trích dẫn,
   code, link và checkbox; xin nút checkbox nằm chung hàng; và xin menu "/" ở chế độ Sửa liệt kê
   các lệnh kèm phím tắt. Phần vẽ DOM đã thử tay trên Chromium thật (vẽ nút, bấm, phím tắt hai
   chế độ, lọc menu, Esc, vòng Sửa -> markdown -> vẽ lại qua Turndown). CI chỉ có node, nên ở đây
   khoá phần logic thuần: chỗ dễ lệch nhất mỗi khi có người thêm một lệnh mới. */
const fs = require('fs');
const path = require('path');
const editorCmds = require('../../dashboard/editor-cmds.js');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// Sự kiện phím giả: mọi phím bổ trợ tắt, chỉ bật những gì truyền vào.
function keyEvent(overrides) {
  const blank = {
    ctrlKey: false,
    metaKey: false,
    shiftKey: false,
    altKey: false,
    key: '',
    code: '',
  };
  return Object.assign(blank, overrides);
}
function matchedId(overrides) {
  const cmd = editorCmds.matchCmd(keyEvent(overrides));
  return cmd ? cmd.id : null;
}
function cmdById(cmdId) {
  return editorCmds.CMDS.find((cmd) => cmd.id === cmdId);
}
function filteredIds(query) {
  return editorCmds
    .filterCmds(query)
    .map((cmd) => cmd.id)
    .join();
}

// ===== Danh sách lệnh =====
const expectedOrder = [
  'bold',
  'italic',
  'h1',
  'h2',
  'h3',
  'ul',
  'ol',
  'task',
  'quote',
  'code',
  'link',
  'image',
  'hr',
];
const allCmds = editorCmds.CMDS;
check(
  'đủ 13 lệnh, đúng thứ tự hiện (nút chèn ảnh thuộc test_note_images.js)',
  allCmds.map((cmd) => cmd.id).join(',') === expectedOrder.join(','),
);
check('có lệnh checkbox', !!cmdById('task'));
// Người dùng muốn checkbox nằm chung hàng, sát ngay sau hai nút danh sách.
const positionOf = (cmdId) => allCmds.findIndex((cmd) => cmd.id === cmdId);
check('checkbox đứng liền sau danh sách số', positionOf('task') === positionOf('ol') + 1);
check(
  'lệnh nào cũng có nhãn tiếng Việt',
  allCmds.every((cmd) => cmd.label && cmd.label.trim()),
);
check(
  'lệnh nào cũng có cách vẽ nút (icon hay chữ)',
  allCmds.every((cmd) => cmd.btn && (cmd.btn.icon || cmd.btn.text)),
);
check(
  'lệnh nào cũng chạy được ở cả chế độ Sửa lẫn Nguồn',
  allCmds.every((cmd) => cmd.run || (cmd.wys && cmd.src)),
);

// ===== Phím tắt phải bắt đúng lệnh =====
const shortcutCases = [
  ['Ctrl+B', { ctrlKey: 1, key: 'b' }, 'bold'],
  ['Cmd+B (Mac)', { metaKey: 1, key: 'b' }, 'bold'],
  ['Ctrl+I', { ctrlKey: 1, key: 'i' }, 'italic'],
  ['Ctrl+Alt+1', { ctrlKey: 1, altKey: 1, code: 'Digit1' }, 'h1'],
  ['Ctrl+Alt+2', { ctrlKey: 1, altKey: 1, code: 'Digit2' }, 'h2'],
  ['Ctrl+Alt+3', { ctrlKey: 1, altKey: 1, code: 'Digit3' }, 'h3'],
  ['Ctrl+Shift+8', { ctrlKey: 1, shiftKey: 1, code: 'Digit8' }, 'ul'],
  ['Ctrl+Shift+7', { ctrlKey: 1, shiftKey: 1, code: 'Digit7' }, 'ol'],
  ['Ctrl+Shift+9', { ctrlKey: 1, shiftKey: 1, code: 'Digit9' }, 'task'],
  ['Ctrl+Shift+.', { ctrlKey: 1, shiftKey: 1, code: 'Period' }, 'quote'],
  ['Ctrl+E', { ctrlKey: 1, key: 'e' }, 'code'],
  ['Ctrl+K', { ctrlKey: 1, key: 'k' }, 'link'],
];
for (const [combo, keys, wanted] of shortcutCases) {
  check(`${combo} chạy lệnh ${wanted}`, matchedId(keys) === wanted);
}

// Phím số phải đọc e.code: trên Mac giữ Alt làm e.key biến thành "¡" nhưng e.code vẫn là
// "Digit1". Đọc e.key là phím tắt tiêu đề hỏng trên Mac.
check(
  "CANARY: Ctrl+Alt+1 vẫn ra h1 dù Alt đổi e.key thành '¡'",
  matchedId({ ctrlKey: 1, altKey: 1, code: 'Digit1', key: '¡' }) === 'h1',
);

// ===== Phím của trình duyệt và của app thì không được giành =====
const reservedCombos = [
  ['Ctrl+1 (chuyển tab trình duyệt)', { ctrlKey: 1, code: 'Digit1', key: '1' }],
  ['Ctrl+2 (chuyển tab)', { ctrlKey: 1, code: 'Digit2', key: '2' }],
  ['Ctrl+S (lưu ghi chú)', { ctrlKey: 1, key: 's' }],
  ['Ctrl+Shift+I (công cụ dev)', { ctrlKey: 1, shiftKey: 1, key: 'i' }],
  ['Ctrl+Shift+B (thanh dấu trang)', { ctrlKey: 1, shiftKey: 1, key: 'b' }],
  ['phím B không kèm gì (đang gõ)', { key: 'b' }],
  ['Shift+9 (gõ dấu ngoặc)', { shiftKey: 1, code: 'Digit9' }],
];
for (const [combo, keys] of reservedCombos) {
  check('CANARY: để yên ' + combo, editorCmds.matchCmd(keyEvent(keys)) === null);
}

// ===== Chữ phím tắt trong menu và trong title của nút =====
check(
  'checkbox ghi phím tắt Ctrl+Shift+9',
  editorCmds.keyLabel(cmdById('task')) === 'Ctrl+Shift+9',
);
check('tiêu đề 1 ghi phím tắt Ctrl+Alt+1', editorCmds.keyLabel(cmdById('h1')) === 'Ctrl+Alt+1');
check('lệnh không có phím tắt thì chữ rỗng', editorCmds.keyLabel(cmdById('hr')) === '');
check(
  'title nút có kèm phím tắt',
  editorCmds.btnTitle(cmdById('task')) === 'Checkbox (Ctrl+Shift+9)',
);
check('title nút không phím tắt chỉ có tên', editorCmds.btnTitle(cmdById('hr')) === 'Kẻ ngang');

// ===== Menu "/" không có đậm và nghiêng =====
// Người dùng nói hai lệnh này thừa ở menu: chúng bôi chữ đang chọn, mà lúc vừa gõ "/" thì chưa
// chọn gì. Trên hàng nút và phím tắt thì vẫn giữ.
const slashMenu = editorCmds.menuCmds();
check(
  "menu '/' không còn đậm và nghiêng",
  slashMenu.every((cmd) => cmd.id !== 'bold' && cmd.id !== 'italic'),
);
check("menu '/' có đúng 11 mục", slashMenu.length === 11);
check('CANARY: hàng nút vẫn đủ đậm và nghiêng', allCmds.length === 13);
check(
  'CANARY: Ctrl+B và Ctrl+I vẫn chạy',
  matchedId({ ctrlKey: 1, key: 'b' }) === 'bold' &&
    matchedId({ ctrlKey: 1, key: 'i' }) === 'italic',
);

// ===== Lọc menu "/" theo chữ gõ sau dấu gạch =====
check("chỉ gõ '/' thì hiện đủ menu", editorCmds.filterCmds('').length === slashMenu.length);
const filterCases = [
  ['lọc theo id', 'h2', 'h2'],
  ['gõ không dấu vẫn tìm ra (tieu -> Tiêu đề)', 'tieu', 'h1,h2,h3'],
  ['gõ có dấu cũng tìm ra', 'tiêu', 'h1,h2,h3'],
  ['từ khoá tiếng Anh (todo -> checkbox)', 'todo', 'task'],
  ['từ khoá tiếng Việt (viec -> checkbox)', 'viec', 'task'],
];
for (const [label, query, wanted] of filterCases) {
  check(label, filteredIds(query) === wanted);
}
check("tìm 'đậm' ra rỗng vì menu đã bỏ nó", editorCmds.filterCmds('đậm').length === 0);
check('chữ không khớp lệnh nào thì rỗng', editorCmds.filterCmds('zzzz').length === 0);

// ===== "/" chỉ bật menu khi nó mở đầu một từ =====
// Tham số là phần chữ đứng ngay trước dấu "/".
const slashCases = [
  ['ở đầu dòng thì mở', '', true],
  ['sau dấu cách thì mở', 'ghi chú ', true],
  ['sau nbsp của contenteditable thì mở', 'ghi chú\u00a0', true],
  ["CANARY: '12/2026' không mở", '12', false],
  ["CANARY: 'và/hoặc' không mở", 'và', false],
  ["CANARY: đường dẫn 'a/b' không mở", 'a', false],
];
for (const [label, before, opens] of slashCases) {
  check(label, editorCmds.slashTrigger(before) === opens);
}

// ===== Chế độ Nguồn chèn đúng cú pháp markdown =====
function fakeTextarea(value, start, end) {
  return {
    value,
    selectionStart: start,
    selectionEnd: end === undefined ? start : end,
    focus() {},
  };
}
function runInSource(cmdId, text, [start, end]) {
  const area = fakeTextarea(text, start, end);
  editorCmds.run(cmdId, { mode: () => 'source', ta: area });
  return area.value;
}
check("Nguồn: checkbox thêm '- [ ] '", runInSource('task', 'mua sữa', [0, 0]) === '- [ ] mua sữa');
check("Nguồn: bullet thêm '- '", runInSource('ul', 'mua sữa', [0, 0]) === '- mua sữa');
check("Nguồn: danh sách số thêm '1. '", runInSource('ol', 'mua sữa', [0, 0]) === '1. mua sữa');
check(
  "Nguồn: tiêu đề dùng dấu '#'",
  runInSource('h1', 't', [0, 0]) === '# t' && runInSource('h3', 't', [0, 0]) === '### t',
);
check("Nguồn: trích dẫn thêm '> '", runInSource('quote', 'lời', [0, 0]) === '> lời');
check("Nguồn: đậm bọc bằng '**'", runInSource('bold', 'đậm', [0, 3]) === '**đậm**');
check('Nguồn: code bọc bằng dấu backtick', runInSource('code', 'x=1', [0, 3]) === '`x=1`');
check('Nguồn: kẻ ngang', runInSource('hr', 'a', [1, 1]) === 'a\n---\n');
// Bôi nhiều dòng: dòng nào cũng nhận tiền tố, danh sách số thì tăng dần.
check(
  'Nguồn: checkbox bôi nhiều dòng thì gắn cho từng dòng',
  runInSource('task', 'a\nb\nc', [0, 5]) === '- [ ] a\n- [ ] b\n- [ ] c',
);
check(
  'Nguồn: danh sách số nhiều dòng đánh 1, 2, 3',
  runInSource('ol', 'a\nb\nc', [0, 5]) === '1. a\n2. b\n3. c',
);

// ===== run() gặp đầu vào hỏng thì trả false, không ném lỗi =====
check(
  'run() với id không có trả false',
  editorCmds.run('khong-co', { mode: () => 'source', ta: fakeTextarea('', 0) }) === false,
);
check('run() không có ctx trả false', editorCmds.run('task', null) === false);

// ===== Hai lỗi menu "/" đã sửa: dò thẳng mã nguồn vì node không dựng được DOM =====
const cmdsSource = fs.readFileSync(path.join(__dirname, '../../dashboard/editor-cmds.js'), 'utf8');

// Lỗi 1: bấm mũi tên xuống, vệt chọn nhảy về mục đầu, vì keyup chạy tiếp và đặt lại mSel = 0.
// Cách sửa: keyup bỏ qua phím điều hướng, và chỉ lọc lại khi chữ thật sự thay đổi.
check(
  'CANARY: keyup bỏ qua phím điều hướng lúc menu mở',
  /MENU_KEYS\s*=\s*\{[^}]*ArrowDown[^}]*ArrowUp/.test(cmdsSource) &&
    /if \(popup && MENU_KEYS\[ev\.key\]\) return;/.test(cmdsSource),
);
check(
  'CANARY: vệt chọn chỉ về đầu khi chữ lọc đổi',
  /if \(typed === menu\.typed\) return;/.test(cmdsSource),
);

// Lỗi 2: chọn "Tiêu đề N" trên dòng trống không có tác dụng. Xoá "/" làm text node rỗng bị trình
// duyệt dọn, range chết, caret rơi ra thẻ ngoài, formatBlock trả true mà không làm gì. Cách sửa:
// nhớ khối cha trước, rồi đặt caret lại vào node còn gắn trên trang.
check(
  "CANARY: caret bám vào node còn sống sau khi xoá '/'",
  /slashNode\.isConnected/.test(cmdsSource) && /parentBlock && parentBlock\.isConnected/.test(cmdsSource),
);
check('khối cha được nhớ trước khi xoá', /var parentBlock = slashNode\.parentNode;[\s\S]*?deleteContents\(\)/.test(cmdsSource));

// Menu dài hơn khung, nên mục đang chọn phải được cuộn vào tầm nhìn.
check(
  'mục đang chọn được cuộn vào tầm nhìn',
  /scrollIntoView\(\{ block: 'nearest' \}\)/.test(cmdsSource),
);

if (failed.length) {
  console.log('\nFAIL - test_editor_cmds: ' + failed.length + ' lỗi: ' + failed.join(', '));
  process.exit(1);
}
console.log('\nOK - test_editor_cmds: tất cả pass');
