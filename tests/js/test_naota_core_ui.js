// Naota Core on the Partners page (dashboard/workspace.js).
//
//     node tests/js/test_naota_core_ui.js
'use strict';
const fs = require('fs');
const path = require('path');
const root = path.join(__dirname, '..', '..');

global.window = {
  t: (k) => k,
  ic: () => '',
  addEventListener() {},
  removeEventListener() {},
  matchMedia: () => ({ matches: false }),
};
global.document = {
  getElementById: () => null,
  createElement: () => ({ classList: { add() {}, remove() {} }, appendChild() {} }),
  body: { classList: { add() {}, remove() {} } },
};
global.localStorage = { getItem: () => null, setItem() {} };
require(path.join(root, 'dashboard', 'workspace.js'));
const W = window.NaotaWorkspace;
const src = fs.readFileSync(path.join(root, 'dashboard', 'workspace.js'), 'utf8');
const css = fs.readFileSync(path.join(root, 'dashboard', 'console.css'), 'utf8');
const vi = JSON.parse(fs.readFileSync(path.join(root, 'dashboard', 'i18n', 'vi.json'), 'utf8'));
const en = JSON.parse(fs.readFileSync(path.join(root, 'dashboard', 'i18n', 'en.json'), 'utf8'));

let fails = 0;
function check(name, cond, extra) {
  console.log((cond ? 'ok   ' : 'FAIL ') + name + (cond || !extra ? '' : '  ' + extra));
  if (!cond) fails++;
}

const core = {
  slug: 'naota-core',
  name: 'Naota Core',
  system: true,
  protected: true,
  pinned: true,
  last_chat_at: 0,
};
const ags = [
  { slug: 'b', name: 'Bống', pinned: true, last_chat_at: 99 },
  { slug: 'c', name: 'Cam', last_chat_at: 500 },
  core,
];
check(
  'sorting: Naota Core first, even ahead of pinned and more recent ones',
  W.sapXep(ags, 'last_chat_at')
    .map((x) => x.slug)
    .join(',') === 'naota-core,b,c',
);
const blocks = W.gomNhom(W.sapXep(ags, 'last_chat_at'), '*', [], (x) => x.slug === 'c');
check(
  'blocks: Naota Core alone in the first block, above needs-you and pinned',
  blocks[0].he === true &&
    blocks[0].items.map((x) => x.slug).join() === 'naota-core' &&
    blocks[1].can === true &&
    blocks[2].ghim === true &&
    blocks.reduce((n, b) => n + b.items.length, 0) === 3,
  JSON.stringify(blocks.map((b) => Object.keys(b))),
);
// "keep Naota Core exactly like the other agents; only it is the system one you cannot remove, it
// starts with my system prompt, and Auto is on and cannot be turned off".
check(
  'row: System badge, Auto switch always on and locked, no ... menu',
  /var isCore = isAgent && !!member\.system;/.test(src) &&
    /function cardLineInner\(member, isCore, max\) \{\s*return \(\s*\(isCore \? '<span class="ws-sys">' \+ escapeHtml\(t\('ws\.system_badge'\)\)/.test(
      src,
    ) &&
    /\(info\.isAgent \? cardLineHtml\(member, info\.isCore\) : ''\)/.test(src) &&
    /rowToggleHtml\(isCore \? coreAutoEntry\(member\) : view\.rs\[member\.slug\], \{\s*saving: !isCore && !!view\.rsSaving\[member\.slug\],\s*locked: isCore,\s*\}\)/.test(
      src,
    ) &&
    /function coreAutoEntry\(member\) \{[\s\S]{0,200}enabled: true,\s*status: 'active'/.test(src) &&
    /\(isCore \? '' : rowMoreButton\(member\)\)/.test(src) &&
    /class="ws-item-more"/.test(src),
);
const RA = fs.readFileSync(path.join(root, 'dashboard', 'resonance-agent.js'), 'utf8');
check(
  'a locked switch cannot be clicked',
  /options\.saving \|\| options\.locked \? ' disabled' : ''/.test(RA),
);
check(
  'right column: the same agent editor as every assistant, without Export and Delete',
  !/ws-core-card|NaotaCoreModel|wsCoreRename/.test(src) &&
    /if \(view\.loai === 'agent'\) drawAgentSettings\(box, entry\);/.test(src) &&
    /var acts = entry\.system \? '' : `<div class="ws-acts">\$\{exportDeleteHtml\(\)\}<\/div>`;\s*box\.innerHTML =\s*'<div class="ws-form" id="wsAgentForm"><\/div><div class="ws-auto-block" id="wsAuto"><\/div>' \+\s*acts;/.test(
      src,
    ) &&
    /if \(!entry\.system\) wireExportDelete\(box, entry, 'agent'\);/.test(src),
);
check(
  "opening it goes to the brain's default chat (where reports land)",
  /pickedSession \|\| forceNew\s*\?[\s\S]{0,120}: await findSession\(entry, isCurrent\)/.test(
    src,
  ) &&
    /if \(entry\.system\) \{\s*var core = await getJson\('\/naota-core\/session', \{\s*method: 'POST'/.test(
      src,
    ),
);
// veAuto run for real: cut out of the source and given a fake #wsAuto box plus the rows the server would send.
const vm = require('vm');
function autoShown(item, rs) {
  const box = { innerHTML: '', querySelector: () => null };
  const ctx = vm.createContext({
    window: { NaotaResonanceAgent: {} },
    mountAuto() {},
    autoIsOn: W.autoBat,
    autoNeedsConfirm: W.autoBlocked,
    view: { rs: rs, el: { querySelector: (q) => (q === '#wsAuto' ? box : null) } },
  });
  vm.runInContext(
    src.slice(src.indexOf('\tfunction drawAuto(entry) {'), src.indexOf('\tfunction mountAuto(')) +
      '\ndrawAuto(' +
      JSON.stringify(item) +
      ');',
    ctx,
  );
  return box.innerHTML.includes('id="wsResonance"');
}
check(
  'its Auto panel always shows',
  autoShown({ slug: 'naota-core', system: true }, {}) &&
    !/!entry \|\| entry\.system\) return;/.test(src),
);
check(
  'Auto panel: shown while on, hidden while off or unregistered',
  autoShown({ slug: 'a' }, { a: { enabled: true, status: 'active' } }) &&
    !autoShown({ slug: 'a' }, { a: { enabled: false, status: 'active' } }) &&
    !autoShown({ slug: 'a' }, {}),
);
// A recreated assistant said "Auto: needs confirming", but the block holding the two
// confirm buttons only drew for an assistant whose Auto was already on, which a `missing` one can never be.
check(
  'Auto panel: a missing or retired assistant shows it, so the confirm buttons are reachable',
  autoShown({ slug: 'a' }, { a: { enabled: true, status: 'missing' } }) &&
    autoShown({ slug: 'a' }, { a: { enabled: false, status: 'missing' } }) &&
    autoShown({ slug: 'a' }, { a: { enabled: false, status: 'retired' } }),
);
check(
  'the list asks the server for it (system=1)',
  /\/agents\?brain=' \+ brainParam \+ '&prompt=0&system=1'/.test(src),
);
check('i18n vi/en', vi['ws.system_badge'] === 'Hệ thống' && en['ws.system_badge'] === 'System');
check('CSS for the badge', css.includes('.ws-sys {') && !css.includes('.ws-core-card {'));
// The badge leaves the name's row
// and opens the line under it, before any tag chips.
const subSrc = src.slice(src.indexOf('\tvar MAX_CHIPS = 3;'), src.indexOf('\tfunction rowHtml('));
const subCtx = vm.createContext({
  t: (k) => k,
  escapeHtml: (s) => String(s),
  tagNames: (x) => x.tags || [],
});
vm.runInContext(subSrc + '\nglobalThis.cardSubHtml = cardLineHtml;', subCtx);
const coreSub = subCtx.cardSubHtml({ name: 'Naota Core', tags: ['Ops'] }, true);
check(
  'Naota Core card: System badge on the line under the name, then its tags',
  coreSub.startsWith(
    '<span class="ws-item-sub"><span class="ws-sys">ws.system_badge</span><span class="ws-tags"',
  ) &&
    coreSub.includes('title="Ops"') &&
    subCtx.cardSubHtml({ name: 'X' }, false) === '' &&
    !/<\/strong>[^\n]*ws-sys/.test(src),
  coreSub,
);
check(
  'CSS: the sub line is one row, chips shrink, 14px on phones',
  /\.ws-item-sub \{ display: flex;[^}]*overflow: hidden; \}/.test(css) &&
    /\.ws-item-sub \.ws-tags \{[^}]*flex-wrap: nowrap;/.test(css) &&
    /@media \(max-width: 900px\) \{\s*\.ws-item-sub \.ws-sys, \.ws-item-sub \.ws-tag \{ font-size: 14px;/.test(
      css,
    ),
);
check(
  'the separate Core card script is gone',
  !fs.existsSync(path.join(root, 'dashboard', 'core-model.js')) &&
    !fs.readFileSync(path.join(root, 'dashboard', 'index.html'), 'utf8').includes('core-model.js'),
);

if (fails) {
  console.log('\nFAIL ' + fails);
  process.exit(1);
}
console.log('\nOK test_naota_core_ui');
