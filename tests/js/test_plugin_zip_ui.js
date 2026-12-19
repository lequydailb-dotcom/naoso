// Dashboard side of "Install from .zip" on the Plugins page.
//
//     node tests/js/test_plugin_zip_ui.js
//
// Promises kept here:
//   1. `pluginZipView` is pure and draws only from the /plugins/inspect answer: each tool with its
//      min_mode (anything unknown becomes readonly), the notes to show, how many files overflow.
//   2. Nothing installs before Install is clicked, and the install sends the sha256 that was
//      INSPECTED.
//   3. Over an installed plugin, Install stays disabled until "Replace the installed version" is
//      switched on; only then does the request carry `replace: true`.
//   4. A whole store pack zip opens the PACK confirmation and installs through /packs/install.
//   5. A file that is not a .zip never reaches the server.
//
// Approach: load the module and CALL it against a fake DOM, as test_cai_goi_di_kem.js does.
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '..', '..');
const failedNames = [];
function check(name, passed, detail) {
  const extra = !passed && detail ? `  [${detail}]` : '';
  console.log(`${passed ? 'ok   ' : 'FAIL '}${name}${extra}`);
  if (!passed) failedNames.push(name);
}

const noClasses = () => ({ add() {}, remove() {}, contains: () => false });

// An element of the modal, built from what the current modal HTML says about that id.
function modalElement(id, html) {
  const pressed = html.match(new RegExp('id="' + id + '"[^>]*aria-pressed="(\\w+)"'));
  return {
    id,
    onclick: null,
    onchange: null,
    textContent: '',
    files: null,
    _pressed: pressed ? pressed[1] : 'false',
    disabled: new RegExp('id="' + id + '"[^>]*\\sdisabled[\\s>]').test(html),
    focus() {},
    setAttribute(name, value) {
      if (name === 'aria-pressed') this._pressed = value;
    },
    getAttribute(name) {
      return name === 'aria-pressed' ? this._pressed : null;
    },
    classList: noClasses(),
    querySelectorAll: () => [],
    addEventListener() {},
    appendChild() {},
    style: {},
  };
}

// The pack modal plus a document that hands out elements found in the modal's HTML. Rewriting
// the modal's innerHTML forgets every element handed out before.
function makeDocument() {
  const handedOut = new Map();
  const modal = {
    id: 'packModal',
    className: '',
    onclick: null,
    _html: '',
    set innerHTML(html) {
      this._html = html;
      handedOut.clear();
    },
    get innerHTML() {
      return this._html;
    },
    classList: noClasses(),
    querySelectorAll: () => [],
    querySelector: () => null,
    addEventListener() {},
    style: {},
  };
  const doc = {
    getElementById(id) {
      if (id === 'packModal') return modal;
      if (!modal._html.includes(`id="${id}"`)) return null;
      if (!handedOut.has(id)) handedOut.set(id, modalElement(id, modal._html));
      return handedOut.get(id);
    },
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: () => ({ innerHTML: '', appendChild() {} }),
    body: { appendChild() {} },
  };
  return { doc, modal };
}

const PACKS_SOURCE = fs.readFileSync(path.join(ROOT, 'dashboard', 'packs.js'), 'utf8');
const SHA = 'c'.repeat(64);

// A /plugins/inspect answer for a small, new, valid plugin; `overrides` replaces fields.
function inspectAnswer(overrides) {
  return {
    ok: true,
    kind: 'plugin',
    staging_id: SHA,
    sha256: SHA,
    filename: 'demo.zip',
    size: 900,
    unpacked: 2048,
    slug: 'zip-demo',
    name: 'Zip demo',
    version: '1.2.0',
    author: 'Test',
    description: 'Echo tool.',
    tools: [{ name: 'zip_demo_echo', min_mode: 'safe' }],
    hooks: [],
    files: [
      { path: 'plugin.py', size: 100 },
      { path: 'plugin.yaml', size: 80 },
    ],
    file_count: 2,
    py_files: ['plugin.py'],
    enabled_in_zip: true,
    existing: null,
    vault_shadow: false,
    user_gate: true,
    target: '/state/plugins/zip-demo',
    ...(overrides || {}),
  };
}

function parseBody(init) {
  const raw = (init && typeof init.body === 'string' && init.body) || '{}';
  try {
    return JSON.parse(raw);
  } catch (err) {
    return {};
  }
}

// Load packs.js with a fetch that logs every call and answers inspect with `inspectResult`.
function loadPacks(inspectResult) {
  const { doc, modal } = makeDocument();
  const calls = [];
  const win = { ic: () => '', Alpine: { store: () => ({ go() {} }) } };
  function fakeFetch(url, init) {
    const body = parseBody(init);
    calls.push({ url, body });
    const answers = {
      '/plugins/inspect': () => inspectResult,
      '/plugins/install': () => ({
        ok: true,
        slug: 'zip-demo',
        enabled: false,
        replaced: !!body.replace,
      }),
      '/packs/install': () => ({ ok: true, id: 'acme.pz' }),
    };
    const answer = answers[url] ? answers[url]() : { ok: true };
    return Promise.resolve({ json: () => Promise.resolve(answer) });
  }
  const savedAlpine = globalThis.Alpine;
  globalThis.Alpine = win.Alpine;
  new Function('window', 'document', 'fetch', PACKS_SOURCE)(win, doc, fakeFetch);
  globalThis.Alpine = savedAlpine;
  return { packs: win.NaotaPacks || {}, calls, modal, doc };
}

const nextTick = () => new Promise((resolve) => setTimeout(resolve, 0));
const posted = (app, url) => app.calls.some((call) => call.url === url);
const findCall = (app, url) => app.calls.find((call) => call.url === url);

// Open the zip installer, choose a file named `fileName`, and return a getter for the done result.
async function chooseFile(app, fileName) {
  let finished = null;
  app.packs.caiPluginZip({
    brain: 'brain-a',
    xong: (result) => {
      finished = result;
    },
  });
  const input = app.doc.getElementById('pkTepHop');
  input.files = [{ name: fileName }];
  input.onchange();
  for (let round = 0; round < 3; round++) await nextTick();
  return () => finished;
}

function checkPureView() {
  const { packs } = loadPacks(inspectAnswer());
  check(
    'packs.js exposes caiPluginZip + pluginZipView',
    typeof packs.caiPluginZip === 'function' && typeof packs.pluginZipView === 'function',
  );
  const busy = packs.pluginZipView(
    inspectAnswer({
      tools: [
        { name: 'a', min_mode: 'full' },
        { name: 'b', min_mode: 'weird' },
      ],
      existing: { version: '1.0.0' },
      vault_shadow: true,
      user_gate: false,
      files: Array.from({ length: 15 }, (_, i) => ({ path: 'f' + i + '.py', size: 1 })),
      file_count: 15,
    }),
  );
  const expectedTools = [
    { name: 'a', mm: 'full' },
    { name: 'b', mm: 'readonly' },
  ];
  check(
    'view: tool min_mode kept, unknown becomes readonly',
    JSON.stringify(busy.tools) === JSON.stringify(expectedTools),
    JSON.stringify(busy.tools),
  );
  check(
    'view: notes off, exists, vault, gate',
    JSON.stringify(busy.notes) === JSON.stringify(['off', 'exists', 'vault', 'gate']),
    JSON.stringify(busy.notes),
  );
  check('view: 12 files shown, 3 more', busy.files.length === 12 && busy.moreFiles === 3);
  check('view: replace needed over an existing plugin', busy.needsReplace === true);
  const plain = packs.pluginZipView(inspectAnswer());
  check(
    'view: plain plugin needs no replace, only the off note',
    plain.needsReplace === false && JSON.stringify(plain.notes) === '["off"]',
  );
}

async function checkFreshInstall() {
  const app = loadPacks(inspectAnswer());
  const finished = await chooseFile(app, 'demo.zip');
  const html = app.modal.innerHTML;
  check('inspect called with the brain', posted(app, '/plugins/inspect'));
  check('nothing installed before the click', !posted(app, '/plugins/install'));
  check('confirmation shows the red code warning', html.includes('pkm-canh do'));
  check(
    'confirmation shows tool + min_mode',
    html.includes('zip_demo_echo') && html.includes('được ghi file'),
  );
  check('confirmation shows the forced-off note', html.includes('ghi sẵn là bật'));
  const installButton = app.doc.getElementById('pzCai');
  check('install button enabled for a new plugin', installButton && !installButton.disabled);
  await installButton.onclick();
  await nextTick();
  const install = findCall(app, '/plugins/install');
  const body = install && install.body;
  check(
    'install sends the inspected sha256, no replace',
    install &&
      body.consent_sha256 === SHA &&
      body.staging_id === SHA &&
      body.replace === false &&
      body.brain === 'brain-a',
    JSON.stringify(body),
  );
  const result = finished();
  check(
    'page told about the install',
    result && result.kind === 'plugin' && result.slug === 'zip-demo',
  );
}

async function checkReplaceExisting() {
  const app = loadPacks(inspectAnswer({ existing: { version: '1.0.0', enabled: true } }));
  await chooseFile(app, 'demo.zip');
  const installButton = app.doc.getElementById('pzCai');
  check(
    'over an existing plugin: install disabled',
    installButton && installButton.disabled === true,
  );
  await installButton.onclick();
  await nextTick();
  check('disabled click sends nothing', !posted(app, '/plugins/install'));
  app.doc.getElementById('pzThay').onclick();
  check('replace toggle enables install', installButton.disabled === false);
  await installButton.onclick();
  await nextTick();
  const install = findCall(app, '/plugins/install');
  check(
    'install carries replace: true',
    install && install.body.replace === true,
    JSON.stringify(install && install.body),
  );
}

async function checkPackZip() {
  const app = loadPacks({
    ok: true,
    kind: 'pack',
    tier: 'code',
    id: 'acme.pz',
    name: { en: 'Pz' },
    staging_id: SHA,
    sha256: SHA,
    py_files: ['plugins/pz/plugin.py'],
    plugins: ['pz'],
  });
  const finished = await chooseFile(app, 'pack.zip');
  check(
    'pack zip: pack confirmation drawn',
    app.modal.innerHTML.includes('id="pkCai"') && !app.modal.innerHTML.includes('id="pzCai"'),
  );
  app.doc.getElementById('pkCai').onclick();
  await nextTick();
  await nextTick();
  const packInstall = findCall(app, '/packs/install');
  check(
    'pack zip installs through /packs/install with the inspected sha',
    packInstall && packInstall.body.consent_sha256 === SHA,
  );
  check('pack zip never posts /plugins/install', !posted(app, '/plugins/install'));
  check('page told about the pack install', finished() && finished().kind === 'pack');
}

async function checkNotAZip() {
  const app = loadPacks(inspectAnswer());
  await chooseFile(app, 'plugin.tar.gz');
  check('non-zip never reaches the server', !app.calls.length);
}

(async () => {
  checkPureView();
  await checkFreshInstall();
  await checkReplaceExisting();
  await checkPackZip();
  await checkNotAZip();

  if (failedNames.length) {
    console.log('\nFAIL - test_plugin_zip_ui: ' + failedNames.length);
    process.exit(1);
  }
  console.log('\nOK - test_plugin_zip_ui');
})();
