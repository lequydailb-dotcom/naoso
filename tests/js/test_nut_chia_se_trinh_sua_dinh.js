/* The Share button must exist in BOTH places a file can be opened, not just the modal editor.

       node tests/js/test_nut_chia_se_trinh_sua_dinh.js

   Reported bug: "I opened a file and there is no share button anywhere". Correct: Naota has
   TWO quite different file views and the earlier change only put the button in one of them.

     - modal editor   (dashboard/file-editor.js, pops up mid-screen, opened from a chat link)
     - docked editor  (dashboard/console.js #noteEditor, opened from the vault tree on the left)

   The vault tree is the most common way to open a file, so in practice there was no button.

   This test RUNS both functions rather than pattern-matching their source: console.js's
   _neCommonBtns has to PRODUCE a Share button, and file-editor.js's shareBtn has to draw the
   link bar into the container it is given (hostEl), not always into the modal's own bar,
   otherwise the docked view cannot reuse it. Why running matters is told in
   test_pet_trang_cai_dat.js: a regex check once passed while the real page was blank. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');
const readDashboardFile = (...parts) =>
  fs.readFileSync(path.join(repoRoot, 'dashboard', ...parts), 'utf8');

const failedLabels = [];
function check(label, passed, detail) {
  const suffix = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failedLabels.push(label);
}

// ---- A tiny fake DOM: enough to build buttons and remember what was appended where ----
function makeClassList() {
  const names = new Set();
  return {
    add: (name) => names.add(name),
    remove: (name) => names.delete(name),
    contains: (name) => names.has(name),
  };
}

function makeElement(tag) {
  let markup = '';
  const node = {
    tagName: String(tag || 'div').toUpperCase(),
    children: [],
    classList: makeClassList(),
    style: {},
    onclick: null,
    setAttribute() {},
    addEventListener() {},
    select() {},
    querySelector: () => null,
    querySelectorAll: () => [],
    appendChild(child) {
      node.children.push(child);
      return child;
    },
    insertAdjacentHTML(_position, extra) {
      markup += String(extra);
    },
    get innerHTML() {
      return markup;
    },
    set innerHTML(value) {
      markup = String(value);
      // Clearing a container also drops what was appended to it.
      if (value === '') node.children.length = 0;
    },
  };
  for (const prop of [
    'type',
    'value',
    'title',
    'className',
    'textContent',
    'href',
    'target',
    'rel',
  ])
    node[prop] = '';
  for (const flag of ['hidden', 'disabled', 'readOnly']) node[flag] = false;
  return node;
}

// Everything a user could read off a node: its markup, text and tooltip, plus all descendants.
function readableText(node) {
  const own =
    String(node.innerHTML || '') + String(node.textContent || '') + ' ' + String(node.title || '');
  return (node.children || []).reduce((text, child) => text + ' ' + readableText(child), own);
}

// Returns the body (between the outer braces) of the function whose declaration starts with
// `signature`, or null when that exact signature is not in the source.
function functionBody(source, signature) {
  const declAt = source.indexOf(signature);
  if (declAt < 0) return null;
  const openBrace = source.indexOf('{', declAt);
  let depth = 0;
  let cursor = openBrace;
  while (cursor < source.length) {
    const ch = source[cursor];
    if (ch === '{') depth++;
    else if (ch === '}' && --depth === 0) break;
    cursor++;
  }
  return source.slice(openBrace + 1, cursor);
}

const viStrings = JSON.parse(readDashboardFile('i18n', 'vi.json'));
const translate = (key) =>
  typeof viStrings[key] === 'string' ? viStrings[key] : '!!THIEU:' + key + '!!';
const HTML_ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' };
const escapeHtml = (text) =>
  String(text == null ? '' : text).replace(/[&<>"]/g, (ch) => HTML_ENTITIES[ch]);
const iconSvg = (name) => '<svg data-ic="' + name + '"></svg>';
const nextTick = () => new Promise((resolve) => setTimeout(resolve, 0));
const noop = () => {};

const consoleSrc = readDashboardFile('console.js');
const fileEditorSrc = readDashboardFile('file-editor.js');

// ============================================================
// Part 1 - console.js: _neCommonBtns must add the Share button
// ============================================================
// The three parameters are (actions bar, path in the brain, file entry), whatever the code names them.
const commonBtnsDecl = /function _neCommonBtns\((\w+), (\w+), (\w+)\) \{/.exec(consoleSrc);
const commonBtnsParams = commonBtnsDecl ? commonBtnsDecl.slice(1, 4) : ['actions', 'rel', 'it'];
const commonBtnsBody = commonBtnsDecl ? functionBody(consoleSrc, commonBtnsDecl[0]) : null;
check(
  '_neCommonBtns extracted from console.js',
  !!commonBtnsBody && commonBtnsBody.length > 300,
  commonBtnsBody ? commonBtnsBody.length + ' ký tự' : 'không thấy',
);

// Runs the extracted body with stubbed globals. The parameter names below are the free names
// the body refers to, so they must match console.js exactly.
function runCommonButtons(withShareHelper) {
  const shareSlot = makeElement('div');
  shareSlot.hidden = true;
  shareSlot.innerHTML = 'rác của file trước';
  const shareCalls = [];
  const fakeShareBtn = (brain, filePath, host, extraClass) => {
    shareCalls.push({ b: brain, p: filePath, host, lop: extraClass });
    const button = makeElement('button');
    button.innerHTML = iconSvg('link');
    button.title = translate('fedit.share_title');
    return button;
  };
  const fakeDocument = {
    createElement: makeElement,
    getElementById: (id) => {
      if (id === 'neShare') return shareSlot;
      return id === 'noteEditor' ? makeElement('div') : null;
    },
  };
  const fakeWindow = { t: translate, NaotaShareBtn: withShareHelper ? fakeShareBtn : undefined };
  const actions = makeElement('span');

  const globals = {
    document: fakeDocument,
    window: fakeWindow,
    ic: iconSvg,
    esc: escapeHtml,
    _neRenameCur: noop,
    _neDeleteCur: noop,
    _vtRaw: (rel) => '/files/raw?path=' + rel,
    _dlFile: noop,
    _neSyncFull: noop,
    closeNote: noop,
    X_ICON: '<svg></svg>',
    fbrain: () => 'brain',
  };
  const names = Object.keys(globals);
  const body = new Function(...commonBtnsParams, ...names, commonBtnsBody);
  body(
    actions,
    'Naota/AGENTS.md',
    { name: 'AGENTS.md', ext: '.md', type: 'file' },
    ...names.map((name) => globals[name]),
  );
  return { actions, shareSlot, shareCalls };
}

const withHelper = runCommonButtons(true);
const buttonTexts = withHelper.actions.children.map(readableText);
check(
  'docked editor toolbar HAS a Share button',
  buttonTexts.some((text) => /data-ic="link"/.test(text)),
  buttonTexts.map((text) => text.slice(0, 40)).join(' | '),
);
check(
  'Share button carries the right tooltip',
  buttonTexts.some((text) => text.indexOf(translate('fedit.share_title')) >= 0),
);
const firstCall = withHelper.shareCalls[0];
check(
  'NaotaShareBtn called exactly once',
  withHelper.shareCalls.length === 1,
  withHelper.shareCalls.length,
);
check(
  'passes the path of the open file',
  firstCall && firstCall.p === 'Naota/AGENTS.md',
  firstCall && firstCall.p,
);
check(
  'passes #neShare as the place to draw the link bar',
  firstCall && firstCall.host === withHelper.shareSlot,
);
// Opening file B right after file A: A's link bar must not linger.
check(
  'clears the link bar of the previously opened file',
  withHelper.shareSlot.innerHTML === '' && withHelper.shareSlot.hidden === true,
  JSON.stringify(withHelper.shareSlot.innerHTML) + ' hidden=' + withHelper.shareSlot.hidden,
);

// Without file-editor.js loaded (or an older one lacking the helper) nothing may blow up and
// the other buttons must still be built.
const withoutHelper = runCommonButtons(false);
check(
  'missing NaotaShareBtn is skipped quietly, toolbar intact',
  withoutHelper.actions.children.length >= 6,
  withoutHelper.actions.children.length + ' nút',
);

// ============================================================
// Part 2 - file-editor.js: shareBtn draws into the container it is handed
// ============================================================
const shareBtnBody = functionBody(fileEditorSrc, 'function shareBtn(b, ceil, hostEl, lop) {');
check(
  'shareBtn takes hostEl (link bar container) and lop',
  !!shareBtnBody,
  shareBtnBody ? 'ok' : 'chữ ký vẫn là shareBtn(b, ceil) - khung thứ hai không dùng lại được',
);
check(
  'file-editor.js exports window.NaotaShareBtn',
  /window\.NaotaShareBtn\s*=\s*shareBtn/.test(fileEditorSrc),
);

// The Share button must NOT share an icon with the markdown toolbar's "insert link" button:
// both sit in the same editor a few dozen pixels apart. Reported as "the icon turned back into
// the share icon, it clashes with the add link icon". Only visible by eye on a real screen,
// so this guards it by reading the icon each side actually asks for and comparing.
const shareIconMatch = /btn\.innerHTML = ic\(["']([^"']+)["']\)/.exec(fileEditorSrc);
const editorCmdsSrc = readDashboardFile('editor-cmds.js');
const linkIconMatch = /\{\s*id:\s*["']link["'][\s\S]{0,200}?btn:\s*\{\s*icon:\s*["']([^"']+)["']/.exec(
  editorCmdsSrc,
);
const shareIcon = shareIconMatch && shareIconMatch[1];
const linkIcon = linkIconMatch && linkIconMatch[1];
check('Share button icon found', !!shareIconMatch, shareIcon);
check('Insert link command icon found', !!linkIconMatch, linkIcon);
check(
  'the two buttons do NOT use the same icon',
  !!shareIconMatch && !!linkIconMatch && shareIcon !== linkIcon,
  shareIcon + ' vs ' + linkIcon,
);
check('Share icon actually means sharing', !!shareIconMatch && /^share/.test(shareIcon), shareIcon);
// Asking for an icon name missing from the vendored set renders an EMPTY button, silently.
const vendoredIcons = readDashboardFile('vendor', 'lucide-icons.js');
check(
  'that icon exists in the vendored set',
  !!shareIconMatch && vendoredIcons.indexOf('"' + shareIcon + '"') >= 0,
  shareIcon,
);
const iconManifest = readDashboardFile('icons.manifest.json');
check(
  'that icon is in icons.manifest.json (so the next regeneration keeps it)',
  !!shareIconMatch && iconManifest.indexOf('"' + shareIcon + '"') >= 0,
);
// Same for the Share page in the rail: the "Connections" group label already uses ic("link").
const sharePageIconMatch = /\n\s*share:\s*['"]([^'"]+)['"],/.exec(consoleSrc);
check(
  'Share page icon differs from the Connections group icon',
  !!sharePageIconMatch && sharePageIconMatch[1] !== 'link',
  sharePageIconMatch && sharePageIconMatch[1],
);

// Fake server for the share endpoints; records every request made.
function makeShareServer(requests) {
  return async (url, options) => {
    requests.push({ url, body: options && options.body });
    let payload = { ok: true };
    if (url.indexOf('/share/of') === 0) payload = { ok: true, share: null };
    else if (url === '/share/create') payload = { ok: true, token: 'abc123', path: '/s/abc123' };
    return { json: async () => payload };
  };
}

async function runShareButton() {
  // With the old signature the body is null; that already failed above, so do not add a stack
  // trace that would bury the result list.
  if (!shareBtnBody) return;
  const host = makeElement('div');
  host.hidden = true;
  const requests = [];
  const fakeWindow = { isSecureContext: false, location: { origin: 'https://naota.test' } };
  const globals = {
    document: { createElement: makeElement },
    window: fakeWindow,
    fetch: makeShareServer(requests),
    location: fakeWindow.location,
    navigator: {},
    setTimeout: noop,
    ic: iconSvg,
    esc: escapeHtml,
    tw: translate,
    injectCss: noop,
    elShareModal: null,
    infoBtn: () => '',
    infoBody: (inner) => '<div class="info-body">' + inner + '</div>',
  };
  const names = Object.keys(globals);
  const build = new Function(
    'b',
    'ceil',
    'hostEl',
    'lop',
    ...names,
    shareBtnBody + '\nreturn btn;',
  );
  const button = build('brain', 'Naota/AGENTS.md', host, '', ...names.map((name) => globals[name]));
  const requestedUrls = () => requests.map((request) => request.url).join(', ');

  await nextTick();
  check(
    'button asks /share/of as soon as the file opens',
    requests.some((request) => request.url.indexOf('/share/of') === 0),
    requestedUrls(),
  );
  button.onclick();
  await nextTick();
  await nextTick();
  check(
    'clicking calls /share/create',
    requests.some((request) => request.url === '/share/create'),
    requestedUrls(),
  );
  check(
    'link bar shows in the container PASSED IN, not the modal bar',
    host.hidden === false,
    'hidden=' + host.hidden,
  );
  // The URL lives in an input's value, so gather the grandchildren's values next to the text.
  const inputValues = host.children.map((row) =>
    (row.children || []).map((child) => String(child.value || '')).join(' '),
  );
  const barText = host.children.map(readableText).join(' ') + ' ' + inputValues.join(' ');
  check(
    'link bar holds the full link',
    barText.indexOf('https://naota.test/s/abc123') >= 0,
    barText.slice(0, 160),
  );
  check(
    'link bar has the Revoke button',
    barText.indexOf(translate('fedit.share_revoke')) >= 0,
    barText.slice(0, 160),
  );
}

// ============================================================
// Part 3 - the page must already contain #neShare, or the click shows nothing
// ============================================================
const indexHtml = readDashboardFile('index.html');
check('index.html has id="neShare" inside #noteEditor', /id="neShare"/.test(indexHtml));
check('#neShare is hidden by default', /id="neShare"[^>]*hidden/.test(indexHtml));
check(
  '#neShare shares the .jvfe-share class (for its CSS)',
  /id="neShare"[^>]*class="[^"]*jvfe-share|class="[^"]*jvfe-share[^"]*"[^>]*id="neShare"/.test(
    indexHtml,
  ),
);
const styleCss = readDashboardFile('style.css');
check(
  '.ne-share does not flex (does not eat the body height)',
  /\.ne-share\s*\{[^}]*flex:\s*none/.test(styleCss),
);

runShareButton().then(() => {
  console.log('');
  if (failedLabels.length) {
    console.log('FAILED: ' + failedLabels.length);
    process.exit(1);
  }
  console.log('Tất cả đều xanh.');
});
