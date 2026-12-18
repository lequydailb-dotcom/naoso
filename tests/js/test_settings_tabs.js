/* Old navigation targets must select the right Settings tab, including while already
   on Settings. Moving between tabs must preserve the static controls and their handlers. */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const src = fs.readFileSync(path.join(__dirname, '../../dashboard/console.js'), 'utf8');
const railCtx = { ICON: {}, GICON: {}, t: (k) => k };
vm.createContext(railCtx);
vm.runInContext(
  src.slice(src.indexOf('  const RAIL_ITEMS ='), src.indexOf('  // icon lấy từ VIEW_ICON')) +
    '\nglobalThis.groups = railGroups(); globalThis.menu = railMenu();',
  railCtx,
);
// 1.3.0: one flat column; Models, Settings and Account close it (as in 1.2.1). Update is only the button by the
// version at the foot (one place per item), so it is in no list at all; the foot menu holds the advanced pages.
assert.deepEqual(
  Array.from(railCtx.groups.at(-1).items, (i) => i.id),
  ['models', 'settings', 'account'],
);
assert.deepEqual(
  Array.from(railCtx.menu.main, (i) => i.id),
  [],
);
assert.deepEqual(
  Array.from(railCtx.menu.adv, (i) => i.id),
  ['terminal', 'plugins', 'webhooks', 'logins', 'share'],
);
const onRail = railCtx.groups.flatMap((g) => g.items).map((i) => i.id);
assert.ok(
  !onRail.some((id) => ['pet', 'usage', 'chatbots'].includes(id)),
  'legacy targets must not reappear through the ungrouped-items fallback',
);
assert.ok(
  !onRail.some((id) => ['logs', 'terminal'].includes(id)),
  'menu pages must not show twice',
);
function fn(name) {
  const start = src.search(new RegExp('  (?:async )?function ' + name + '\\('));
  assert.ok(start >= 0, 'missing ' + name);
  return src.slice(start, src.indexOf('\n  }', start) + 4);
}
const nav = { active: 'home', settingsTab: 'general' };
const rendered = [];
const ctx = {
  Alpine: { store: () => nav },
  TRANG_GOP: { runtime: 'usage' },
  TRANG_CUOI_KEY: 'naota_last_page',
  localStorage: { setItem() {} },
  window: {},
  document: { body: { classList: { toggle() {} } } },
  _pageLeave: null,
  renderPage: (id) => rendered.push([id, nav.settingsTab]),
  refreshModelUi() {},
  parkQuickSet() {},
  recomputeGraph() {},
  _tabHoiThoaiCho: '',
};
vm.createContext(ctx);
vm.runInContext(fn('navigateTo'), ctx);
for (const [target, tab] of [
  ['usage', 'usage'],
  ['pet', 'pet'],
  ['runtime', 'usage'],
]) {
  ctx.navigateTo(target);
  assert.equal(nav.active, 'settings', target + ' must highlight Settings in the sidebar');
  assert.equal(nav.settingsTab, tab);
  assert.deepEqual(rendered.at(-1), ['settings', tab]);
}
ctx.navigateTo('settings', true, 'voice');
assert.equal(nav.settingsTab, 'voice');
const count = rendered.length;
ctx.navigateTo('settings', true, 'voice');
assert.equal(rendered.length, count, 'clicking the current tab must not reset its form');
ctx.navigateTo('settings');
assert.equal(nav.settingsTab, 'general', 'sidebar Settings opens General');
ctx.navigateTo('settings', true, 'invalid');
assert.equal(nav.settingsTab, 'general', 'unknown tab falls back to General');
ctx.navigateTo('settings', true, 'updates');
assert.equal(nav.active, 'logs', 'the old Settings > Update tab now opens the Update page');
for (const target of ['share', 'account', 'logs']) {
  ctx.navigateTo(target);
  assert.equal(nav.active, target, target + ' stays a separate page');
}

// Clone-and-replace of cviewBody must first return borrowed controls to their holder.
// Otherwise a same-page tab switch detaches #quickSet and future visits cannot find it.
const holder = {
  appendChild(node) {
    node.parentNode = this;
  },
};
let oldBody;
const controls = { parentNode: null, value: 'unchanged', onchange: () => 'still wired' };
const parent = {
  replaceChild(fresh) {
    assert.equal(controls.parentNode, holder, 'controls were detached before being parked');
    oldBody = fresh;
  },
};
oldBody = { cloneNode: () => ({ parentNode: parent, removeAttribute() {} }), parentNode: parent };
controls.parentNode = oldBody;
const renderCtx = {
  body: () => oldBody,
  _renderGen: 0,
  STUDIO_PAGES: [],
  NHOM_TRANG: {},
  window: {}, // renderPage first looks up the page's lazy code group (nap-cham.js)
  document: {
    getElementById: (id) =>
      id === 'quickSet' ? controls : id === 'quickSetHolder' ? holder : null,
  },
  renderSettingsPage() {},
  renderSettings() {},
};
vm.createContext(renderCtx);
vm.runInContext(fn('parkQuickSet') + '\n' + fn('renderPage'), renderCtx);
(async () => {
  await renderCtx.renderPage('settings');
  assert.equal(controls.value, 'unchanged');
  assert.equal(controls.onchange(), 'still wired');
  // the voice card no longer has its own OpenAI key field (the key lives on the Models
  // page) nor a Save button; every field saves on change (test_voice_settings_simple.js).
  assert.ok(
    !src.includes('getElementById("vpOaKey")') && !src.includes('getElementById("vpSave")'),
    'voice card must not keep a second OpenAI key field',
  );
  console.log('OK - settings aliases, same-page tab navigation, and preserved controls');
})().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
