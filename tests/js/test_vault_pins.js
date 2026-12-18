/* Pinned folders and folders open by default in the Vault tree (user request, 2026-11-11).
   The rules live in dashboard/vault-pins.js (pure, run here for real); console.js draws them.

       node tests/js/test_vault_pins.js
*/
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const D = path.join(__dirname, '../../dashboard');
const read = (f) => fs.readFileSync(path.join(D, f), 'utf8');
const P = require(path.join(D, 'vault-pins.js'));
let fails = 0;
function check(name, cond, extra) {
  console.log(
    (cond ? 'ok   ' : 'FAIL ') +
      name +
      (!cond && extra !== undefined ? '  ' + JSON.stringify(extra) : ''),
  );
  if (!cond) fails++;
}
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

// ---- paths: the tree speaks "relative to the browse ceiling", the lists speak "relative to the brain root" ----
const HOME = 'home/me/brains/A'; // a localhost ceiling above the brain
check(
  'a tree path inside the brain becomes a brain path',
  P.toBrain(HOME + '/wiki/concepts', HOME) === 'wiki/concepts',
);
check(
  'the brain root itself and a path outside the brain are not folders of the brain',
  P.toBrain(HOME, HOME) === null && P.toBrain('home/me/other', HOME) === null,
);
check(
  'with the ceiling at the brain root the two are the same path',
  P.toBrain('wiki', '') === 'wiki' && P.toTree('wiki', '') === 'wiki' && P.toBrain('', '') === null,
);
check(
  'a brain path goes back to the tree path',
  P.toTree('wiki/concepts', HOME) === HOME + '/wiki/concepts',
);

// ---- the lists ----
let prefs = P.clean({ pinned: ['wiki', '/wiki/', 'a\\b', '', null], open: 'x' });
check(
  'clean keeps each folder once, POSIX style, and always answers both lists',
  same(prefs, { pinned: ['wiki', 'a/b'], open: [] }),
  prefs,
);
const before = { pinned: ['wiki'], open: [] };
let next = P.toggled(before, 'pinned', 'projects/shop');
check(
  'toggled adds a folder at the end of the list',
  same(next, { pinned: ['wiki', 'projects/shop'], open: [] }),
  next,
);
check(
  'toggled does not touch the lists it was given',
  same(before, { pinned: ['wiki'], open: [] }),
);
next = P.toggled(next, 'pinned', 'wiki');
check(
  'toggled takes a folder out when it is already there',
  same(next.pinned, ['projects/shop']),
  next,
);
next = P.toggled(next, 'open', 'wiki');
check(
  'the two lists are independent: a folder can be open by default without being pinned',
  same(next, { pinned: ['projects/shop'], open: ['wiki'] }),
  next,
);

// ---- the root listing: pinned folders first ----
const ROOT = [
  { name: '01 - Daily', type: 'dir' },
  { name: 'projects', type: 'dir' },
  { name: 'wiki', type: 'dir' },
  { name: 'wiki', type: 'file', ext: '' },
  { name: 'README.md', type: 'file', ext: '.md' },
];
let parts = P.splitRoot(ROOT, { pinned: ['wiki', 'projects/shop/docs'], open: [] }, HOME);
check(
  'pinned folders come in the order they were pinned, each under the folder that holds it',
  same(
    parts.pinned.map((p) => [p.parent, p.item.name, p.item.type]),
    [
      [HOME, 'wiki', 'dir'],
      [HOME + '/projects/shop', 'docs', 'dir'],
    ],
  ),
  parts.pinned,
);
check(
  'a folder pinned from the brain root is not listed a second time below',
  same(
    parts.rest.map((it) => it.type + ':' + it.name),
    ['dir:01 - Daily', 'dir:projects', 'file:wiki', 'file:README.md'],
  ),
  parts.rest,
);
parts = P.splitRoot(ROOT, { pinned: [], open: ['wiki'] }, '');
check(
  'nothing pinned: the root is listed as it is',
  parts.pinned.length === 0 && parts.rest.length === ROOT.length,
);
parts = P.splitRoot(ROOT, { pinned: ['wiki'], open: [] }, '');
check(
  'with the ceiling at the brain root a pinned root folder sits under ""',
  parts.pinned[0].parent === '',
  parts.pinned,
);

// ---- what to unfold ----
check(
  'a folder shows by unfolding every folder above it, parents first',
  same(P.chain('projects/shop/docs', { pinned: [], open: [] }, HOME), [
    HOME + '/projects',
    HOME + '/projects/shop',
    HOME + '/projects/shop/docs',
  ]),
);
check(
  'the walk starts at the nearest pinned folder: its row is at the top, nothing above it has to unfold',
  same(
    P.chain('projects/shop/docs/api', { pinned: ['projects', 'projects/shop'], open: [] }, HOME),
    [HOME + '/projects/shop', HOME + '/projects/shop/docs', HOME + '/projects/shop/docs/api'],
  ),
);
let plan = P.openPlan({ pinned: ['wiki'], open: ['wiki', 'projects/shop', 'projects/blog'] }, HOME);
check(
  'the open-by-default plan unfolds parents before children, each folder once',
  same(plan, [
    HOME + '/wiki',
    HOME + '/projects',
    HOME + '/projects/shop',
    HOME + '/projects/blog',
  ]),
  plan,
);
check(
  'nothing open by default: nothing to unfold',
  P.openPlan({ pinned: ['wiki'], open: [] }, HOME).length === 0,
);

// ---- load / save against a fake server ----
function makeEnv() {
  const env = {
    calls: [],
    reply: { ok: true, pinned: ['wiki'], open: [] },
    status: 200,
    down: false,
  };
  const win = {};
  const ctx = {
    window: win,
    FormData: function () {
      this.data = {};
      this.append = (k, v) => {
        this.data[k] = v;
      };
    },
    fetch: (url, opt) => {
      env.calls.push({ url, body: opt && opt.body && opt.body.data });
      if (env.down) return Promise.reject(new Error('offline'));
      return Promise.resolve({ ok: env.status === 200, json: () => Promise.resolve(env.reply) });
    },
    encodeURIComponent,
    JSON,
    Promise,
    Array,
    String,
  };
  vm.createContext(ctx);
  vm.runInContext(read('vault-pins.js'), ctx);
  env.api = win.NaotaVaultPins;
  return env;
}

(async () => {
  let e = makeEnv();
  check(
    'before anything is read the lists are empty',
    same(e.api.current('A'), { pinned: [], open: [] }),
  );
  const both = await Promise.all([e.api.load('A'), e.api.load('A')]);
  check(
    'two draws of the same tree share one read',
    e.calls.length === 1 && same(both[0], { pinned: ['wiki'], open: [] }),
    e.calls,
  );
  check('the read names the brain', e.calls[0].url === '/files/tree-prefs?brain=A');
  await e.api.load('A');
  check('a later draw reuses what was read', e.calls.length === 1);
  e.reply = { ok: true, pinned: ['wiki', 'notes'], open: ['wiki'] };
  await e.api.load('A', true);
  check(
    'a forced read (Refresh, after a rename) asks the server again',
    e.calls.length === 2 && same(e.api.current('A'), { pinned: ['wiki', 'notes'], open: ['wiki'] }),
  );
  await e.api.load('B');
  check('each brain has its own lists', e.calls[2].url === '/files/tree-prefs?brain=B');

  e.reply = { ok: true, pinned: ['notes'], open: ['wiki'] };
  const saving = e.api.save('A', { pinned: ['notes'], open: ['wiki'] });
  check(
    'save shows the new lists at once, before the server answers',
    same(e.api.current('A'), { pinned: ['notes'], open: ['wiki'] }),
  );
  const sent = e.calls[e.calls.length - 1];
  check(
    'save posts both lists as JSON for that brain',
    sent.url === '/files/tree-prefs' &&
      same(sent.body, { brain: 'A', pinned: '["notes"]', open: '["wiki"]' }),
    sent,
  );
  check('save resolves true when the server took it', (await saving) === true);

  e.status = 500;
  let ok = await e.api.save('A', { pinned: [], open: [] });
  check(
    'a refused save resolves false and the lists go back',
    ok === false && same(e.api.current('A'), { pinned: ['notes'], open: ['wiki'] }),
  );
  e.down = true;
  ok = await e.api.save('A', { pinned: [], open: [] });
  check(
    'a save while offline resolves false and the lists go back',
    ok === false && same(e.api.current('A'), { pinned: ['notes'], open: ['wiki'] }),
  );
  const offline = await e.api.load('C');
  check(
    'a failed read still answers empty lists so the tree draws',
    same(offline, { pinned: [], open: [] }),
  );
  const known = await e.api.load('A', true);
  check(
    'a failed forced read keeps what was known',
    same(known, { pinned: ['notes'], open: ['wiki'] }),
  );

  // ---- how console.js uses it ----
  const con = read('console.js');
  const html = read('index.html');
  const at = html.indexOf('/static/vault-pins.js?v=');
  check(
    'vault-pins.js loads on the page, before console.js',
    at > 0 && at < html.indexOf('/static/console.js?v='),
  );
  const fn = (name) => {
    const m = con.match(
      new RegExp('\t(?:async )?function ' + name + '\\([^)]*\\) \\{[\\s\\S]*?\\n\t\\}'),
    );
    return m ? m[0] : '';
  };
  // Local names are the code's own business: read them out of each function, then check the shape.
  const Q = `['"]`;
  const name = (src, re) => (src.match(re) || [])[1] || '\u0000';
  const render = fn('renderVaultTree');
  const rPins = name(render, /(\w+) = window\.NaotaVaultPins/);
  const rFresh = name(render, /(\w+) = !\((\w+) && \2\.keepState\)/);
  const rSplit =
    render.match(
      new RegExp('const (\\w+) = ' + rPins + '\\.splitRoot\\((\\w+), (\\w+), (\\w+)\\)'),
    ) || [];
  check(
    'the tree waits for the lists together with the root listing, not one after the other',
    new RegExp(
      'Promise\\.all\\(\\[_vtList\\(null\\), ' +
        rPins +
        '\\.load\\(fbrain\\(\\), ' +
        rFresh +
        '\\)\\]\\)',
    ).test(render),
  );
  check(
    'a fresh draw (page load, Refresh, another brain) asks the server for the lists again, a redraw does not',
    /(\w+) = !\((\w+) && \2\.keepState\)/.test(render),
  );
  check(
    'pinned folders are drawn in their own zone above the rest',
    rSplit.length > 0 &&
      new RegExp('className = ' + Q + 'vt-pins' + Q).test(render) &&
      render.indexOf(rSplit[1] + '.pinned.forEach') > 0 &&
      render.indexOf(rSplit[1] + '.pinned.forEach') < render.indexOf(rSplit[1] + '.rest.forEach'),
  );
  check(
    'a fresh draw unfolds the folders open by default, a redraw after an edit does not',
    rSplit.length > 0 &&
      new RegExp(
        'if \\(' +
          rFresh +
          '\\) await _vtOpenPaths\\(' +
          rPins +
          '\\.openPlan\\(' +
          rSplit[3] +
          ', ' +
          rSplit[4] +
          '\\)\\)',
      ).test(render),
  );
  const rebuild = fn('_vtRebuildReExpand');
  const bFresh = name(rebuild, /const (\w+) = !\w+\.querySelector\(['"]\.vt-node['"]\)/);
  check(
    'a redraw keeps exactly what was open (so a folder just closed by hand stays closed)',
    new RegExp('await renderVaultTree\\(\\{ keepState: !' + bFresh + ' \\}\\)').test(rebuild) &&
      /const (\w+) = !(\w+)\.querySelector\(['"]\.vt-node['"]\)/.test(rebuild) &&
      /const (\w+) = document\.getElementById\(['"]vaultTree['"]\)/.test(rebuild),
  );
  check(
    'a redraw remembers which copy of a pinned folder was open (top zone or its usual place)',
    /want\((\w+)\.dataset\.rel, !!\1\.closest\(['"]\.vt-pins['"]\)\)/.test(rebuild),
  );
  const toggle = fn('_vtTogglePref');
  const tArgs = toggle.match(/function _vtTogglePref\((\w+), (\w+), (\w+)\)/) || [];
  const tOn = name(toggle, /const (\w+) = \w+\.has\(/);
  check(
    'pinning redraws from the listings already loaded, without asking the server for every open folder',
    /if \(!keepCache\) \{\s*_vtCache\.clear\(\);\s*_vtIndex = null;\s*\}/.test(rebuild) &&
      new RegExp(
        'await _vtRebuildReExpand\\(' +
          tArgs[3] +
          ' === ' +
          Q +
          'open' +
          Q +
          ' && ' +
          tOn +
          ' \\? ' +
          tArgs[1] +
          ' : null, true\\)',
      ).test(toggle),
  );
  // One "..." button per row; every action of the row is in the pop-up it opens (owner, 2026-11-11).
  const row = fn('_vtRowEl');
  const buttons = (row.match(/<button /g) || []).length;
  check(
    'a row carries exactly one button, the three dots',
    buttons === 1 && /data-a="more"/.test(row) && /ic\(['"]ellipsis['"]\)/.test(row),
    buttons,
  );
  // _vtRowEl(it, parent, ...): rel, it and isDir are the row's own path, entry and folder flag
  const rowIt = name(row, /function _vtRowEl\((\w+),/);
  const rowRel = name(row, /const (\w+) = \w+ \? \w+ \+ '\/' \+ \w+\.name : \w+\.name;/);
  const rowDir = name(row, /const (\w+) = \w+\.type === ['"]dir['"];/);
  check(
    'the three dots open the row menu and do not unfold the folder under them',
    new RegExp(
      '(\\w+)\\.onclick = \\((\\w+)\\) => \\{\\s*\\2\\.stopPropagation\\(\\);\\s*_vtRowMenu\\(\\1, ' +
        rowRel +
        ', ' +
        rowIt +
        ', ' +
        rowDir +
        '\\);\\s*\\}',
    ).test(row),
  );
  check(
    'the button says what it is to a screen reader',
    /aria-label="\$\{esc\(window\.t\(['"]cs\.vt_more['"]\)\)\}"/.test(row) &&
      /aria-haspopup="menu"/.test(row),
  );
  const rowMenu = fn('_vtRowMenu');
  // _vtRowMenu(btn, rel, it, isDir)
  const [, , mRel, mIt, mDir] =
    rowMenu.match(/function _vtRowMenu\((\w+), (\w+), (\w+), (\w+)\)/) || [];
  const re = (s) =>
    new RegExp(s.replace(/REL/g, mRel).replace(/IT/g, mIt).replace(/DIR/g, mDir).replace(/Q/g, Q));
  check(
    'the row menu holds every action the row buttons had: create file, create folder, download, rename, delete',
    re('_vtAddFile\\(REL, DIR\\)').test(rowMenu) &&
      re('_vtAddFolder\\(REL, DIR\\)').test(rowMenu) &&
      re('if \\(DIR\\) _dlFolder\\(REL, IT\\.name\\);\\s*else _dlFile\\(REL\\)').test(rowMenu) &&
      re('_vtRename\\(REL, IT\\.name\\)').test(rowMenu) &&
      re('_vtDelete\\(REL, IT\\.name, DIR\\)').test(rowMenu),
  );
  check(
    'delete is the last line and is marked as dangerous',
    re(
      'danger: true,\\s*run: \\(\\) => _vtDelete\\(REL, IT\\.name, DIR\\),?\\s*\\},\\s*\\]\\);',
    ).test(rowMenu),
  );
  check(
    'a file row words its create lines as "here", a folder row as "inside"',
    re('DIR \\? Qcs\\.vt_create_fileQ : Qcs\\.vt_create_file_hereQ').test(rowMenu) &&
      re('DIR \\? Qcs\\.vt_create_dirQ : Qcs\\.vt_create_dir_hereQ').test(rowMenu),
  );
  const menu = fn('_vtPinItems');
  check(
    'the pin lines are part of the row menu',
    re('\\.\\.\\._vtPinItems\\(REL, DIR\\)').test(rowMenu),
  );
  check(
    'only a folder of the brain gets the pin lines',
    /function _vtPinItems\((\w+), (\w+)\) \{\s*const (\w+) = window\.NaotaVaultPins;\s*const (\w+) = \2 \? \3\.toBrain\(\1, _vtHome \|\| ['"]['"]\) : null;\s*if \(!\4\) return \[\];/.test(
      menu,
    ),
  );
  const pinOn = name(menu, /icon: (\w+) \? ['"]pin-off['"]/);
  const openOn = name(menu, /icon: (\w+) \? ['"]folder['"]/);
  check(
    'the menu offers both switches, worded by their current state',
    new RegExp(pinOn + ' \\? ' + Q + 'cs\\.vt_unpin' + Q + ' : ' + Q + 'cs\\.vt_pin' + Q).test(
      menu,
    ) &&
      new RegExp(
        openOn + ' \\? ' + Q + 'cs\\.vt_open_off' + Q + ' : ' + Q + 'cs\\.vt_open_on' + Q,
      ).test(menu) &&
      new RegExp('const ' + pinOn + ' = \\w+\\.has\\(\\w+\\.pinned,').test(menu) &&
      new RegExp(openOn + ' = \\w+\\.has\\(\\w+\\.open,').test(menu),
  );
  check(
    'a save that fails says so and redraws the lists the server has',
    /const (\w+) = \w+\.save\([^]*?if \(!\(await \1\)\) \{\s*alert\(window\.t\(['"]app\.err_net['"]\)\);\s*await _vtRebuildReExpand\(null, true\);/.test(
      toggle,
    ),
  );
  check(
    'rename and delete read the lists again: the server moved or dropped the entries',
    /await _vtReloadPins\(\);\s*await _vtRebuildReExpand\(null\);/.test(fn('_vtRename')) &&
      /await _vtReloadPins\(\);\s*await _vtRebuildReExpand\(null\);/.test(fn('_vtDelete')),
  );
  const vi = JSON.parse(read('i18n/vi.json')),
    en = JSON.parse(read('i18n/en.json'));
  const keys = [
    'cs.vt_more',
    'cs.vt_create_file_here',
    'cs.vt_create_dir_here',
    'cs.vt_pin',
    'cs.vt_unpin',
    'cs.vt_open_on',
    'cs.vt_open_off',
    'cs.vt_pinned',
    'cs.vt_create_file',
    'cs.vt_create_dir',
    'cs.fm_zip_btn',
    'common.download',
    'cs.fm_rename',
    'common.delete',
  ];
  check(
    'every label exists in Vietnamese and in English',
    keys.every((k) => vi[k] && en[k] && vi[k] !== en[k]),
    keys.filter((k) => !vi[k] || !en[k]),
  );
  const css = read('style.css');
  check(
    'the pinned zone and the pin mark are styled',
    /\.vt-pins \{/.test(css) && /\.vt-pinmark \{/.test(css),
  );
  check(
    'the pin mark stays visible on a touch screen and under the pointer (the row no longer has a lit pin button)',
    !/\.vt-pinmark \{ display: none; \}/.test(css),
  );

  // ---- the pop-up itself, run for real with a small fake DOM ----
  const menuFn = fn('_vtMenu');
  const mk = (vw, vh, rect, size) => {
    const el = {
      style: {},
      attrs: {},
      buttons: [],
      removed: false,
      open: false,
      focused: false,
      setAttribute(k, v) {
        this.attrs[k] = v;
      },
      set innerHTML(h) {
        this.html = h;
        this.buttons = [...h.matchAll(/<button [^>]*data-i="(\d+)"[^>]*>/g)].map((m) => ({
          dataset: { i: m[1] },
          cls: m[0],
          focus: () => {
            el.focused = m[1];
          },
        }));
      },
      querySelectorAll() {
        return this.buttons;
      },
      querySelector() {
        return this.buttons[0];
      },
      showPopover() {
        this.open = true;
      },
      matches() {
        return this.open;
      },
      addEventListener() {},
      remove() {
        this.removed = true;
      },
      get offsetWidth() {
        return size.w;
      },
      get offsetHeight() {
        return size.h;
      },
    };
    const doc = { getElementById: () => null, createElement: () => el, body: { appendChild() {} } };
    const run = new Function('document', 'window', 'ic', 'esc', menuFn + '; return _vtMenu;')(
      doc,
      { innerWidth: vw, innerHeight: vh },
      (n) => '[' + n + ']',
      (x) => x,
    );
    return { el, open: (items) => run({ getBoundingClientRect: () => rect }, items) };
  };
  const ran = [];
  const ITEMS = [
    { icon: 'file-text', label: 'New', run: () => ran.push('new') },
    { sep: true },
    { icon: 'trash-2', label: 'Delete', danger: true, run: () => ran.push('del') },
  ];
  let m = mk(1200, 800, { left: 300, top: 100, bottom: 120 }, { w: 220, h: 300 });
  m.open(ITEMS);
  check(
    'the pop-up opens just under the button',
    m.el.open && m.el.style.top === '124px' && m.el.style.left === '300px',
    m.el.style,
  );
  check(
    'a separator is a line, not a button; the dangerous line is marked',
    m.el.buttons.length === 2 &&
      /<hr>/.test(m.el.html) &&
      /class="danger"/.test(m.el.buttons[1].cls) &&
      !/class="danger"/.test(m.el.buttons[0].cls),
  );
  check('the first line takes the focus, for the keyboard', m.el.focused === '0');
  m.el.buttons[1].onclick();
  check(
    'choosing a line closes the pop-up and runs that line, counting past the separator',
    m.el.removed && same(ran, ['del']),
    ran,
  );
  m = mk(1200, 800, { left: 300, top: 700, bottom: 720 }, { w: 220, h: 300 });
  m.open(ITEMS);
  check(
    'with no room below, the pop-up opens above the button',
    m.el.style.top === '396px',
    m.el.style,
  );
  m = mk(390, 500, { left: 350, top: 250, bottom: 270 }, { w: 220, h: 480 });
  m.open(ITEMS);
  check(
    'on a small screen it never leaves the screen, left or top',
    m.el.style.left === '162px' && m.el.style.top === '8px',
    m.el.style,
  );

  if (fails) {
    console.log('\nFAIL - test_vault_pins: ' + fails);
    process.exit(1);
  }
  console.log('\nOK - test_vault_pins');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
