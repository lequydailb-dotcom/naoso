// Lệnh cuộn phải trúng khung người dùng đang nhìn (BUG-001).
//
//     node tests/js/test_cuon_dung_khung.js
//
// Lệnh `scroll` từng luôn nhắm vào #chatArea. Đang ở trang Tự học hay Việc định kỳ mà bảo "cuộn
// xuống dưới" thì danh sách đứng yên, còn khung chat bên cạnh lại nhảy. Kiểu lỗi này soi chuỗi
// không bắt được, nên test nạp ui-actions.js thật với một DOM giả rồi gọi handle() để xem node
// nào thực sự bị cuộn.
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');

const failures = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failures.push(label);
}

// Bảng id -> phần tử mà document.getElementById trả về, và các khung ui_result đã gửi lên.
let elementsById = {};
let sentFrames = [];

// Phần tử giả. `scrolledTo` ghi lại vị trí top của lần scrollTo cuối, null là chưa cuộn.
function box({ height = 0, viewport = 0, overflowY = 'auto', children = [], visible = true } = {}) {
  const el = {
    scrollHeight: height,
    clientHeight: viewport,
    scrollTop: 0,
    scrolledTo: null,
    overflowY,
    getClientRects: () => (visible ? [{}] : []),
    querySelectorAll: () => children,
    scrollTo(options) {
      el.scrolledTo = options.top;
    },
  };
  return el;
}
const hiddenBox = () => box({ visible: false });

global.document = {
  getElementById: (id) => elementsById[id] || null,
  body: { scrollHeight: 5000 },
};
global.window = {
  t: (key) => key,
  getComputedStyle: (el) => ({ overflowY: el.overflowY || 'auto' }),
  scrollTo: (options) => {
    global.window.documentScrolledTo = options.top;
  },
  NaotaWsSend: (frame) => sentFrames.push(frame),
  NaotaSessions: { current: () => '' },
};

const uiActionsModule = require(path.join(repoRoot, 'dashboard', 'ui-actions.js'));
const uiActions = global.window.NaotaUiActions;

// Gửi lệnh cuộn tới `target`, trả về khung kết quả đầu tiên gửi lên máy chủ.
async function scroll(target) {
  sentFrames = [];
  global.window.documentScrolledTo = null;
  await uiActions.handle({ id: 'x', action: 'scroll', target: target });
  return sentFrames[0] || {};
}

// Một trang nội dung đang mở, có thân trang và khung chat bên cạnh.
function openPageLayout() {
  const chat = box({ height: 3000, viewport: 500 });
  const pageBody = box({ height: 4000, viewport: 600 });
  elementsById = { cview: box({ children: [pageBody] }), cviewBody: pageBody, chatArea: chat };
  return { chat, pageBody };
}

async function pageOpenScrollsPage() {
  const { chat, pageBody } = openPageLayout();
  const reply = await scroll('bottom');
  check('đang mở trang nội dung: thân trang được cuộn', pageBody.scrolledTo === 4000);
  check('đang mở trang nội dung: khung chat đứng yên', chat.scrolledTo === null);
  check('trả lời đúng là đã cuộn trang', reply.ok === true && reply.detail === 'ui.scroll_page');
}

async function cockpitScrollsChat() {
  const chat = box({ height: 3000, viewport: 500 });
  elementsById = {
    cview: hiddenBox(),
    cviewBody: box({ height: 4000, viewport: 600 }),
    chatArea: chat,
  };
  const reply = await scroll('bottom');
  check(
    'màn chính (cview ẩn): cuộn khung chat',
    chat.scrolledTo === 3000 && reply.detail === 'ui.scroll_chat',
  );
}

// Nói rõ "khung chat" thì cuộn chat, kể cả khi đang mở trang.
async function explicitChatTarget() {
  const { chat, pageBody } = openPageLayout();
  await scroll('chat_top');
  check(
    'chat_top: khung chat lên đầu, thân trang không đụng',
    chat.scrolledTo === 0 && pageBody.scrolledTo === null,
  );
}

// Trang dán sát mép (.cview-flush): thân trang tắt cuộn, khung con bên trong mới cuộn được.
async function flushPagePicksTallestChild() {
  const tallInner = box({ height: 9000, viewport: 700 });
  const smallInner = box({ height: 300, viewport: 100 });
  const pageBody = box({
    height: 600,
    viewport: 600,
    overflowY: 'hidden',
    children: [smallInner, tallInner],
  });
  elementsById = {
    cview: box({ children: [pageBody] }),
    cviewBody: pageBody,
    chatArea: box({ height: 3000, viewport: 500 }),
  };
  await scroll('page_bottom');
  check(
    'trang sát mép: cuộn khung con cao nhất',
    tallInner.scrolledTo === 9000 && smallInner.scrolledTo === null,
  );
}

// Bắt buộc cuộn trang mà không có trang nào: nói thật là không làm được, không lén cuộn chat.
async function pageTargetWithoutPage() {
  elementsById = {
    cview: hiddenBox(),
    cviewBody: box(),
    chatArea: box({ height: 3000, viewport: 500 }),
  };
  const reply = await scroll('page_bottom');
  check(
    'page_bottom mà không có trang: báo không làm được',
    reply.ok === false && reply.detail === 'ui.scroll_no_page',
  );
}

// Không khung nào cuộn được thì cuộn cả tài liệu.
async function nothingScrollableUsesWindow() {
  elementsById = {
    cview: hiddenBox(),
    cviewBody: box(),
    chatArea: box({ height: 100, viewport: 500 }),
  };
  const reply = await scroll('bottom');
  check(
    'không khung nào cuộn được: cuộn cả tài liệu',
    reply.ok === true &&
      reply.detail === 'ui.scroll_window' &&
      global.window.documentScrolledTo === 5000,
  );
}

// Trang Trò chuyện đặt thẳng #chatArea vào khung nội dung: vẫn cuộn đúng, và gọi tên là khung
// chat chứ không phải "nội dung trang".
async function chatPageNamesChat() {
  const chat = box({ height: 3000, viewport: 500 });
  elementsById = {
    cview: box({ children: [chat] }),
    cviewBody: box({ overflowY: 'hidden', children: [chat] }),
    chatArea: chat,
  };
  const reply = await scroll('bottom');
  check(
    'trang Trò chuyện: cuộn khung chat và gọi đúng tên',
    chat.scrolledTo === 3000 && reply.detail === 'ui.scroll_chat',
  );
}

// Danh sách đích cuộn ở dashboard và ở máy chủ phải giống hệt nhau.
function scrollTargetsInSync() {
  const targetsPy = fs.readFileSync(path.join(repoRoot, 'server', 'ui_targets.py'), 'utf8');
  const tuple = targetsPy.match(/SCROLL_TARGETS = \(([\s\S]*?)\)/);
  const serverTargets = tuple
    ? tuple[1]
        .split(',')
        .map((item) => item.trim().replace(/^"|"$/g, ''))
        .filter(Boolean)
    : [];
  check(
    'SCROLLS trong ui-actions khớp SCROLL_TARGETS trong ui_targets.py',
    JSON.stringify(serverTargets) === JSON.stringify(uiActionsModule.SCROLLS),
  );
}

async function main() {
  await pageOpenScrollsPage();
  await cockpitScrollsChat();
  await explicitChatTarget();
  await flushPagePicksTallestChild();
  await pageTargetWithoutPage();
  await nothingScrollableUsesWindow();
  await chatPageNamesChat();
  scrollTargetsInSync();

  if (failures.length) {
    console.log('\nFAIL: ' + failures.length + ' ' + JSON.stringify(failures));
    process.exit(1);
  }
  console.log('\nOK - cuon dung khung');
}

main();
