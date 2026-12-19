// Naota Store gets an "All" tab listing every pack of every kind (asked by the owner, 2026-11-16).
//
//     node tests/js/test_store_all_tab.js
//
// The owner wanted one tab showing every app, skill and workflow, searchable in one place. Until
// then each tab held a single kind and the search box only looked inside the open tab, so finding a
// pack meant guessing its kind first. This test draws the real store grid (`veKho`) and types into
// the real search box rather than scanning the source.
'use strict';
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');
const readDashboard = (...parts) =>
  fs.readFileSync(path.join(repoRoot, 'dashboard', ...parts), 'utf8');

let failCount = 0;
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failCount++;
}

// The page the grid draws into. querySelectorAll hands out one stub per attribute selector that
// appears in the markup and remembers it in `boundByAttr`, so the test can click what veLuoi bound.
const searchBox = { value: '', oninput: null, oncompositionend: null };
const boundByAttr = {};
const storeHost = {
  innerHTML: '',
  querySelector: () => null,
  querySelectorAll: (selector) => {
    const attr = selector.replace(/[\[\]]/g, '');
    if (!storeHost.innerHTML.includes(attr)) return [];
    const stub = { dataset: {}, onclick: null };
    boundByAttr[attr] = stub;
    return [stub];
  },
};
const fakeDocument = {
  activeElement: null,
  querySelector: () => null,
  querySelectorAll: () => [],
  getElementById: (wanted) => (wanted === 'pkQ' ? searchBox : null),
  createElement: () => ({
    style: {},
    classList: { add() {}, remove() {} },
    querySelectorAll: () => [],
    appendChild() {},
  }),
  body: { appendChild() {} },
};

// A catalog entry with sensible defaults; each sample overrides only what makes it different.
const packDefaults = {
  id: 'naota.x',
  kind: 'skill',
  name: { vi: 'X' },
  description: { vi: 'mo ta' },
  tier: 'data',
  verified: true,
  nguon: 'kho',
  author: { name: 'Naota' },
  version: '1.0.0',
  installed: false,
  download: { url: 'https://x/y.zip', sha256: 'a' },
  nhom: 'Ban hang',
  upstream: {},
};
const makePack = (overrides) => ({ ...packDefaults, ...overrides });
const agentPack = makePack({ id: 'naota.agent-a', kind: 'agent', name: { vi: 'Tro ly ban hang' } });
const skillPack = makePack({
  id: 'naota.skill-a',
  name: { vi: 'Viet bai' },
  upstream: { repo: 'a/b', synced: '2026-11-01' },
});
const workflowPack = makePack({ id: 'naota.flow-a', kind: 'workflow', name: { vi: 'Chot don' } });
const toolPack = makePack({ id: 'naota.tool-a', kind: 'tool', name: { vi: 'May tinh' } });
const connectorPack = makePack({
  id: 'naota.conn-a',
  kind: 'connector',
  name: { vi: 'Zalo' },
  nhom: '',
});
const bundlePack = makePack({ id: 'naota.crm', kind: 'bundle', name: { vi: 'CRM' } });
const everyPack = [agentPack, skillPack, workflowPack, toolPack, connectorPack, bundlePack];

const nowSeconds = () => Math.floor(Date.now() / 1000);
let catalog = { ok: true, fetched_at: nowSeconds(), packs: everyPack };

// Labels go through the real dictionaries, so a missing key would show up as the raw key.
const viStrings = JSON.parse(readDashboard('i18n', 'vi.json'));
const enStrings = JSON.parse(readDashboard('i18n', 'en.json'));
const fillPlaceholders = (text, params) =>
  text.replace(/\{(\w+)\}/g, (whole, name) =>
    params && params[name] !== undefined ? params[name] : whole,
  );
const fakeWindow = {
  ic: (iconName) => '<svg data-ic="' + iconName + '"></svg>',
  Alpine: { store: () => ({ go() {} }) },
  t: (key, params) => fillPlaceholders(String(viStrings[key] || key), params),
};

const savedAlpine = globalThis.Alpine;
globalThis.Alpine = fakeWindow.Alpine;
const fakeFetch = () => Promise.resolve({ json: () => Promise.resolve(catalog) });
new Function('window', 'document', 'fetch', readDashboard('packs.js'))(
  fakeWindow,
  fakeDocument,
  fakeFetch,
);
const packs = fakeWindow.NaotaPacks || {};

const typeIntoSearch = (text) => {
  searchBox.value = text;
  searchBox.oninput({ isComposing: false });
};
const openStore = (kind) => packs.veKho({}, storeHost, false, kind);
const allTabActive = (markup) => /class="kho-tab on" data-kho-loai="all"/.test(markup);

// Markup of one card: from its opening div up to the "<id> ·" line inside it.
function cardMarkup(markup, packId) {
  const idAt = markup.indexOf(packId + ' ·');
  return markup.slice(markup.lastIndexOf('<div class="cat-card', idAt), idAt);
}

async function main() {
  check(
    'both dictionaries have a label for the tab',
    viStrings['store.kind.all'] === 'Tất cả' && enStrings['store.kind.all'] === 'All',
  );

  // ----- 1. Opening the Store without a kind lands on All -----
  await openStore('');
  const firstView = storeHost.innerHTML;
  const allTabAt = firstView.indexOf('data-kho-loai="all"');
  check('the Store opens on the All tab', allTabActive(firstView));
  check(
    'All comes first, ahead of Recommended',
    allTabAt !== -1 && allTabAt < firstView.indexOf('data-kho-loai="repo"'),
  );
  check(
    'the All tab counts every pack',
    new RegExp(
      'data-kho-loai="all">[^<]*<span class="kho-dem">' + everyPack.length + '</span>',
    ).test(firstView),
  );
  check(
    'the All tab shows a pack of every kind',
    everyPack.every((entry) => firstView.includes(entry.id)),
  );
  check(
    'on a phone the kind dropdown starts with All',
    /<select[^>]*id="pkLoai"[^>]*><option value="all" selected/.test(firstView),
  );
  // Next to it is the group dropdown whose first option is also "All", so the kind one spells out
  // "All kinds".
  check(
    'on a phone the option reads All kinds',
    firstView.includes('<option value="all" selected>Mọi loại (' + everyPack.length + ')'),
  );
  check('the search box says it searches All', firstView.includes('Tìm trong Tất cả'));

  // ----- 2. Cards on the All tab name their kind -----
  check(
    'a card on All shows its kind',
    cardMarkup(firstView, 'naota.agent-a').includes('>Trợ lý<'),
  );
  check(
    'a card on All still shows its group',
    cardMarkup(firstView, 'naota.agent-a').includes('>Ban hang<'),
  );
  check(
    'a pack without a group shows its kind only once',
    cardMarkup(firstView, 'naota.conn-a').split('>Kết nối<').length === 2,
  );
  await openStore('agent');
  check(
    'inside a kind tab the cards do not repeat the kind',
    !cardMarkup(storeHost.innerHTML, 'naota.agent-a').includes('>Trợ lý<'),
  );

  // ----- 3. Searching on All finds a pack of any kind -----
  await openStore('all');
  typeIntoSearch('chot don');
  check(
    'a search on All finds a workflow',
    storeHost.innerHTML.includes('naota.flow-a') && !storeHost.innerHTML.includes('naota.agent-a'),
  );
  typeIntoSearch('zalo');
  check(
    'a search on All finds a connector',
    storeHost.innerHTML.includes('naota.conn-a') && !storeHost.innerHTML.includes('naota.flow-a'),
  );

  // ----- 4. No hit inside a kind tab: offer to run the same search on All -----
  await openStore('agent');
  typeIntoSearch('zalo');
  const missView = storeHost.innerHTML;
  check('no hit in a kind tab draws no card', !missView.includes('naota.conn-a'));
  check(
    'no hit in a kind tab offers a search on All, with the count',
    missView.includes('data-kho-search-all') && missView.includes('(1)'),
  );
  boundByAttr['data-kho-search-all'].onclick();
  const jumpedView = storeHost.innerHTML;
  check('taking the offer switches to All', allTabActive(jumpedView));
  check(
    'the switch keeps what was typed',
    jumpedView.includes('value="zalo"') && jumpedView.includes('naota.conn-a'),
  );

  const nowhere = 'khong-co-goi-nao-ten-the-nay';
  await openStore('agent');
  typeIntoSearch(nowhere);
  check('no hit anywhere offers nothing', !storeHost.innerHTML.includes('data-kho-search-all'));
  await openStore('all');
  typeIntoSearch(nowhere);
  check(
    'no hit on All itself offers nothing',
    !storeHost.innerHTML.includes('data-kho-search-all'),
  );

  // ----- 5. The update strip only points at real kinds -----
  const outdatedSkill = {
    ...skillPack,
    installed: true,
    installed_version: '1.0.0',
    version: '1.1.0',
  };
  catalog = { ok: true, fetched_at: nowSeconds(), packs: [agentPack, outdatedSkill] };
  await openStore('all');
  const updateView = storeHost.innerHTML;
  check(
    'the update strip has a chip for the kind and none for All',
    updateView.includes('data-kho-moi="skill"') && !updateView.includes('data-kho-moi="all"'),
  );
  check(
    'the All tab shows the new-version badge',
    /data-kho-loai="all">[\s\S]*?kho-dem moi/.test(updateView.split('data-kho-loai="repo"')[0]),
  );

  // ----- 6. An empty catalog still draws All and opens on it -----
  catalog = { ok: true, fetched_at: nowSeconds(), packs: [] };
  await openStore('all');
  check('an empty Store still opens on All', allTabActive(storeHost.innerHTML));

  globalThis.Alpine = savedAlpine;
  if (failCount) {
    console.log('\nFAIL - test_store_all_tab: ' + failCount);
    process.exit(1);
  }
  console.log('\nOK - test_store_all_tab');
}

main();
