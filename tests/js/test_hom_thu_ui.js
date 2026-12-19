/* Hòm thư trên navbar + công tắc thông báo đẩy.

       node tests/js/test_hom_thu_ui.js

   Yêu cầu: làm hòm thư và thông báo đẩy trình duyệt, bấm vào thông báo
   thì QUAY VỀ hội thoại của phần chat.

   Mấy chỗ dễ làm sai mà file này khoá lại:

   1. Bấm một mẩu thư phải mở ĐÚNG hội thoại cũ (`NaotaSessions.open`), không phải mở hội
      thoại mới - toàn bộ ngữ cảnh nằm ở hội thoại cũ, hỏi tiếp ở chỗ khác là kể lại từ đầu.
   2. Đã-đọc của thư riêng nằm ở SERVER (`/inbox/read`), không phải localStorage như tin
      chung: điện thoại và máy tính phải đếm giống nhau.
   3. Không bao giờ xin quyền thông báo lúc tải trang. Trình duyệt coi lời xin không do
      người dùng bấm là spam và chặn vĩnh viễn miền đó.
   4. Service worker phải phục vụ từ GỐC site. Đặt ở /static/sw.js thì phạm vi chỉ là
      /static/*, tức là không nhận được push cho trang chủ.
*/
const fs = require('fs');
const path = require('path');

const root = path.join(__dirname, '..', '..');
const read = (p) => fs.readFileSync(path.join(root, p), 'utf8');
const html = read('dashboard/index.html');
const noti = read('dashboard/notifications.js');
const push = read('dashboard/push.js');
const sw = read('dashboard/sw.js');
const app = read('dashboard/app.js');
const css = read('dashboard/style.css');
const main = read('server/main.py');
// dời chữ tiếng Việt vào từ điển i18n, nên câu chữ phải tra ở đây chứ không
// còn nằm literal trong .js nữa.
const VI = JSON.parse(read('dashboard/i18n/vi.json'));

let fails = [];
function check(name, cond, extra) {
  console.log(
    (cond ? 'ok   ' : 'FAIL ') + name + (cond || extra === undefined ? '' : '  [' + extra + ']'),
  );
  if (!cond) fails.push(name);
}

// ---- 1. Một danh sách, một nút lọc (thay cho hai tab) ----
check(
  'panel có nút lọc và menu lọc',
  html.indexOf('id="notiFilterBtn"') !== -1 && html.indexOf('id="notiFilterMenu"') !== -1,
);
check('tiêu đề panel có ô đếm chưa đọc', html.indexOf('id="notificationCount"') !== -1);
check('thư riêng lấy từ /inbox', noti.indexOf("fetch('/inbox?limit=") !== -1);
check('tin chung vẫn lấy từ /notifications như cũ', noti.indexOf("fetch('/notifications',") !== -1);
check(
  'chấm đỏ trên chuông đếm CẢ HAI tầng',
  /var total = unreadNews\(\)\.length \+ state\.thuChuaDoc/.test(noti),
);

// ---- 2. Bấm thư = quay về hội thoại cũ ----
check(
  'CANARY: mở thư gọi NaotaSessions.open (quay về hội thoại đã hỏi)',
  /window\.NaotaSessions\.open\(item\.session_id\)/.test(noti),
);
check('CANARY: KHÔNG mở hội thoại mới khi đọc thư', noti.indexOf('NaotaSessions.new()') === -1);
check(
  'thư không gắn hội thoại thì mở trong Naota Core (chép sang đó một lần, kèm nguồn)',
  /hidePanel\(\);\s*if \(!item\.session_id\) \{\s*askCore\('inbox', item\.id\);\s*return;\s*\}/.test(
    noti,
  ),
);

// ---- 3. Đã-đọc nằm ở server ----
check('đánh dấu đã đọc gọi /inbox/read', noti.indexOf("postJson('/inbox/read', body)") !== -1);
check(
  'CANARY: đọc tất cả ở tab thư riêng đi qua API, không chỉ tô lại màu',
  /sendInboxRead\(\{ all: true \}\)/.test(noti),
);
check(
  'mở một hội thoại thì thư của nó tự đánh dấu đã đọc (chống đếm hai lần)',
  /sendInboxRead\(\{ session_id: sid \}\)/.test(noti) &&
    /window\.NaotaInbox\.docPhien\(sessId\)/.test(app),
);
check(
  'server có đủ ba lối đánh dấu (một mẩu / cả hội thoại / tất cả)',
  main.indexOf('inbox.doc_het()') !== -1 &&
    main.indexOf('inbox.doc_theo_phien(') !== -1 &&
    main.indexOf('inbox.danh_dau_doc(') !== -1,
);

// ---- 4. Chấm đỏ cập nhật sống qua WebSocket ----
check("app.js xử lý sự kiện 'inbox' từ WebSocket", /pkt\.type === 'inbox'/.test(app));
check(
  'thư của hội thoại ĐANG mở thì đánh dấu đọc luôn, còn lại chỉ làm tươi chuông',
  /chatId === activeSid\) window\.NaotaInbox\.docPhien\(chatId\)/.test(app),
);

// ---- 5. Thông báo đẩy: không tự ý xin quyền ----
check(
  'CANARY: chỉ xin quyền TRONG hàm bat() (do người dùng bấm), không gọi lúc tải trang',
  (push.match(/Notification\.requestPermission\(\)/g) || []).length === 1,
);
const iBat = push.indexOf('async function bat()');
const iXin = push.indexOf('Notification.requestPermission()');
check('CANARY: lời xin quyền nằm bên trong bat()', iXin > iBat && iBat !== -1);
check(
  'tự nối lại chỉ khi ĐÃ được cấp quyền từ trước',
  /Notification\.permission !== ["']granted["']( \|\| \w+\(\))?\) return;[\s\S]{0,120}setTimeout/.test(
    push,
  ),
);
check(
  'ẩn nút + nói lý do khi không phải secure context (http trần)',
  /isSecureContext/.test(push) && /https/.test(push),
);
check(
  'nút hỏng thì GIỮ lý do trên màn hình, không vẽ đè bằng ghi chú mặc định',
  /drawPushBox\(result\.ok \? '' : result\.error/.test(noti) &&
    /async function drawPushBox\(errorText\)/.test(noti),
);

// ---- 5b. Đẩy tới MỌI thiết bị, và nói rõ máy nào hỏng ----
// Lỗi thật đã gặp: bấm Gửi thử trên điện thoại thì máy tính hiện thông báo còn
// điện thoại không - mà màn hình vẫn báo "đã gửi" vì CÓ máy nhận được.
check(
  'CANARY: Gửi thử đọc kết quả theo TỪNG thiết bị, không chỉ cờ ok chung',
  /\.devices \|\| \[\]/.test(push) && /failed\[0\]|failed\.length/.test(push),
);
// Hai vế, vì chữ đã vào từ điển i18n: giao diện phải TRUYỀN số máy vào khoá, và
// khoá đó phải thật sự in số ra ({count}) chứ không phải một câu "đã gửi" chung chung.
check(
  "báo đủ mấy máy nhận được chứ không nói 'đã gửi' chung chung",
  /window\.t\('noti\.push_test_ok', \{ count: result\.so/.test(noti) &&
    /\{count\}/.test(VI['noti.push_test_ok'] || '') &&
    /thiết bị/.test(VI['noti.push_test_ok'] || ''),
);
// Hai vế, cùng lý do: tên dịch vụ phải được truyền vào khoá, và khoá phải in nó ra ({dv}).
check(
  'nêu ĐÍCH DANH dịch vụ đẩy đang hỏng',
  /window\.t\(["']push\.err_dv_khong_nhan["'], \{ dv: first\.dich_vu \}\)/.test(push) &&
    /\{dv\}/.test(VI['push.err_dv_khong_nhan'] || '') &&
    /không nhận được/.test(VI['push.err_dv_khong_nhan'] || ''),
);
check('ô công tắc nói số thiết bị đang nhận', /NaotaPush\.thietBi\(\)/.test(noti));
check(
  'server trả danh sách thiết bị kèm lỗi lần gửi gần nhất',
  main.indexOf('"loi_lan_cuoi"') !== -1 && main.indexOf('"devices": per_device') !== -1,
);

// ---- 6. Service worker phục vụ từ GỐC site ----
check(
  'CANARY: server có route /sw.js riêng (không để ở /static/)',
  /@app\.get\("\/sw\.js"\)/.test(main),
);
check('trả kèm Service-Worker-Allowed: /', main.indexOf('"Service-Worker-Allowed": "/"') !== -1);
check(
  'client đăng ký đúng /sw.js với scope /',
  /register\(["']\/sw\.js["'], \{ scope: ["']\/["'] \}\)/.test(push),
);
check(
  'sw.js có handler push + notificationclick',
  /addEventListener\(["']push["']/.test(sw) && /addEventListener\(["']notificationclick["']/.test(sw),
);
check(
  'CANARY: bấm thông báo thì FOCUS tab Naota đang mở, không đẻ tab thứ hai',
  sw.indexOf('c.focus()') !== -1 && sw.indexOf('matchAll') !== -1,
);
// một ngoại lệ HẸP (đã chốt, giai đoạn 3 hiệu năng): chỉ trang "/" và từ điển i18n, LUÔN hỏi
// máy chủ trước, bản đã giữ chỉ dùng khi máy chủ không với tới được. Hành vi chạy thật ở test_hieu_nang_gd3.js.
check(
  'sw.js không cache gì ngoài đường lùi hẹp: chỉ "/" và i18n, luôn hỏi máy chủ trước (tránh phục vụ bản cũ sau khi cập nhật)',
  sw.includes("if (req.mode === 'navigate' && u.pathname === '/') return u.origin + '/';") &&
    sw.includes('/^\\/static\\/i18n\\/[a-z]{2,3}\\.json$/') &&
    sw.includes('if (DICTIONARY.test(u.pathname)) return u.origin + u.pathname;') &&
    sw.indexOf('fresh = await fetch(request);') > 0 &&
    sw.indexOf('fresh = await fetch(request);') < sw.indexOf('caches.match(key)') &&
    (sw.match(/event\.respondWith\(/g) || []).length === 1,
);

// ---- 7. Đường về từ thông báo hệ điều hành ----
check('push mang tham số mo_thu để về đúng mẩu thư', main.indexOf('mo_thu=') !== -1);
check('client đọc mo_thu rồi mở đúng thư đó', noti.indexOf("get('mo_thu')") !== -1);
check('xoá tham số khỏi URL để F5 không mở lại', /history\.replaceState/.test(noti));

// ---- 7b. Thư của TRỢ LÝ / QUY TRÌNH mở ở trang Cộng sự ----
// Đổ nó vào khung chat của bộ não chính thì hai chuyện xảy ra cùng lúc: người dùng nhìn một
// đoạn chat với trợ lý trên màn Naota mà không hiểu vì sao, và phiên đang mở trở thành phiên
// của trợ lý nên tin gõ tiếp bay thẳng vào đó - đúng lỗi đã chữa cho đường rời
// trang, hòm thư mở lại nó bằng một cửa khác.
const ws = read('dashboard/workspace.js');
check(
  'server ghi KÊNH của hội thoại vào mẩu thư',
  /session = get_store\(\)\.get_session\(sid\) or \{\}\s*\n\s*session_channel = str\(session\.get\("channel"\)/.test(main) &&
    /channel=session_channel/.test(main),
);
check('client nhận ra thư của cộng sự qua kênh', /\^\(agent\|workflow\):\(\.\+\)\$/.test(noti));
check(
  'thư của cộng sự mở bằng trang Cộng sự, kèm ĐÚNG mã hội thoại',
  /NaotaWorkspace\.openCommand\(partner\.kind, partner\.slug, item\.session_id\)/.test(noti),
);
check(
  'CANARY: thư thường vẫn mở bằng NaotaSessions.open như cũ',
  /NaotaSessions\.open\(item\.session_id\)/.test(noti),
);
check(
  'openCommand nhận mã hội thoại và chuyển tiếp xuống openChat',
  /openCommand: requestOpen,/.test(ws) &&
    /function requestOpen\(kind, slug, sessionId\)/.test(ws) &&
    /openChat\(entry, false, request\.sid\)/.test(ws),
);
check(
  'openChat mở ĐÚNG hội thoại được chỉ định, không lấy cuộc gần nhất',
  /async function openChat\(entry, forceNew, pickedSession\)/.test(ws) &&
    /pickedSession \|\| forceNew\s*\? \{ id: pickedSession \|\| null,/.test(ws) &&
    /: await findSession\(entry, isCurrent\)/.test(ws),
);

// Chạy THẬT hàm moThu với DOM giả: regex chỉ nói mã có mặt, không nói nó rẽ đúng nhánh.
{
  const vm = require('node:vm');
  const doan = noti.slice(
    noti.indexOf('\tfunction partnerOf(item)'),
    noti.indexOf('\tasync function sendReaction(item, axis)'),
  );
  const goi = [];
  const ctx = {
    sendInboxRead: () => ({ then: () => {} }),
    redraw() {},
    hidePanel() {},
    window: {
      NaotaWorkspace: { openCommand: (loai, slug, sid) => goi.push(['ws', loai, slug, sid]) },
      NaotaSessions: { open: (sid) => goi.push(['chat', sid]) },
    },
  };
  ctx.Alpine = { store: () => ({ active: 'kanban', go: (p) => goi.push(['nav', p]) }) };
  ctx.window.Alpine = ctx.Alpine;
  vm.createContext(ctx);
  vm.runInContext(doan, ctx);

  ctx.openInboxItem({ id: '1', session_id: 's-cs', channel: 'workflow:gui-zalo' });
  check(
    'CHẠY THẬT: thư của quy trình đi thẳng sang trang Cộng sự',
    JSON.stringify(goi) === JSON.stringify([['ws', 'workflow', 'gui-zalo', 's-cs']]),
    goi,
  );

  goi.length = 0;
  ctx.openInboxItem({ id: '2', session_id: 's-thuong', channel: 'web' });
  check(
    'CHẠY THẬT: thư thường vẫn về khung chat chính',
    goi.some((x) => x[0] === 'chat' && x[1] === 's-thuong'),
    goi,
  );

  goi.length = 0;
  ctx.openInboxItem({ id: '3', session_id: 's-cu' });
  check(
    'CANARY: thư CŨ (chưa có trường kênh) vẫn mở như trước, không rơi vào khoảng không',
    goi.some((x) => x[0] === 'chat' && x[1] === 's-cu'),
    goi,
  );

  goi.length = 0;
  ctx.window.NaotaWorkspace = null;
  ctx.openInboxItem({ id: '4', session_id: 's-cs2', channel: 'agent:ke-toan' });
  check(
    'CANARY: chưa nạp module Cộng sự thì lui về khung chat chứ không nuốt cú bấm',
    goi.some((x) => x[0] === 'chat' && x[1] === 's-cs2'),
    goi,
  );
}

// ---- 7c. Loop chạy trót lọt thì KHÔNG rung chuông ----
// Loop 15 phút một vòng mà vòng nào cũng đẩy một thông báo lên điện thoại thì người dùng tắt
// hẳn thông báo, và cái đáng báo (loop hỏng, loop tự tạm dừng) mất theo.
const si = read('server/self_improve.py');
check('loop báo kèm cờ quiet cho vòng chạy sạch', /quiet=not \(failed or paused_now\)/.test(si));

// ---- 8. CSS + cache-bust ----
check(
  'có style cho nút lọc và ô công tắc push',
  css.indexOf('.noti-filter-btn') !== -1 && css.indexOf('.noti-push') !== -1,
);
check(
  'mỗi loại thư có màu riêng',
  ['.c-need', '.c-done', '.c-remind', '.c-news'].every((c) => css.indexOf(c + ' { --cat:') !== -1),
);
const v = (f) =>
  Number((html.match(new RegExp(f.replace(/[.\-]/g, '\\$&') + '\\?v=(\\d+)')) || [])[1] || 0);
check('push.js được nạp', html.indexOf('/static/push.js?v=') !== -1);
check('notifications.js đã bump ?v= (>= 3)', v('notifications.js') >= 3, v('notifications.js'));
check('app.js đã bump ?v= (>= 95)', v('app.js') >= 95, v('app.js'));
check('style.css đã bump ?v= (>= 71)', v('style.css') >= 71, v('style.css'));

console.log();
if (fails.length) {
  console.log('THAT BAI ' + fails.length + ': ' + fails.join(', '));
  process.exit(1);
}
console.log('OK - test_hom_thu_ui: tat ca pass');
