// Store: the Sort box, and descriptions trimmed to three lines.
//
//     node tests/js/test_kho_sap_xep.js
//
// The report: long descriptions were chopped mid-line where a "..." was wanted, and the store needed a
// sort order. Only sorts that need no central server are offered: Suggested (the default, packs that
// track an upstream repo first), Recently updated, and Name A-Z. Install counts and stars wait for a
// central server. The test calls the real `veKho` and drives the select box.
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');
const readDashboard = (name) => fs.readFileSync(path.join(repoRoot, 'dashboard', name), 'utf8');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// ---------- fake page ----------
const fakeDocument = {
  activeElement: null,
  body: { appendChild() {} },
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: () => ({
    style: {},
    classList: { add() {}, remove() {} },
    querySelectorAll: () => [],
    appendChild() {},
  }),
};
// One object per selector, so the test can call the handler packs.js hangs on it.
const controls = {};
const host = {
  innerHTML: '',
  querySelectorAll: () => [],
  querySelector: (selector) => {
    if (!controls[selector]) controls[selector] = { value: '' };
    return controls[selector];
  },
};

let savedSettings = {};
globalThis.localStorage = {
  getItem: (key) => (key in savedSettings ? savedSettings[key] : null),
  setItem: (key, value) => {
    savedSettings[key] = String(value);
  },
};

// ---------- store entries ----------
function storePack(overrides) {
  return {
    kind: 'agent',
    tier: 'data',
    verified: true,
    nguon: 'kho',
    version: '1.0.0',
    installed: false,
    nhom: 'Lap trinh',
    upstream: {},
    description: { vi: 'mo ta' },
    author: { name: 'Naota' },
    download: { url: 'https://x/y.zip', sha256: 'a' },
    ...overrides,
  };
}
const packB = storePack({ id: 'naota.b', name: { vi: 'Bao' }, updated: '2026-10-01' });
const packA = storePack({ id: 'naota.a', name: { vi: 'An' }, updated: '2026-10-20' });
const upstreamPack = storePack({
  id: 'naota.goc',
  name: { vi: 'Cuong' },
  updated: '2026-09-01',
  upstream: { repo: 'tac-gia/repo', ref: 'main', commit: 'abc1234', synced: '2026-09-01' },
});
const longPack = storePack({
  id: 'naota.dai',
  name: { vi: 'Dung' },
  updated: '2026-10-20',
  description: { vi: 'chu '.repeat(60) },
});
const catalogue = {
  ok: true,
  fetched_at: Math.floor(Date.now() / 1000),
  packs: [packB, packA, upstreamPack, longPack],
};

// ---------- load packs.js ----------
const fakeAlpine = { store: () => ({ go() {} }) };
const fakeWindow = { ic: (name) => '<svg data-ic="' + name + '"></svg>', Alpine: fakeAlpine };
globalThis.Alpine = fakeAlpine;
const answerCatalogue = () => Promise.resolve({ json: () => Promise.resolve(catalogue) });
new Function('window', 'document', 'fetch', readDashboard('packs.js'))(
  fakeWindow,
  fakeDocument,
  answerCatalogue,
);
const packs = fakeWindow.NaotaPacks || {};

// The ids in the order their cards appear in the drawn HTML.
function cardOrder() {
  return ['naota.b', 'naota.a', 'naota.goc', 'naota.dai']
    .map((id) => ({ id, at: host.innerHTML.indexOf('data-kho-id="' + id + '"') }))
    .filter((card) => card.at >= 0)
    .sort((left, right) => left.at - right.at)
    .map((card) => card.id)
    .join();
}
function pickSort(value) {
  const select = controls['#pkSap'];
  select.value = value;
  select.onchange();
}

(async () => {
  await packs.veKho({}, host, false, 'agent');
  const firstDraw = host.innerHTML;
  check(
    'a Sort box with three choices',
    ['id="pkSap"', 'value="de-xuat"', 'value="moi"', 'value="ten"'].every((piece) =>
      firstDraw.includes(piece),
    ),
  );
  check(
    'no install-count or star choice yet (waits for a central server)',
    !/value="(cai|sao)"/.test(firstDraw),
  );
  check(
    'default Suggested: upstream-tracking packs first, the rest in store order',
    cardOrder() === 'naota.goc,naota.b,naota.a,naota.dai',
  );

  pickSort('moi');
  check(
    'Recently updated: newest first, same day keeps store order',
    cardOrder() === 'naota.a,naota.dai,naota.b,naota.goc',
  );
  check('the choice is remembered on this machine', savedSettings['naota.kho.sap'] === 'moi');

  pickSort('ten');
  check('Name A-Z', cardOrder() === 'naota.a,naota.b,naota.goc,naota.dai');

  pickSort('<script>');
  check(
    'an unknown value falls back to Suggested',
    cardOrder().split(',')[0] === 'naota.goc' && savedSettings['naota.kho.sap'] === 'de-xuat',
  );

  // ---------- description trimmed to three lines ----------
  const longCard = packs.theKho(longPack);
  check(
    'every card description is trimmed to three lines (class kho-mo-ta)',
    (packs.theKho(packA).match(/cat-desc kho-mo-ta/g) || []).length === 1 &&
      longCard.includes('cat-desc kho-mo-ta'),
  );
  check('cards no longer use j-clamp2 (two lines)', !longCard.includes('j-clamp2'));
  const consoleCss = readDashboard('console.css');
  check(
    'the CSS clamps at three lines with an ellipsis',
    /\.kho-mo-ta \{[^}]*-webkit-line-clamp: 3/.test(consoleCss),
  );
  check(
    'a clamped description no longer stretches the card (flex: none)',
    /\.cat-desc\.j-clamp2, \.cat-desc\.kho-mo-ta \{ flex: none; margin-bottom: auto; \}/.test(
      consoleCss,
    ),
  );

  // ---------- no localStorage (private window): sorting still works ----------
  const blocked = () => {
    throw new Error('blocked');
  };
  globalThis.localStorage = { getItem: blocked, setItem: blocked };
  pickSort('ten');
  check('sorting still works without localStorage', cardOrder().split(',')[0] === 'naota.a');

  if (failed.length) {
    console.log('\nFAIL - test_kho_sap_xep: ' + failed.length);
    process.exit(1);
  }
  console.log('\nOK - test_kho_sap_xep: all pass');
})();
