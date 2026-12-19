// Store: spotting and showing a NEW VERSION of an installed pack.
//
//     node tests/js/test_kho_ban_moi.js
//
// Why this file exists
// --------------------
// The "New version vX" button already existed and worked. But the version comparison lived inside the
// function that draws that one button, so nothing else in the UI knew about it: it could not be counted,
// filtered on, or seen from another tab. The grid filters on `_kho.loai` and opens on the "Connections"
// tab, so a Skill pack with an update said nothing at all unless someone happened to click the right
// tab. The user's report matched that exactly: they could not find any pack update feature in Naota.
//
// The test CALLS `coBanMoi`, `nutThe` and `theKho` instead of grepping, for the reason spelled out in
// test_kho_cai_dat.js: a text canary stays green even when the comparison is flipped, which is precisely
// the bug that most needs catching here.
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');
const readDashboard = (...parts) =>
  fs.readFileSync(path.join(repoRoot, 'dashboard', ...parts), 'utf8');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// ---------- load packs.js against a do-nothing DOM ----------
const packsJs = readDashboard('packs.js');
const fakeAlpine = { store: () => ({ go() {} }) };
const fakeWindow = { ic: () => '<svg></svg>', Alpine: fakeAlpine };
const fakeDocument = {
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
const previousAlpine = globalThis.Alpine;
globalThis.Alpine = fakeAlpine;
const runPacks = new Function('window', 'document', 'fetch', packsJs);
runPacks(fakeWindow, fakeDocument, () => Promise.resolve({}));
const packs = fakeWindow.NaotaPacks || {};

check(
  'packs.js exposes coBanMoi / nutThe / theKho',
  ['coBanMoi', 'nutThe', 'theKho'].every((name) => typeof packs[name] === 'function'),
);

// A store entry with sensible defaults; each case overrides only what it is about.
function storePack(overrides) {
  const defaults = {
    id: 'naota.x',
    kind: 'connector',
    tier: 'data',
    verified: true,
    nguon: 'kho',
    name: { vi: 'X' },
    description: { vi: 'mo ta' },
    author: { name: 'Naota' },
  };
  return { ...defaults, ...overrides };
}
const installedAt = (installed, store) =>
  storePack({ installed: true, installed_version: installed, version: store });

// ---------- 1. the comparison: four situations, not one ----------
check(
  'older version installed, store has a newer one -> update',
  packs.coBanMoi(installedAt('1.0.0', '1.0.1')) === true,
);
check(
  'installed version equals the store -> no update',
  packs.coBanMoi(installedAt('1.0.1', '1.0.1')) === false,
);
check(
  'not installed -> no update (that is the Install button, not Update)',
  packs.coBanMoi(storePack({ installed: false, installed_version: '', version: '1.0.1' })) ===
    false,
);
// A pack dropped into the folder by hand has no registry row, so no version. Flagging an "update" for it
// would push the user to install over something they put there themselves.
check(
  'installed but running version unknown -> no guessing',
  packs.coBanMoi(installedAt('', '1.0.1')) === false,
);

// A connector bundled with the app has an empty `download.url`, so there is nothing to fetch.
check(
  'a connector bundled with the app never reports an update',
  packs.coBanMoi(
    storePack({ nguon: 'app', installed: true, installed_version: '1.0.0', version: '9.9.9' }),
  ) === false,
);

// ---------- 2. a DOWNGRADE must be pullable too ----------
// The store is the truth about the released version. A "greater than" comparison would leave users
// stuck on a broken release after it was withdrawn.
check(
  'store rolled back to an older version -> still pullable',
  packs.coBanMoi(installedAt('2.0.0', '1.9.9')) === true,
);

// ---------- 3. the button follows ----------
const updateButton = packs.nutThe(installedAt('1.0.0', '1.0.1'));
check(
  'the button shows the NEW version so it is clear what will be pulled',
  updateButton.nhan.indexOf('1.0.1') >= 0 && updateButton.act === 'cai',
);
check(
  'already on the latest -> the button goes back to Uninstall',
  packs.nutThe(installedAt('1.0.1', '1.0.1')).act === 'go',
);

// ---------- 4. the card must state BOTH numbers ----------
// The old bug: the meta line read `g.version` (the STORE number), so a card for a pack running 1.0.0
// showed "v1.0.1" right on the "Installed on this machine" line, telling the user they ran 1.0.1 when
// they ran 1.0.0.
const outdatedCard = packs.theKho(installedAt('1.0.0', '1.0.1'));
check('the card says which version is running', outdatedCard.indexOf('Đang chạy v1.0.0') >= 0);
check('the card says which version the store has', outdatedCard.indexOf('kho có v1.0.1') >= 0);
check(
  'the card no longer shows the bare store number as if it were the running one',
  outdatedCard.indexOf('· v1.0.1 ·') < 0,
);

const currentCard = packs.theKho(installedAt('1.0.1', '1.0.1'));
check(
  'installed and up to date -> the card says so',
  currentCard.indexOf('Đã cài v1.0.1') >= 0 && currentCard.indexOf('mới nhất') >= 0,
);

const notInstalledCard = packs.theKho(storePack({ installed: false, version: '1.0.1' }));
check(
  'a pack not yet installed still shows the store version in its meta line',
  notInstalledCard.indexOf('v1.0.1') >= 0 && notInstalledCard.indexOf('Đã cài') < 0,
);

// ---------- 5. discovery across tabs: the actual eyes of this feature ----------
check(
  'updates are counted over EVERY kind, not just the open tab',
  /const updates = packs\.filter\(coBanMoi\)/.test(packsJs),
);
check('an update banner sits OUTSIDE the tabs', /kho-bao-moi/.test(packsJs));
check(
  'a banner chip jumps to the right tab with the filter preset',
  /data-kho-moi/.test(packsJs) && /store\.group = GROUP_UPDATES/.test(packsJs),
);
check('each tab carries its own update count badge', /kho-dem moi/.test(packsJs));
check(
  "the group column has a 'New version' filter row",
  /rows\.push\(\[GROUP_UPDATES, updates,/.test(packsJs) && /rows\.map\(groupButton\)/.test(packsJs),
);
check(
  'a stale catalogue refreshes itself once in the background',
  /STALE_AFTER_S/.test(packsJs) && /packs\/store\?refresh=1/.test(packsJs),
);
// The "Catalogue at ..." text moved into the i18n dictionary, so grepping packs.js for the Vietnamese
// literal finds nothing now. The promise is unchanged, only where it lives moved, so both halves are
// checked: packs.js asks for the right key, and vi.json gives that key the right sentence. Checking only
// the key would pass if its text were flipped; checking only the dictionary would pass if the line were
// dropped from the UI.
const viDictionary = JSON.parse(readDashboard('i18n', 'vi.json'));
check(
  'and it says when the catalogue was fetched',
  /store\.catalog_at/.test(packsJs) &&
    (viDictionary['store.catalog_at'] || '').includes('Danh mục lúc'),
);

// The styles must really exist, or the banner and badges render as bare text nobody notices.
const consoleCss = readDashboard('console.css');
for (const selector of ['.kho-bao-moi', '.kho-chip', '.kho-daicai.moi', '.kho-dem.moi']) {
  check('console.css styles ' + selector, consoleCss.indexOf(selector) >= 0);
}

globalThis.Alpine = previousAlpine;

console.log('');
if (failed.length) {
  console.log(`FAIL - test_kho_ban_moi: ${failed.length} loi: ${failed.join('; ')}`);
  process.exit(1);
}
console.log('OK - test_kho_ban_moi: tat ca pass');
