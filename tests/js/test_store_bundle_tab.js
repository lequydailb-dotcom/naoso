// Naota Store: packs of kind `bundle` (several kinds shipped together, such as naota.crm) get
// their own tab (2026-11-11).
//
//     node tests/js/test_store_bundle_tab.js
//
// Previously no tab covered kind `bundle`, and search only looks inside the open tab, so the
// Store's only bundle could not be found, installed, updated or removed from this page. The tab
// appears only while the catalog holds such a pack. The test renders the real grid (`veKho`)
// instead of grepping the source.
'use strict';
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');

let failureCount = 0;
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failureCount++;
}

// Just enough DOM for packs.js to render into a string.
const fakeElement = () => ({
  style: {},
  classList: { add() {}, remove() {} },
  querySelectorAll: () => [],
  appendChild() {},
});
const fakeDocument = {
  activeElement: null,
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: fakeElement,
  body: { appendChild() {} },
};
const gridHost = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [] };

const PACK_DEFAULTS = {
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
const makePack = (overrides) => Object.assign({}, PACK_DEFAULTS, overrides);

const skillPack = makePack({ id: 'naota.skill-a' });
const toolPack = makePack({ id: 'naota.tool-a', kind: 'tool' });
const crmBundle = makePack({
  id: 'naota.crm',
  kind: 'bundle',
  tier: 'code',
  name: { vi: 'Quan ly khach hang (CRM)' },
});

// The catalog the fake fetch hands back; each scenario swaps in its own list of packs.
let catalog;
function useCatalog(packs) {
  catalog = { ok: true, fetched_at: Math.floor(Date.now() / 1000), packs };
}
useCatalog([skillPack, toolPack, crmBundle]);

const fakeWindow = {
  ic: (name) => '<svg data-ic="' + name + '"></svg>',
  Alpine: { store: () => ({ go() {} }) },
};
const previousAlpine = globalThis.Alpine;
globalThis.Alpine = fakeWindow.Alpine;
const packsSource = fs.readFileSync(path.join(repoRoot, 'dashboard', 'packs.js'), 'utf8');
const fakeFetch = () => Promise.resolve({ json: () => Promise.resolve(catalog) });
new Function('window', 'document', 'fetch', packsSource)(fakeWindow, fakeDocument, fakeFetch);
const naotaPacks = fakeWindow.NaotaPacks || {};

// Render the Store grid with one tab open and return the resulting HTML.
async function renderTab(kind) {
  await naotaPacks.veKho({}, gridHost, false, kind);
  return gridHost.innerHTML;
}

(async () => {
  const skillTab = await renderTab('skill');
  check(
    'a catalog holding a bundle draws a Bundle tab',
    skillTab.includes('data-kho-loai="bundle"'),
  );
  check(
    'the Bundle tab sits last, after Connector',
    skillTab.indexOf('data-kho-loai="bundle"') > skillTab.indexOf('data-kho-loai="connector"'),
  );
  check('the phone dropdown offers Bundle as well', skillTab.includes('<option value="bundle"'));
  check(
    'the bundle pack does not show up on another tab',
    !skillTab.includes('naota.crm') && skillTab.includes('naota.skill-a'),
  );

  const bundleTab = await renderTab('bundle');
  check(
    'the Bundle tab opens as the active tab',
    /class="kho-tab on" data-kho-loai="bundle"/.test(bundleTab),
  );
  check(
    'the Bundle tab shows the CRM pack and no pack of another kind',
    bundleTab.includes('naota.crm') &&
      !bundleTab.includes('naota.skill-a') &&
      !bundleTab.includes('naota.tool-a'),
  );

  // An installed bundle with a newer version: the update strip offers a chip for its tab.
  const outdatedCrm = Object.assign({}, crmBundle, {
    installed: true,
    installed_version: '1.0.0',
    version: '1.1.0',
  });
  useCatalog([skillPack, outdatedCrm]);
  const withUpdate = await renderTab('skill');
  check(
    'an installed bundle is counted on its tab',
    /data-kho-loai="bundle">[^<]*<span class="kho-dem">1<\/span>/.test(withUpdate),
  );
  check(
    'a bundle with a newer version gets a chip in the update strip',
    withUpdate.includes('data-kho-moi="bundle"'),
  );

  // Catalog without any bundle: no tab, and asking for Bundle lands on Skill.
  useCatalog([skillPack, toolPack]);
  const noBundle = await renderTab('bundle');
  check(
    'a catalog without a bundle draws no Bundle tab',
    !noBundle.includes('data-kho-loai="bundle"'),
  );
  check(
    'asking for the Bundle tab then falls back to Skill',
    /class="kho-tab on" data-kho-loai="skill"/.test(noBundle),
  );

  // A pack with an empty kind goes to Bundle instead of disappearing.
  useCatalog([skillPack, makePack({ id: 'naota.no-kind', kind: '' })]);
  check(
    'a pack with no kind appears on the Bundle tab',
    (await renderTab('bundle')).includes('naota.no-kind'),
  );

  globalThis.Alpine = previousAlpine;
  if (failureCount) {
    console.log('\nFAIL - test_store_bundle_tab: ' + failureCount);
    process.exit(1);
  }
  console.log('\nOK - test_store_bundle_tab');
})();
