/* Khởi động với brain tải muộn và từ điển tải muộn vẫn giữ đúng khung chat. */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.join(__dirname, '..', '..');
const app = fs.readFileSync(path.join(root, 'dashboard', 'app.js'), 'utf8');
const side = fs.readFileSync(path.join(root, 'dashboard', 'sessions-ui.js'), 'utf8');
const ui = fs.readFileSync(path.join(root, 'dashboard', 'console.js'), 'utf8');

function functionSource(src, name) {
  const start = src.indexOf('function ' + name + '(');
  assert.ok(start >= 0, 'missing ' + name);
  const end = src.indexOf('\n}', start);
  assert.ok(end > start, 'unterminated ' + name);
  return src.slice(start, end + 2);
}

// app.js khôi phục cuộc của brain phụ trước; brains-ui.js chỉ tải được danh sách
// brain sau đó và phát change. Sự kiện này không được xoá cuộc vừa khôi phục.
{
  const saved = JSON.stringify({ brain: 'vault/other', sessionId: 'last-viewed', convo: [] });
  let selected = 'brain',
    onChange,
    resets = 0,
    opened = 0;
  const ctx = {
    localStorage: { getItem: (k) => (k === 'naota.session.v1' ? saved : null), setItem() {} },
    LAST_SESSION_KEY: 'naota.session.v1',
    chatLog: [],
    activeSid: null,
    oldestMsgEl: null,
    graphSource: {
      value: 'brain',
      addEventListener: (name, fn) => {
        if (name === 'change') onChange = fn;
      },
    },
    currentBrainPath: () => selected,
    window: { NaotaResume: null },
    showOlderPrompt() {},
    announceSessions() {},
    syncBusyUi() {},
    clearChatView() {
      resets++;
    },
    loadSession() {
      opened++;
    },
    refreshMainPane() {},
    stopHandsFree() {},
    pageKeepsChat: () => false,
  };
  vm.createContext(ctx);
  const brainBlock = app.slice(
    app.indexOf('let prevBrainPath = currentBrainPath();'),
    app.indexOf(
      '\n// == Realtime graph watch',
      app.indexOf('let prevBrainPath = currentBrainPath();'),
    ),
  );
  vm.runInContext(brainBlock + '\n' + functionSource(app, 'reloadSession'), ctx);
  ctx.reloadSession();
  assert.equal(ctx.activeSid, 'last-viewed');
  selected = 'vault/other';
  ctx.graphSource.value = 'path:vault/other';
  onChange();
  assert.equal(resets, 0, 'late brain restoration erased the last viewed chat');
  assert.equal(opened, 0, 'last viewed chat was already restored locally');
  assert.equal(ctx.activeSid, 'last-viewed');
  selected = 'brain';
  ctx.graphSource.value = 'brain';
  onChange();
  assert.equal(resets, 1, "a real brain switch must still clear the old brain's chat");
}

// Các nhãn dựng động trước khi vi.json về phải có hook để applyDom() dịch sau.
// The two side tabs come from one builder: its button carries the hook, and each call passes its own key.
assert.ok(
  side.includes("tab('chat', 'message-circle', 'sess.tab_chat')") &&
    side.includes("tab('files', 'folder-tree', 'sess.tab_files')"),
  'both side tabs are built with their label key',
);
// The search box takes its placeholder key from phKey, set just before it.
assert.ok(
  /const phKey = compact \? 'sess\.search_ph_kenh' : 'sess\.search_ph';/.test(side),
  'the search placeholder key is chosen per column',
);
for (const [src, marker, key] of [
  [side, 'class="cside-tab" data-tab="${key}"', 'data-i18n="${labelKey}"'],
  [side, 'class="cside-new"', 'sess.new_chat'],
  [side, 'class="cside-search"', 'data-i18n-ph="${phKey}"'],
  [ui, 'class="cp-ico-btn cp-min"', 'cs.cp_min'],
]) {
  const start = src.indexOf(marker);
  assert.ok(start >= 0, 'missing dynamic control ' + marker);
  const region = src.slice(start, start + 350);
  assert.ok(
    region.includes('data-i18n') && region.includes(key),
    key + ' cannot be translated after load',
  );
}

console.log('OK - restore last chat and translate late labels');
