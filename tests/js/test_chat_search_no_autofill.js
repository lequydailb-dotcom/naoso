/* Ô tìm hội thoại ở cột trái không được để trình duyệt tự điền.

       node tests/js/test_chat_search_no_autofill.js

   Lỗi: ô <input class="cside-search"> không có type, nên Chrome coi đó là ô tên
   đăng nhập và tự điền tên đã lưu cho trang Naota. Ô tìm bắt sự kiện input, lọc danh sách theo
   chữ đó, và mỗi dòng hiện đoạn trích chứa chữ ấy thay cho tên hội thoại. Người dùng không gõ
   gì nên tưởng tên hội thoại bị hỏng.

   Sửa: ô mang type="search", autocomplete="off", tên riêng, cờ bỏ qua của các trình quản lý mật
   khẩu; và handler xoá giá trị nếu ô đang ở trạng thái :autofill (lưới cuối, vì trình quản lý
   mật khẩu của Chrome không nghe autocomplete="off"). */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const SRC = fs.readFileSync(
  path.join(__dirname, '..', '..', 'dashboard', 'sessions-ui.js'),
  'utf8',
);

let fails = [];
function check(name, cond) {
  console.log((cond ? 'ok   ' : 'FAIL ') + name);
  if (!cond) fails.push(name);
}

function grab(name) {
  const start = SRC.indexOf('function ' + name + '(');
  if (start < 0) return '';
  let depth = 0,
    i = SRC.indexOf('{', start);
  for (; i < SRC.length; i++) {
    if (SRC[i] === '{') depth++;
    else if (SRC[i] === '}' && --depth === 0) break;
  }
  return SRC.slice(start, i + 1);
}

const ctx = {};
vm.createContext(ctx);
vm.runInContext(
  [grab('attempt'), grab('searchInputAttributes'), grab('wasAutofilled')].join('\n'),
  ctx,
);

const attrs = ctx.searchInputAttributes();
check('ô tìm có type="search"', /\btype="search"/.test(attrs));
check('ô tìm có autocomplete="off"', /\bautocomplete="off"/.test(attrs));
check('ô tìm có name riêng, không giống tên đăng nhập', /\bname="naota-chat-q"/.test(attrs));
check(
  'có cờ bỏ qua của trình quản lý mật khẩu',
  /data-lpignore="true"/.test(attrs) && /data-1p-ignore/.test(attrs),
);

// Một hàm dựng ô tìm dùng chung cho trang Trò chuyện và cột lịch sử gọn của cộng sự; nó phải gắn bộ
// thuộc tính, và cả hai chế độ của cột đều đi qua hàm đó.
const builds = SRC.match(/<input class="cside-search"[^\n]*/g) || [];
check('chỉ một chỗ dựng ô tìm, dùng chung', builds.length === 1);
check(
  'chỗ dựng đó gắn searchInputAttributes()',
  builds.every((l) => l.includes('${searchInputAttributes()}')),
);
check(
  'cả cột gọn lẫn cột đầy đủ đều dựng qua chatPaneHtml',
  /compact\s*\? chatPaneHtml\(true, 'on'\)\s*: sideTabsHtml\(\) \+ chatPaneHtml\(false, ''\)/.test(SRC),
);

// isAutofilled: nhận cả :autofill chuẩn lẫn :-webkit-autofill, và không ném lỗi khi trình duyệt
// không hiểu một trong hai bộ chọn.
function fakeEl(on) {
  return {
    matches(sel) {
      if (!["':autofill'", "':-webkit-autofill'"].includes("'" + sel + "'"))
        throw new Error('bad selector');
      if (sel === on) return true;
      if (on === 'throw-std' && sel === ':autofill') throw new Error('unsupported');
      return false;
    },
  };
}
check('nhận :autofill', ctx.wasAutofilled(fakeEl(':autofill')) === true);
check('nhận :-webkit-autofill', ctx.wasAutofilled(fakeEl(':-webkit-autofill')) === true);
check('ô người dùng gõ thì không coi là tự điền', ctx.wasAutofilled(fakeEl(null)) === false);
check(
  'trình duyệt không hiểu :autofill vẫn không ném lỗi',
  ctx.wasAutofilled(fakeEl('throw-std')) === false,
);

// Handler: xoá chữ tự điền trước khi tìm, và nghe cả change (Chrome phát cả hai khi tự điền).
const wire = grab('wireSearchAndNew');
check(
  'handler nghe cả input lẫn change',
  /searchBox\.oninput = searchBox\.onchange = \(\) =>/.test(wire),
);
const iClear = wire.indexOf("wasAutofilled(searchBox)) searchBox.value = ''");
const iSearch = wire.indexOf('const query = searchBox.value.trim()');
check('xoá chữ tự điền TRƯỚC khi đọc từ khoá để tìm', iClear > 0 && iSearch > iClear);

if (fails.length) {
  console.error('\n' + fails.length + ' FAIL');
  process.exit(1);
}
console.log('\nOK - ô tìm hội thoại không bị trình duyệt tự điền');
