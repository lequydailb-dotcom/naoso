/* Legacy page ids still have to land on the right Settings tab, also when Settings is already
   open. Switching tabs inside Settings must keep the static controls and their handlers alive. */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const consoleSource = fs.readFileSync(path.join(__dirname, '../../dashboard/console.js'), 'utf8');

// Cut out the body of one top-level function of console.js (tab indent, ends at "\n\t}").
function extractFunction(name) {
  const start = consoleSource.search(new RegExp('\t(?:async )?function ' + name + '\\('));
  assert.ok(start >= 0, 'console.js has no function ' + name);
  return consoleSource.slice(start, consoleSource.indexOf('\n\t}', start) + 3);
}
const idsOf = (items) => Array.from(items, (item) => item.id);

// Part 1: the sidebar layout.
const railSandbox = { ICON: {}, GICON: {}, t: (key) => key };
vm.createContext(railSandbox);
const railBlock = consoleSource.slice(
  consoleSource.indexOf('\tconst RAIL_ITEMS ='),
  consoleSource.indexOf('\tconst VIEW_META ='),
);
vm.runInContext(
  railBlock + '\nglobalThis.groups = railGroups(); globalThis.menu = railMenu();',
  railSandbox,
);

// Since 1.3.0 the sidebar is one flat column ending in Models, Settings, Account (as in 1.2.1).
// Update is just the button next to the version in the footer (each item lives in one place), so
// no list carries it; the footer menu holds the advanced pages.
assert.deepEqual(idsOf(railSandbox.groups.at(-1).items), ['models', 'settings', 'account']);
assert.deepEqual(idsOf(railSandbox.menu.main), []);
assert.deepEqual(idsOf(railSandbox.menu.adv), [
  'terminal',
  'plugins',
  'webhooks',
  'logins',
  'share',
]);

const railIds = railSandbox.groups.flatMap((group) => group.items).map((item) => item.id);
assert.ok(
  !railIds.some((id) => ['pet', 'usage', 'chatbots'].includes(id)),
  'retired page ids must not come back through the fallback for ungrouped items',
);
assert.ok(
  !railIds.some((id) => ['logs', 'terminal'].includes(id)),
  'pages in the footer menu must not also appear on the sidebar',
);

// Part 2: navigateTo with old ids and with Settings tabs.
const navState = { active: 'home', settingsTab: 'general' };
const renderLog = [];
const navSandbox = {
  Alpine: { store: () => navState },
  TRANG_GOP: { runtime: 'usage' },
  TRANG_CUOI_KEY: 'naota_last_page',
  localStorage: { setItem() {} },
  window: {},
  document: { body: { classList: { toggle() {} } } },
  _pageLeave: null,
  renderPage: (id) => renderLog.push([id, navState.settingsTab]),
  refreshModelUi() {},
  parkQuickSet() {},
  recomputeGraph() {},
  _tabHoiThoaiCho: '',
};
vm.createContext(navSandbox);
vm.runInContext(extractFunction('navigateTo'), navSandbox);
const navigate = (...args) => navSandbox.navigateTo(...args);

// [old page id, Settings tab it should open]
const legacyTargets = [
  ['usage', 'usage'],
  ['pet', 'pet'],
  ['runtime', 'usage'],
];
for (const [target, expectedTab] of legacyTargets) {
  navigate(target);
  assert.equal(navState.active, 'settings', target + ' should highlight Settings in the sidebar');
  assert.equal(navState.settingsTab, expectedTab);
  assert.deepEqual(renderLog.at(-1), ['settings', expectedTab]);
}

navigate('settings', true, 'voice');
assert.equal(navState.settingsTab, 'voice');
const rendersBefore = renderLog.length;
navigate('settings', true, 'voice');
assert.equal(
  renderLog.length,
  rendersBefore,
  'clicking the tab already open must not reset its form',
);

navigate('settings');
assert.equal(navState.settingsTab, 'general', 'Settings from the sidebar opens General');
navigate('settings', true, 'invalid');
assert.equal(navState.settingsTab, 'general', 'an unknown tab falls back to General');
navigate('settings', true, 'updates');
assert.equal(navState.active, 'logs', 'the former Settings > Update tab now opens the Update page');

for (const target of ['share', 'account', 'logs']) {
  navigate(target);
  assert.equal(navState.active, target, target + ' remains a page of its own');
}

// Part 3: renderPage swaps cviewBody for a clone. Before that it must hand borrowed controls back
// to their holder, or a tab switch on the same page detaches #quickSet and later visits lose it.
const quickSetHolder = {
  appendChild(node) {
    node.parentNode = this;
  },
};
const quickSet = { parentNode: null, value: 'unchanged', onchange: () => 'still wired' };
let currentBody;
const bodyParent = {
  replaceChild(fresh) {
    assert.equal(quickSet.parentNode, quickSetHolder, 'controls were detached before being parked');
    currentBody = fresh;
  },
};
currentBody = {
  cloneNode: () => ({ parentNode: bodyParent, removeAttribute() {} }),
  parentNode: bodyParent,
};
quickSet.parentNode = currentBody;

const elementsById = { quickSet, quickSetHolder };
const renderSandbox = {
  body: () => currentBody,
  _renderGen: 0,
  STUDIO_PAGES: [],
  NHOM_TRANG: {},
  // renderPage first looks up the lazily loaded code group of the page (nap-cham.js).
  window: {},
  document: { getElementById: (id) => (Object.hasOwn(elementsById, id) ? elementsById[id] : null) },
  renderSettingsPage() {},
  renderSettings() {},
};
vm.createContext(renderSandbox);
vm.runInContext(
  extractFunction('parkQuickSet') + '\n' + extractFunction('renderPage'),
  renderSandbox,
);

(async () => {
  await renderSandbox.renderPage('settings');
  assert.equal(quickSet.value, 'unchanged');
  assert.equal(quickSet.onchange(), 'still wired');
  // The voice card dropped its own OpenAI key field (the key now lives on the Models page) and its
  // Save button; every field saves on change (see test_voice_settings_simple.js).
  assert.ok(
    !consoleSource.includes('getElementById("vpOaKey")') &&
      !consoleSource.includes('getElementById("vpSave")'),
    'the voice card must not bring back a second OpenAI key field',
  );
  console.log('OK - settings aliases, same-page tab navigation, and preserved controls');
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
