/* Sau khi trình duyệt tạm dừng tab rồi mở lại: Naota về đúng trang đang làm và đúng phiên của
   cộng sự, còn hội thoại đang hiện thì không bị dựng lại vô cớ. */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const readDashboard = (file) => fs.readFileSync(path.join(dashboardDir, file), 'utf8');
const consoleJs = readDashboard('console.js');
const workspaceJs = readDashboard('workspace.js');
const appJs = readDashboard('app.js');

// Cắt nguyên một hàm khai báo ở mức thụt `indent`: từ dòng "function tên(" tới dấu "}" đầu tiên
// cùng mức thụt.
function extractFunction(source, name, indent = '  ') {
  const start = source.indexOf(indent + 'function ' + name + '(');
  assert.ok(start >= 0, 'missing ' + name);
  const end = source.indexOf('\n' + indent + '}', start);
  assert.ok(end > start, 'unterminated ' + name);
  return source.slice(start, end + indent.length + 2);
}
const extractAll = (source, names, indent = '\t') =>
  names.map((name) => extractFunction(source, name, indent)).join('\n');

function memoryStorage(seed = {}) {
  const data = { ...seed };
  return {
    getItem: (key) => (Object.hasOwn(data, key) ? data[key] : null),
    setItem: (key, value) => {
      data[key] = String(value);
    },
    data,
  };
}

// ----- Trang mở lại sau khi khởi động -----
// Lần đầu mở là trang đồ thị (home). Chỉ chat và workspace mới được nhớ làm trang mở lần sau.
function checkRestoredPage(seed, expected) {
  const localStorage = memoryStorage(seed);
  const navStore = { active: 'home' };
  const renderedPages = [];
  const bodyClasses = new Set();
  const sandbox = {
    localStorage,
    Alpine: { store: () => navStore },
    RAIL_BY_ID: { home: {}, chat: {}, workspace: {}, settings: {} },
    TRANG_GOP: { agents: 'workspace' },
    TRANG_CUOI_KEY: 'naota_last_page',
    document: {
      body: {
        classList: {
          toggle: (name, on) => (on ? bodyClasses.add(name) : bodyClasses.delete(name)),
        },
      },
    },
    window: {},
    renderPage: (pageId) => renderedPages.push(pageId),
    refreshModelUi() {},
    parkQuickSet() {},
    recomputeGraph() {},
    _pageLeave: null,
  };
  vm.createContext(sandbox);
  vm.runInContext(extractAll(consoleJs, ['navigateTo', 'khoiPhucTrang']), sandbox);
  const lastPage = () => localStorage.data.naota_last_page;

  sandbox.khoiPhucTrang();
  assert.equal(navStore.active, expected);
  assert.equal(renderedPages.at(-1), expected === 'home' ? undefined : expected);
  assert.equal(bodyClasses.has('in-console'), expected !== 'home');

  sandbox.navigateTo('chat');
  assert.equal(lastPage(), 'chat');
  sandbox.navigateTo('settings');
  assert.equal(lastPage(), 'chat', 'mở Cài đặt không được thay chỗ hội thoại vừa xem');
  sandbox.khoiPhucTrang();
  assert.equal(navStore.active, 'chat');

  for (const pageId of ['workspace', 'settings', 'home']) sandbox.navigateTo(pageId);
  assert.equal(lastPage(), 'workspace');
  sandbox.khoiPhucTrang();
  assert.equal(
    navStore.active,
    'workspace',
    'đồ thị hay Cài đặt không được thay chỗ trợ lý vừa xem',
  );
}

const restoreCases = [
  [{}, 'home'],
  [{ naota_last_page: 'chat' }, 'chat'],
  [{ naota_last_page: 'workspace' }, 'workspace'],
  [{ naota_last_page: 'agents' }, 'workspace'],
  [{ naota_last_page: 'settings' }, 'home'],
  [{ naota_last_page: 'home' }, 'home'],
  [{ naota_last_page: 'not-a-page' }, 'home'],
];
for (const [seed, expected] of restoreCases) checkRestoredPage(seed, expected);

// ----- Phiên của trợ lý -----
// Hội thoại đang chọn của một trợ lý có thể cũ hơn hội thoại mới nhất. Mở lại workspace phải
// dùng đúng id đó, đồng thời nhớ id hội thoại chính để còn đường quay về.
{
  const savedView = {
    brain: 'brain-a',
    kind: 'agent',
    slug: 'writer',
    sessionId: 'older-chat',
    mainSessionId: 'main-chat',
  };
  const localStorage = memoryStorage({ naota_workspace_view: JSON.stringify(savedView) });
  let openedWith = null;
  const sandbox = {
    localStorage,
    brainKey: () => 'brain-a',
    SPOT_STORE: 'naota_workspace_view',
    view: { loai: 'agent', chon: { agent: 'writer', workflow: 'review' }, sessionCuaPhien: {} },
    mainChatBefore: null,
    currentList: () => [{ slug: 'writer' }],
    selectedItem: () =>
      sandbox.currentList().find((item) => item.slug === sandbox.view.chon[sandbox.view.loai]),
    drawList() {},
    openChat: (...args) => {
      openedWith = args;
    },
    window: { NaotaSessions: { current: () => 'older-chat' } },
  };
  vm.createContext(sandbox);
  vm.runInContext(
    extractAll(workspaceJs, ['readSpot', 'saveSpot', 'rememberMainChat', 'openDefault']),
    sandbox,
  );
  sandbox.rememberMainChat();
  sandbox.openDefault();
  assert.equal(sandbox.mainChatBefore, 'main-chat');
  assert.equal(openedWith[2], 'older-chat');

  sandbox.saveSpot('selected-older');
  assert.deepEqual(JSON.parse(localStorage.data.naota_workspace_view), {
    ...savedView,
    sessionId: 'selected-older',
  });

  // Chuyển sang một cộng sự khác: không được mở nhầm hội thoại của trợ lý kia.
  sandbox.view.loai = 'workflow';
  sandbox.currentList = () => [{ slug: 'review' }];
  sandbox.openDefault();
  assert.equal(openedWith[2], null, 'cộng sự khác mở nhầm hội thoại của trợ lý');
}

// ----- Quay lại app khi socket vẫn sống -----
// Socket còn sống thì sự kiện chat đã tới trang trong lúc tab nằm trong bộ nhớ. Quay về từ app
// khác không được dựng lại phần hội thoại đang có trên trang.
{
  const counts = { reloads: 0, syncChecks: 0, pings: 0, drops: 0 };
  let unackedOverdue = false;
  const sandbox = {
    pageHiddenAt: Date.now() - 30000,
    chatSocket: { readyState: 1 },
    WebSocket: { OPEN: 1 },
    activeSid: 'main-chat',
    turns: {},
    dialSocket() {},
    loadSession() {
      counts.reloads++;
    },
    // Socket trông còn sống vẫn hỏi server tin cuối (rẻ), chỉ tải lại khi thấy lệch.
    syncIfDrifted() {
      counts.syncChecks++;
    },
    // Socket trông còn sống thì hỏi ngay xem nó còn sống thật không.
    pingServer() {
      counts.pings++;
    },
    unackedLate: () => unackedOverdue,
    discardDeadSocket() {
      counts.drops++;
    },
  };
  vm.createContext(sandbox);
  vm.runInContext(extractFunction(appJs, 'resumeAfterSleep', ''), sandbox);
  const resumeAfter = (awayMs) => {
    sandbox.pageHiddenAt = Date.now() - awayMs;
    sandbox.resumeAfterSleep(false);
  };

  resumeAfter(30000);
  assert.equal(counts.reloads, 0, 'hội thoại đang sống bị dựng lại khi quay về');
  assert.equal(counts.syncChecks, 1, 'socket trông còn sống vẫn phải được hỏi tin cuối');
  assert.equal(counts.pings, 1, 'socket trông còn sống phải được ping ngay, không đợi 30 giây');

  sandbox.chatSocket.readyState = 3;
  resumeAfter(30000);
  assert.equal(counts.reloads, 1, 'mất kết nối thì vẫn phải lấy lại các sự kiện bị lỡ');
  assert.equal(counts.pings, 1, 'socket đã đóng thì nối lại, không ping');

  // Một tin gửi trước khi vuốt ra ngoài mà chưa được xác nhận nghĩa là socket đã chết giữa
  // chừng. Quay lại app, dù chỉ ngủ một lát, phải bỏ socket ngay để `hello` gửi lại tin.
  sandbox.chatSocket.readyState = 1;
  unackedOverdue = true;
  resumeAfter(3000);
  assert.equal(counts.drops, 1, 'tin chưa được xác nhận mà quay về không bỏ socket');
  assert.equal(counts.reloads, 1, 'bỏ socket thì để hello lo việc đồng bộ lại');

  // Khách báo 17/11/2026: khoá màn hình khi Naota đang trả lời; mở lại thì trang vẫn tưởng lượt
  // đó đang chạy nên phép hỏi tin cuối đứng ngoài, và câu trả lời không bao giờ tới. Phải nối
  // lại ngay.
  unackedOverdue = false;
  sandbox.turns['main-chat'] = { running: true };
  const syncChecksBefore = counts.syncChecks;
  resumeAfter(60000);
  assert.equal(counts.drops, 2, 'lượt trang tưởng còn chạy thì quay về phải nối lại socket');
  assert.equal(
    counts.syncChecks,
    syncChecksBefore,
    'phép hỏi tin cuối để cho hello, vì hello biết lượt nào thật sự đang chạy',
  );
  assert.equal(counts.reloads, 1, 'chưa có hello thì chưa dựng lại hội thoại');

  // Chuyển app một chốc thì để yên mọi thứ.
  resumeAfter(3000);
  assert.equal(counts.drops, 2, 'đi vắng vài giây không được nối lại');
}

console.log('OK - khoi phuc trang dang lam va phien tro ly');
