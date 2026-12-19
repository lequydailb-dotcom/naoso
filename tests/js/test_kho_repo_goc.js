// Store: the "Recommended repos" tab.
//
//     node tests/js/test_kho_repo_goc.js
//
// Packs that follow an upstream repo (the `upstream` field in the catalogue) get a tab of their own,
// whatever their kind, plus a "Follows the upstream repo" line linking to the author's GitHub repo.
// When the store holds no such pack the tab is not shown. The test calls the real `theKho` and `veKho`
// (drawing the whole grid) instead of grepping the source.
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');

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
const host = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [] };

// ---------- store entries ----------
function storePack(overrides) {
  return {
    id: 'naota.x',
    kind: 'skill',
    tier: 'data',
    verified: true,
    nguon: 'kho',
    version: '1.0.0',
    installed: false,
    nhom: 'Sang tao',
    upstream: {},
    name: { vi: 'X' },
    description: { vi: 'mo ta' },
    author: { name: 'Naota' },
    download: { url: 'https://x/y.zip', sha256: 'a' },
    ...overrides,
  };
}
const remotionPack = storePack({
  id: 'naota.remotion',
  name: { vi: 'Remotion' },
  upstream: { repo: 'remotion-dev/skills', ref: 'main', commit: '30d4553', synced: '2026-10-28' },
});
const lemoPack = storePack({
  id: 'naota.lemo',
  kind: 'bundle',
  name: { vi: 'Lemo' },
  upstream: {
    repo: 'lemomo-ai/lemo-opuscar',
    ref: 'main',
    commit: '413a6bd',
    synced: '2026-10-27',
  },
});
const plainPack = storePack({ id: 'naota.thuong', name: { vi: 'Thuong' } });
const connectorPack = storePack({ id: 'naota.kn', kind: 'connector', name: { vi: 'Ket noi' } });

const catalogueOf = (packs) => ({ ok: true, fetched_at: Math.floor(Date.now() / 1000), packs });
let catalogue = catalogueOf([remotionPack, lemoPack, plainPack, connectorPack]);

// ---------- load packs.js ----------
const fakeAlpine = { store: () => ({ go() {} }) };
const fakeWindow = { ic: (name) => '<svg data-ic="' + name + '"></svg>', Alpine: fakeAlpine };
const previousAlpine = globalThis.Alpine;
globalThis.Alpine = fakeAlpine;
const packsJs = fs.readFileSync(path.join(repoRoot, 'dashboard', 'packs.js'), 'utf8');
new Function('window', 'document', 'fetch', packsJs)(fakeWindow, fakeDocument, () =>
  Promise.resolve({ json: () => Promise.resolve(catalogue) }),
);
const packs = fakeWindow.NaotaPacks || {};

// ---------- 1. the card ----------
const remotionCard = packs.theKho(remotionPack);
check(
  'an upstream-tracking card links to the right GitHub repo',
  remotionCard.includes('href="https://github.com/remotion-dev/skills"') &&
    remotionCard.includes('rel="noopener noreferrer"'),
);
check('the card says when the latest version was fetched', remotionCard.includes('2026-10-28'));
check('the card carries a git branch icon', remotionCard.includes('data-ic="git-branch"'));
check('a plain pack has no upstream line', !packs.theKho(plainPack).includes('kho-goc'));
check(
  'a pack with no upstream field at all (old store) does not break either',
  !packs.theKho({ ...plainPack, upstream: undefined }).includes('kho-goc'),
);
const hostileCard = packs.theKho(storePack({ upstream: { repo: 'a/b"><script>', synced: '' } }));
check('the repo name is escaped before it goes into HTML', !hostileCard.includes('<script>'));

async function drawTab(kind) {
  await packs.veKho({}, host, false, kind);
  return host.innerHTML;
}

(async () => {
  // ---------- 2. the tab ----------
  const repoTab = await drawTab('repo');
  check('there is a Recommended repos tab', repoTab.includes('data-kho-loai="repo"'));
  check(
    'the Recommended repos tab comes FIRST in the tab row',
    repoTab.indexOf('data-kho-loai="repo"') < repoTab.indexOf('data-kho-loai="agent"'),
  );
  check(
    'the repo tab lists every upstream-tracking pack, whatever its kind',
    repoTab.includes('naota.remotion') && repoTab.includes('naota.lemo'),
  );
  check(
    'the repo tab does not mix in plain packs',
    !repoTab.includes('naota.thuong') && !repoTab.includes('naota.kn'),
  );
  // The intro line under the tab was dropped (the cards speak for themselves).
  check('the repo tab no longer has a redundant intro line', !repoTab.includes('kho-goc-gt'));

  const skillTab = await drawTab('skill');
  check(
    'the Skills tab still shows its own upstream pack',
    skillTab.includes('naota.remotion') && skillTab.includes('naota.thuong'),
  );
  check("other tabs do not show the repo tab's intro line", !skillTab.includes('kho-goc-gt'));

  // ---------- 3. no upstream packs: no tab ----------
  catalogue = catalogueOf([plainPack, connectorPack]);
  const withoutUpstream = await drawTab('repo');
  check(
    'with no upstream-tracking pack there is no repo tab',
    !withoutUpstream.includes('data-kho-loai="repo"'),
  );
  check(
    'opening the repo tab directly with nothing in it falls back to Skills',
    /class="kho-tab on" data-kho-loai="skill"/.test(withoutUpstream),
  );

  globalThis.Alpine = previousAlpine;
  if (failed.length) {
    console.log(`FAIL - test_kho_repo_goc: ${failed.length} loi: ${failed.join('; ')}`);
    process.exit(1);
  }
  console.log('OK - test_kho_repo_goc: tat ca pass');
})();
