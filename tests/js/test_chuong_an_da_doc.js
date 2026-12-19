/* Chuông thông báo: tin đã đọc thì ẩn, "Đọc tất cả" làm danh sách trống, tin nào cũng có nút ...
   (gom về một danh sách có bộ lọc).

       node tests/js/test_chuong_an_da_doc.js

   Người dùng báo hai chuyện. Một: đọc rồi thì thông báo phải ẩn, bấm đọc tất cả phải xoá hết, và
   cần nút để gỡ từng thông báo khỏi hàng đợi. Hai: đã bấm "Không cần báo" mà tin vẫn hiện.

   Cách kiểm: chạy chính notifications.js (và bell-panel.js) trên một trang giả tối giản, không
   jsdom. Server giả trả hòm thư và tin tức, rồi đọc HTML danh sách mà file vẽ ra. */
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const readText = (...parts) => fs.readFileSync(path.join(dashboardDir, ...parts), 'utf8');
const notificationsSrc = readText('notifications.js');
const bellPanelSrc = readText('bell-panel.js');
const viStrings = JSON.parse(readText('i18n', 'vi.json'));
const enStrings = JSON.parse(readText('i18n', 'en.json'));

const failures = [];
const check = (label, passed, detail) => {
  const note = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failures.push(label);
};

// ----- Trang giả -----
// Mỗi id là một phần tử giả, tạo lần đầu khi được hỏi; listener lưu theo tên sự kiện để test tự
// gọi lại như người bấm.
const elementsById = {};
function getElement(elementId) {
  if (elementsById[elementId]) return elementsById[elementId];
  const element = {
    id: elementId,
    hidden: false,
    innerHTML: '',
    textContent: '',
    disabled: false,
    dataset: {},
    className: '',
    _h: {},
    classList: { toggle() {}, add() {}, remove() {} },
    addEventListener(eventName, handler) {
      if (!this._h[eventName]) this._h[eventName] = [];
      this._h[eventName].push(handler);
    },
    setAttribute() {},
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  elementsById[elementId] = element;
  return element;
}

const storageData = {};
global.localStorage = {
  getItem: (key) => (key in storageData ? storageData[key] : null),
  setItem: (key, value) => {
    storageData[key] = String(value);
  },
};
global.document = {
  readyState: 'complete',
  hidden: false,
  getElementById: getElement,
  addEventListener() {},
};
global.location = { search: '', pathname: '/', origin: 'http://x' };
global.history = { replaceState() {} };
global.window = global;
// Dịch theo vi.json và thay các {chỗ trống} bằng tham số.
window.t = (key, params) => {
  let text = viStrings[key] || key;
  for (const name of Object.keys(params || {})) text = text.replace('{' + name + '}', params[name]);
  return text;
};
window.addEventListener = () => {};
window.ic = (iconName) => '<svg data-ic="' + iconName + '"></svg>';

// ----- Server giả -----
const inboxItems = [
  { id: 'a1', kind: 'report', title: 'Chưa đọc 1', body: 'x', ts: 1, read: false },
  { id: 'a2', kind: 'report', title: 'Đã đọc 1', body: 'x', ts: 1, read: true },
  { id: 'a3', kind: 'report', title: 'Đã đọc 2', body: 'x', ts: 1, read: true },
  {
    id: 'q1',
    kind: 'report',
    group: 'question',
    title: 'Cần bạn 1',
    body: 'x',
    ts: 2,
    read: false,
    session_id: 's1',
  },
];
const newsItems = [
  { id: 'n1', kind: 'community', title: 'Tin 1' },
  { id: 'n2', kind: 'community', title: 'Tin 2' },
];
const unreadCount = () => inboxItems.filter((item) => !item.read).length;
const requestLog = [];

function markInboxRead(rawBody) {
  const request = JSON.parse(rawBody || '{}');
  for (const item of inboxItems) {
    const targeted = (request.ids || []).includes(item.id) || request.id === item.id;
    if (request.all || targeted) item.read = true;
  }
  return { ok: true, unread: unreadCount() };
}
function fakeServer(url, rawBody) {
  if (url.startsWith('/inbox?')) return { items: inboxItems, unread: unreadCount() };
  if (url === '/notifications') return { items: newsItems };
  if (url === '/notifications/read') return { read: [] };
  if (url === '/inbox/read') return markInboxRead(rawBody);
  return {};
}
global.fetch = (url, options) => {
  const rawBody = options && options.body;
  requestLog.push([url, rawBody]);
  const payload = fakeServer(url, rawBody);
  return Promise.resolve({ ok: true, json: () => Promise.resolve(payload) });
};
const settle = () => new Promise((resolve) => setTimeout(resolve, 20));

// Trong app bell-panel.js được nạp muộn; ở đây cho nó có sẵn trước.
new Function(bellPanelSrc)();
new Function(notificationsSrc)();
const listEl = getElement('notificationList');
const readAllButton = getElement('notificationReadAll');

// Chọn một mục trong menu lọc, qua đúng listener click của khung chuông.
function chooseFilter(filterName) {
  const fakeTarget = {
    closest: (selector) => (selector === '[data-f]' ? { dataset: { f: filterName } } : null),
  };
  for (const handler of getElement('notificationPanel')._h.click) handler({ target: fakeTarget });
}
function pressReadAll() {
  for (const handler of readAllButton._h.click) handler();
}
const readRequests = () => requestLog.filter(([url]) => url === '/inbox/read');

(async () => {
  await settle();
  let markup = listEl.innerHTML;
  check(
    'một danh sách duy nhất, chỉ có tin chưa đọc',
    markup.includes('Chưa đọc 1') && markup.includes('Cần bạn 1') && !markup.includes('Đã đọc 1'),
    markup.slice(0, 200),
  );
  // Hai thư đã đọc, cộng hai tin chung mà lần mở đầu tự đánh dấu đã đọc (chỉ tin quan trọng mới
  // bắt đầu ở trạng thái chưa đọc).
  check(
    'cuối danh sách có dòng xem lại tin đã đọc, đếm đúng 4 (2 thư, 2 tin chung)',
    markup.includes('data-noti-xemdadoc') &&
      markup.includes(viStrings['noti.show_read'].replace('{count}', '4')),
    markup.slice(-200),
  );
  check(
    'tin nào cũng có nút ... (thay nút X trên thẻ)',
    (markup.match(/data-noti-more/g) || []).length >= 2,
  );
  check(
    'tin cần bạn có màu riêng và nút hành động ngay trên thẻ',
    /class="noti-row c-need unread/.test(markup) && markup.includes('data-noti-go'),
  );
  check('tin báo kết quả việc mang màu xanh lá', /class="noti-row c-done unread/.test(markup));
  check('tin được chia nhóm theo ngày', markup.includes('class="noti-day"'));

  // Chọn "Cần bạn" trong menu lọc, rồi "Đọc hết mục này".
  chooseFilter('need');
  await settle();
  markup = listEl.innerHTML;
  check(
    'lọc Cần bạn: chỉ còn tin cần bạn',
    markup.includes('Cần bạn 1') && !markup.includes('Chưa đọc 1'),
    markup.slice(0, 200),
  );
  check(
    'nút đọc hết đổi chữ theo loại đang xem',
    readAllButton.textContent === viStrings['noti.read_all_cat'],
  );
  pressReadAll();
  await settle();
  check(
    'đọc hết một loại chỉ gửi id của loại đó',
    requestLog.some(([url, body]) => url === '/inbox/read' && String(body) === '{"ids":["q1"]}'),
    JSON.stringify(readRequests()),
  );
  chooseFilter('all');
  await settle();
  markup = listEl.innerHTML;
  check(
    'quay về Tất cả: tin loại khác vẫn còn chưa đọc',
    markup.includes('Chưa đọc 1') && !markup.includes('Cần bạn 1'),
    markup.slice(0, 200),
  );

  // Bấm Đọc hết khi đang lọc Tất cả, qua listener thật của nút.
  pressReadAll();
  await settle();
  markup = listEl.innerHTML;
  check(
    'Đọc hết: danh sách trống và nói rõ không còn tin mới',
    !markup.includes('Chưa đọc 1') &&
      !markup.includes('Cần bạn 1') &&
      markup.includes(viStrings['noti.empty_title']),
    markup.slice(0, 300),
  );
  check(
    'Đọc hết có gửi lên server',
    requestLog.some(([url, body]) => url === '/inbox/read' && String(body).includes('"all":true')),
  );
  check(
    'sau khi bấm có một dòng báo đã đọc bao nhiêu tin',
    markup.includes('class="noti-flash"') &&
      markup.includes(viStrings['noti.read_done'].replace('{count}', '1')),
    markup.slice(0, 200),
  );
  check('vẫn xem lại được các tin đã đọc', markup.includes('data-noti-xemdadoc'));
  check(
    'tin chung cũng thành đã đọc và không hiện nữa',
    !markup.includes('Tin 1'),
    markup.slice(0, 200),
  );

  // ----- Những đường bấm mà trang giả không bấm được: dò mã nguồn -----
  check(
    'Xoá trong menu ... gọi /inbox/delete',
    /postJson\('\/inbox\/delete'/.test(notificationsSrc) &&
      /else if \(action === 'delete'\) api\.xoaThu\(it\);/.test(bellPanelSrc),
  );
  check(
    'Ẩn tin tức trong menu ... giấu hẳn tin đó trên máy này',
    /function hideNews\(id\)/.test(notificationsSrc) &&
      /anTin: hideNews/.test(notificationsSrc) &&
      /S\.an\.has\(String\(x\.id\)\)/.test(bellPanelSrc) &&
      /else if \(action === 'hide'\) api\.anTin\(it\.id\);/.test(bellPanelSrc),
  );
  check(
    'Enter chỉ mở tin khi đúng dòng tin đang được chọn, không phải nút ... bên trong',
    /e\.target !== row/.test(bellPanelSrc),
  );
  check(
    'Có ích / Không cần báo vẫn gửi về Naota Core qua /inbox/react',
    /api\.guiPhanHoi\(it, action\)/.test(bellPanelSrc) &&
      /'\/inbox\/react'/.test(notificationsSrc) &&
      /data-pa="' \+\s+action/.test(bellPanelSrc) &&
      /menuItem\('needed', 'bell'/.test(bellPanelSrc) &&
      /menuItem\('not_needed', 'bell-off'/.test(bellPanelSrc),
  );
  check(
    'Không cần báo cũng đánh dấu đã đọc nên thẻ rời danh sách',
    /if \(body\.axis === 'not_needed'\) \{[\s\S]{0,200}item\.read = true;/.test(notificationsSrc),
  );

  const requiredKeys = [
    'noti.dismiss',
    'noti.show_read',
    'noti.hide_read',
    'noti.empty_title',
    'noti.mk_useful',
    'noti.mk_mute',
  ];
  for (const key of requiredKeys) {
    check('chữ ' + key + ' có ở cả tiếng Việt và tiếng Anh', !!viStrings[key] && !!enStrings[key]);
  }

  console.log('');
  if (failures.length) {
    console.log('FAIL - test_chuong_an_da_doc: ' + failures.length);
    process.exit(1);
  }
  console.log('OK - test_chuong_an_da_doc: all pass');
})();
