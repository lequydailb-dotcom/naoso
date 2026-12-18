/* Khoi phuc trang va phien cong su sau khi trinh duyet dung lai tab. */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.join(__dirname, '..', '..');
const consoleJs = fs.readFileSync(path.join(root, 'dashboard', 'console.js'), 'utf8');
const workspaceJs = fs.readFileSync(path.join(root, 'dashboard', 'workspace.js'), 'utf8');
const appJs = fs.readFileSync(path.join(root, 'dashboard', 'app.js'), 'utf8');
function fn(src, name, indent = '  ') {
  const start = src.indexOf(indent + 'function ' + name + '(');
  assert.ok(start >= 0, 'missing ' + name);
  const end = src.indexOf('\n' + indent + '}', start);
  assert.ok(end > start, 'unterminated ' + name);
  return src.slice(start, end + indent.length + 2);
}
function storage(seed = {}) {
  const data = { ...seed };
  return {
    getItem: (k) => (Object.hasOwn(data, k) ? data[k] : null),
    setItem: (k, v) => {
      data[k] = String(v);
    },
    data,
  };
}

// First launch opens the graph. Only chat/workspace can become the next launch target.
function navCase(seed, expected) {
  const localStorage = storage(seed);
  const route = { active: 'home' };
  const rendered = [];
  const classes = new Set();
  const ctx = {
    localStorage,
    Alpine: { store: () => route },
    RAIL_BY_ID: { home: {}, chat: {}, workspace: {}, settings: {} },
    TRANG_GOP: { agents: 'workspace' },
    TRANG_CUOI_KEY: 'naota_last_page',
    document: {
      body: {
        classList: {
          toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)),
        },
      },
    },
    window: {},
    renderPage: (id) => rendered.push(id),
    refreshModelUi() {},
    parkQuickSet() {},
    recomputeGraph() {},
    _pageLeave: null,
  };
  vm.createContext(ctx);
  vm.runInContext(
    fn(consoleJs, 'navigateTo', '\t') + '\n' + fn(consoleJs, 'khoiPhucTrang', '\t'),
    ctx,
  );
  ctx.khoiPhucTrang();
  assert.equal(route.active, expected);
  assert.equal(rendered.at(-1), expected === 'home' ? undefined : expected);
  assert.equal(classes.has('in-console'), expected !== 'home');
  ctx.navigateTo('chat');
  assert.equal(localStorage.data.naota_last_page, 'chat');
  ctx.navigateTo('settings');
  assert.equal(
    localStorage.data.naota_last_page,
    'chat',
    'settings must not replace last conversation',
  );
  ctx.khoiPhucTrang();
  assert.equal(route.active, 'chat');
  ctx.navigateTo('workspace');
  ctx.navigateTo('settings');
  ctx.navigateTo('home');
  assert.equal(localStorage.data.naota_last_page, 'workspace');
  ctx.khoiPhucTrang();
  assert.equal(route.active, 'workspace', 'graph/settings must not replace last assistant');
}
navCase({}, 'home');
navCase({ naota_last_page: 'chat' }, 'chat');
navCase({ naota_last_page: 'workspace' }, 'workspace');
navCase({ naota_last_page: 'agents' }, 'workspace');
navCase({ naota_last_page: 'settings' }, 'home');
navCase({ naota_last_page: 'home' }, 'home');
navCase({ naota_last_page: 'not-a-page' }, 'home');

// An assistant's selected conversation can be older than the latest one. Reopening the
// workspace must use its exact id, while keeping the main chat id for the return path.
{
  const localStorage = storage({
    naota_workspace_view: JSON.stringify({
      brain: 'brain-a',
      kind: 'agent',
      slug: 'writer',
      sessionId: 'older-chat',
      mainSessionId: 'main-chat',
    }),
  });
  let opened = null;
  const ctx = {
    localStorage,
    brainKey: () => 'brain-a',
    SPOT_STORE: 'naota_workspace_view',
    view: { loai: 'agent', chon: { agent: 'writer', workflow: 'review' }, sessionCuaPhien: {} },
    mainChatBefore: null,
    currentList: () => [{ slug: 'writer' }],
    selectedItem: () => ctx.currentList().find((x) => x.slug === ctx.view.chon[ctx.view.loai]),
    drawList() {},
    openChat: (...args) => {
      opened = args;
    },
    window: { NaotaSessions: { current: () => 'older-chat' } },
  };
  vm.createContext(ctx);
  vm.runInContext(
    fn(workspaceJs, 'readSpot', '\t') +
      '\n' +
      fn(workspaceJs, 'saveSpot', '\t') +
      '\n' +
      fn(workspaceJs, 'rememberMainChat', '\t') +
      '\n' +
      fn(workspaceJs, 'openDefault', '\t'),
    ctx,
  );
  ctx.rememberMainChat();
  ctx.openDefault();
  assert.equal(ctx.mainChatBefore, 'main-chat');
  assert.equal(opened[2], 'older-chat');
  ctx.saveSpot('selected-older');
  assert.deepEqual(JSON.parse(localStorage.data.naota_workspace_view), {
    brain: 'brain-a',
    kind: 'agent',
    slug: 'writer',
    sessionId: 'selected-older',
    mainSessionId: 'main-chat',
  });
  ctx.view.loai = 'workflow';
  ctx.currentList = () => [{ slug: 'review' }];
  ctx.openDefault();
  assert.equal(opened[2], null, "another coworker must not open the assistant's conversation");
}

// A live socket has already delivered chat events while the page is in memory. Returning
// from another app must leave the existing transcript DOM intact.
{
  let reloads = 0,
    dongBo = 0,
    pings = 0,
    drops = 0,
    overdue = false;
  const ctx = {
    pageHiddenAt: Date.now() - 30000,
    chatSocket: { readyState: 1 },
    WebSocket: { OPEN: 1 },
    activeSid: 'main-chat',
    turns: {},
    dialSocket() {},
    loadSession() {
      reloads++;
    },
    // socket "còn sống" vẫn hỏi server tin cuối (rẻ); chỉ tải lại khi lệch.
    syncIfDrifted() {
      dongBo++;
    },
    // a live-looking socket is asked right away whether it is really alive.
    pingServer() {
      pings++;
    },
    unackedLate: () => overdue,
    discardDeadSocket() {
      drops++;
    },
  };
  vm.createContext(ctx);
  vm.runInContext(fn(appJs, 'resumeAfterSleep', ''), ctx);
  ctx.resumeAfterSleep(false);
  assert.equal(reloads, 0, 'live transcript was rebuilt on return');
  assert.equal(dongBo, 1, 'a live-looking socket must still get the cheap last-message check');
  assert.equal(pings, 1, 'a live-looking socket must be pinged at once, not after 30 s of silence');
  ctx.chatSocket.readyState = 3;
  ctx.pageHiddenAt = Date.now() - 30000;
  ctx.resumeAfterSleep(false);
  assert.equal(reloads, 1, 'missed events must still be recovered after disconnect');
  assert.equal(pings, 1, 'a closed socket is reconnected, not pinged');
  // a message sent before the swipe and never confirmed means the socket died under it. Back in
  // the app, even after a short sleep, drop it at once so `hello` resends the message.
  ctx.chatSocket.readyState = 1;
  ctx.pageHiddenAt = Date.now() - 3000;
  overdue = true;
  ctx.resumeAfterSleep(false);
  assert.equal(drops, 1, 'an unconfirmed message must make the page drop the socket on return');
  assert.equal(reloads, 1, 'dropping the socket leaves the resync to hello');
  // Customer report, 17/11/2026: locked the phone while Naota answered; back in the app the page still thought the
  // turn was running, so the last-message check stood aside and the answer never came. Reconnect at once instead.
  overdue = false;
  ctx.turns['main-chat'] = { running: true };
  ctx.pageHiddenAt = Date.now() - 60000;
  const dongBoTruoc = dongBo;
  ctx.resumeAfterSleep(false);
  assert.equal(
    drops,
    2,
    'a turn this page still thinks is running must reconnect the socket on return',
  );
  assert.equal(
    dongBo,
    dongBoTruoc,
    'the check is left to hello, which knows the turns really running',
  );
  assert.equal(reloads, 1, 'the transcript is not rebuilt before hello');
  // A short app switch still leaves everything alone.
  ctx.pageHiddenAt = Date.now() - 3000;
  ctx.resumeAfterSleep(false);
  assert.equal(drops, 2, 'a few seconds away must not reconnect');
}

console.log('OK - khoi phuc trang dang lam va phien tro ly');
