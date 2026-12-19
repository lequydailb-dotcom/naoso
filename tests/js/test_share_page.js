/* The Share links page draws its list, and each button reaches the server with the right token.

       node tests/js/test_share_page.js

   What the page offers: a custom address after /s/, a view counter per link, icon buttons in the
   style of the Tasks page, paging, a summary row, filter chips, sorting, per-row view stats, one
   dialog that edits name and address together, and a revoke that asks first.

   Nothing here greps the page's source to decide it works. The body of renderSharePage is lifted
   out of console.js by brace counting and actually run against a small fake DOM and a fake
   fetch; the checks then read the HTML it wrote and the requests it sent. A source-only check
   once stayed green while the pet settings page drew nothing at all (test_pet_trang_cai_dat.js). */
const fs = require('fs');
const path = require('path');

const REPO = path.resolve(__dirname, '..', '..');
const readRepo = (...parts) => fs.readFileSync(path.join(REPO, ...parts), 'utf8');

const failed = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failed.push(label);
}

// Text between the `{` that opens `declaration` and the brace that closes it.
function bodyOf(source, declaration) {
  const at = source.indexOf(declaration);
  if (at < 0) return null;
  const open = source.indexOf('{', at);
  let depth = 0;
  let pos = open;
  while (pos < source.length) {
    const ch = source[pos];
    if (ch === '{') depth += 1;
    else if (ch === '}') {
      depth -= 1;
      if (depth === 0) break;
    }
    pos += 1;
  }
  return source.slice(open + 1, pos);
}

const consoleSrc = readRepo('dashboard', 'console.js');
const pageBody = bodyOf(consoleSrc, 'async function renderSharePage(el) {');
check(
  'renderSharePage is found in console.js',
  !!pageBody && pageBody.length > 1200,
  pageBody ? pageBody.length + ' chars' : 'missing',
);

const vi = JSON.parse(readRepo('dashboard', 'i18n', 'vi.json'));
const en = JSON.parse(readRepo('dashboard', 'i18n', 'en.json'));

// Same contract as window.t, but a missing key shows up loudly in the HTML.
function t(key, params) {
  let text = typeof vi[key] === 'string' ? vi[key] : '!!MISSING:' + key + '!!';
  for (const name in params || {}) text = text.split('{' + name + '}').join(String(params[name]));
  return text;
}
const HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' };
const esc = (value) =>
  String(value == null ? '' : value).replace(/[&<>"]/g, (c) => HTML_ESCAPES[c]);
const ic = (name) => '<svg data-ic="' + name + '"></svg>';

// ---------------------------------------------------------------- fake DOM

// The plain element: enough surface for the page to set fields and call methods on it.
function bareElement() {
  const element = {
    _html: '',
    disabled: false,
    textContent: '',
    value: '',
    title: '',
    dataset: {},
    onclick: null,
    classList: { add() {}, remove() {}, contains: () => false },
    style: {},
    setAttribute() {},
    addEventListener() {},
    appendChild() {},
    remove() {
      element.removed = true;
    },
    select() {},
    focus() {},
    querySelector: () => bareElement(),
    querySelectorAll: () => [],
    get innerHTML() {
      return this._html;
    },
    set innerHTML(html) {
      this._html = String(html);
    },
  };
  return element;
}

// An element that answers `[data-x]` and `[data-x="v"]` by reading its own HTML, like a browser.
// Each matched child is cached under its attribute and value, and the cache is dropped whenever
// the HTML is rewritten, so the child a test clicks is the very one the page wired up.
function htmlElement(id) {
  const element = bareElement();
  element.id = id || '';
  let children = new Map();
  element._write = (html) => {
    element._html = String(html);
    children = new Map();
  };
  Object.defineProperty(element, 'innerHTML', {
    configurable: true,
    get() {
      return element._html;
    },
    set(html) {
      element._write(html);
    },
  });
  element.querySelectorAll = (selector) => {
    const parsed = /^\[data-([a-z-]+)(?:="([^"]*)")?\]$/.exec(selector);
    if (!parsed) return [];
    const [, attr, wanted] = parsed;
    const datasetKey = attr.replace(/-([a-z])/g, (whole, letter) => letter.toUpperCase());
    const found = [];
    for (const hit of element._html.matchAll(new RegExp('data-' + attr + '="([^"]*)"', 'g'))) {
      const value = hit[1];
      if (wanted !== undefined && value !== wanted) continue;
      const cacheKey = attr + '=' + value;
      if (!children.has(cacheKey)) {
        const child = bareElement();
        child.dataset[datasetKey] = value;
        children.set(cacheKey, child);
      }
      found.push(children.get(cacheKey));
    }
    return found;
  };
  element.querySelector = (selector) => element.querySelectorAll(selector)[0] || null;
  // pager() adds its bar with insertAdjacentHTML.
  element.insertAdjacentHTML = (where, html) => element._write(element._html + String(html));
  return element;
}

function numberConstant(name, fallback) {
  const hit = new RegExp('const\\s+' + name + '\\s*=\\s*(\\d+)').exec(consoleSrc);
  return hit ? Number(hit[1]) : fallback;
}
const PER_PAGE = numberConstant('SHARE_PER_PAGE', 20);
const SEARCH_MIN = numberConstant('SHARE_SEARCH_MIN', 1);

// console.js's own pager, the one the Skills page also pages with.
const pagerParams = ['box', 'list', 'perPage', 'renderPage', 'emptyMarkup', 'opts', 'window'];
const pagerSrc = bodyOf(
  consoleSrc,
  'function pager(box, list, perPage, renderPage, emptyMarkup, opts) {',
);
check('console.js still has its shared pager', !!pagerSrc && pagerSrc.includes('renderPage('));
const consolePager = new Function(...pagerParams, pagerSrc);

// ---------------------------------------------------------------- fake server

function slugify(raw) {
  return String(raw || '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-|-$/g, '');
}
const jsonReply = (payload) => ({ json: async () => payload });

function fakeServer(items, options, requests) {
  return async (url, init) => {
    requests.push({ url, body: init && init.body });
    if (url === '/share/list') {
      if (options.netError) throw new Error('offline');
      return jsonReply({ ok: true, items });
    }
    if (url === '/share/rename') {
      const sent = JSON.parse(init.body);
      if (options.renameError)
        return jsonReply({ ok: false, error: options.renameError, field: 'slug' });
      const slug = slugify(sent.slug);
      return jsonReply({
        ok: true,
        ten: sent.nhan || 'Auto title',
        slug,
        url: '/s/' + (slug || sent.token),
      });
    }
    return jsonReply({ ok: true });
  };
}

// ---------------------------------------------------------------- mounting the page

// Names the page body reads as free variables; the order matches the values passed below.
const PAGE_GLOBALS = [
  'el',
  '_renderGen',
  'ic',
  't',
  'esc',
  'fetch',
  'location',
  'navigator',
  'window',
  'document',
  'localStorage',
  'SHARE_PER_PAGE',
  'SHARE_SEARCH_MIN',
];

async function mountPage(items, options) {
  options = options || {};
  const requests = [];
  const dialogs = [];
  const root = htmlElement('');
  const list = htmlElement('shareList');
  const search = htmlElement('shareSearch');
  const sort = htmlElement('shareSort');

  // An id lookup only succeeds once the page has written that id into the root.
  const byId = {
    '#shareList': () => list,
    '#shareSearch': () => search,
    '#shareSort': () => sort,
    '#shareCount': () => (root._count = root._count || bareElement()),
  };
  root.querySelector = (selector) => {
    const make = byId[selector];
    if (!make) return null;
    return root._html.indexOf('id="' + selector.slice(1) + '"') >= 0 ? make() : null;
  };
  // Reading the root's HTML gives what a browser would show: the list box with its rows inside.
  const EMPTY_LIST = '<div class="share-list" id="shareList"></div>';
  Object.defineProperty(root, 'innerHTML', {
    configurable: true,
    get() {
      const filled = '<div class="share-list" id="shareList">' + list._html + '</div>';
      return String(this._html).replace(EMPTY_LIST, filled);
    },
    set(html) {
      root._write(html);
    },
  });

  const store = options.store || {};
  const fakeWindow = {
    confirm: options.confirm || (() => true),
    isSecureContext: false,
    NaotaPager: (box, arr, per, draw, empty, opts) =>
      consolePager(box, arr, per, draw, empty, opts, fakeWindow),
    t,
  };
  const fakeDocument = {
    createElement: () => {
      const dialog = htmlElement('dlg');
      dialogs.push(dialog);
      return dialog;
    },
    body: { appendChild() {} },
    addEventListener() {},
    removeEventListener() {},
  };
  const fakeStorage = {
    getItem: (key) => (key in store ? store[key] : null),
    setItem: (key, value) => {
      store[key] = String(value);
    },
  };
  const runPage = new Function(...PAGE_GLOBALS, 'return (async () => {' + pageBody + '})();');
  await runPage(
    root,
    1,
    ic,
    t,
    esc,
    fakeServer(items, options, requests),
    { origin: 'https://nas.example' },
    { clipboard: null },
    fakeWindow,
    fakeDocument,
    fakeStorage,
    PER_PAGE,
    SEARCH_MIN,
  );
  return { el: root, list, search, sort, calls: requests, dialogs, store };
}

// ---------------------------------------------------------------- reading the result

function viewStats(views, overrides) {
  const days = new Array(14).fill(0);
  days[13] = views;
  const base = {
    views,
    visitors: views,
    last: views ? Date.now() / 1000 - 7200 : 0,
    week: views,
    days,
  };
  return Object.assign(base, overrides || {});
}

// Click a row button the way the browser does: the event bubbles up to the list's handler.
function clickRow(page, selector) {
  const button = page.list.querySelectorAll(selector)[0];
  if (!button) return Promise.resolve('no button ' + selector);
  if (typeof page.list.onclick !== 'function') return Promise.resolve('unwired');
  return Promise.resolve(page.list.onclick({ target: { closest: () => button } }));
}
const countRows = (html) => (html.match(/class="share-row"/g) || []).length;
const TOKEN_ATTR = 'data-token="';
const rowTokens = (html) =>
  (html.match(/data-token="([^"]*)"/g) || []).map((attr) => attr.slice(TOKEN_ATTR.length, -1));
const lastDialog = (page) => page.dialogs[page.dialogs.length - 1];
const countOf = (html, re) => (html.match(re) || []).length;

const SAMPLE = [
  {
    token: 'tok1',
    brain: 'brain',
    path: 'apps/app.html',
    ten: 'App',
    slug: 'my-app',
    tao_luc: 1789000000,
    url: '/s/my-app',
    token_url: '/s/tok1',
    stats: viewStats(128, { visitors: 34, week: 12 }),
  },
  {
    token: 'tok2',
    brain: 'brain',
    path: 'ghi-chu.md',
    ten: 'Ghi chú',
    tao_luc: 1789000100,
    url: '/s/tok2',
    token_url: '/s/tok2',
    stats: viewStats(0),
  },
];
const freshSample = () => SAMPLE.map((item) => ({ ...item }));

// `count` plain note links; `customize(i)` overrides fields of link i.
function noteLinks(count, customize) {
  const links = [];
  for (let i = 0; i < count; i++) {
    const link = {
      token: 't' + i,
      brain: 'brain',
      path: 'thu-muc/note-' + i + '.md',
      tao_luc: 1789000000 + i,
      url: '/s/t' + i,
      stats: viewStats(0),
    };
    links.push(Object.assign(link, customize ? customize(i) : {}));
  }
  return links;
}

// ---------------------------------------------------------------- the cases

async function drawsEveryPart() {
  let thrown = null;
  let page = null;
  try {
    page = await mountPage(freshSample());
  } catch (err) {
    thrown = err;
  }
  check(
    'draws without throwing',
    thrown === null,
    thrown && thrown.constructor.name + ': ' + thrown.message,
  );
  const html = page.el.innerHTML;
  check(
    'calls /share/list',
    page.calls.some((req) => req.url === '/share/list'),
  );
  check('one row per live link', countRows(html) === SAMPLE.length, countRows(html));
  check(
    'full URL from the origin, with the custom address when set',
    html.includes('https://nas.example/s/my-app') && html.includes('https://nas.example/s/tok2'),
  );
  check(
    'shows the full path, to tell two files of the same name apart',
    html.includes('apps/app.html'),
  );
  check(
    'summary: link count, total views, last 7 days',
    html.includes('<b class="share-total">2</b>') &&
      html.includes('<b>128</b> ' + vi['share.views']) &&
      html.includes('<b>12</b> ' + vi['share.in_7_days']),
  );
  check(
    'the public-link warning and the counting rules sit in the (i) block',
    html.includes(vi['share.warn']) && html.includes(vi['share.stats_info']),
  );
  const lastSeen = t('share.last_seen', { t: t('share.ago_hour', { n: 2 }) });
  check(
    'a viewed link shows views, people, 7 days and last view',
    html.includes('<b>128</b>') &&
      html.includes(t('share.visitors', { n: 34 })) &&
      html.includes(t('share.week', { n: 12 })) &&
      html.includes(lastSeen),
  );
  check('a viewed link has its 14-day chart', countOf(html, /class="share-spark"/g) === 1);
  check('a never-viewed link says so', html.includes(vi['share.never']));
  const ROW_BUTTONS = {
    'data-share-copy': 'copy',
    'data-share-qr': 'qr-code',
    'data-share-edit': 'pencil',
    'data-share-revoke': 'trash-2',
  };
  for (const [attr, icon] of Object.entries(ROW_BUTTONS)) {
    const buttonRe = new RegExp(attr + '="[^"]*"[^>]*><svg data-ic="' + icon + '"', 'g');
    check(
      'every row has an icon button ' + attr + ' (' + icon + ')',
      countOf(html, buttonRe) === SAMPLE.length,
    );
  }
  const openLinkRe =
    /class="share-ib" href="[^"]+" target="_blank"[^>]*><svg data-ic="external-link"/g;
  check(
    'every row has an Open icon link in a new tab',
    countOf(html, openLinkRe) === SAMPLE.length,
  );
  check(
    'icon buttons carry a readable label and tooltip',
    html.includes('title="' + vi['share.a_revoke'] + '"') &&
      html.includes('aria-label="' + esc(vi['share.a_edit'] + ': App') + '"'),
  );
  check(
    'no text buttons left in rows (owner: icons like the Tasks page)',
    !/class="gcard-btn/.test(page.list._html),
  );
  check(
    'no missing translation',
    !html.includes('!!MISSING:'),
    (html.match(/!!MISSING:[^!]+!!/g) || []).slice(0, 4).join(', '),
  );
}

async function emptyAndOffline() {
  const empty = await mountPage([]);
  check('no links: explains how to create one', empty.el.innerHTML.includes(vi['share.empty']));
  const offline = await mountPage([], { netError: true });
  check(
    'offline: says so instead of spinning forever',
    offline.el.innerHTML.includes(vi['app.err_net']) && !offline.el.innerHTML.includes('ic-spin'),
  );
}

async function revokeAsksFirst() {
  const questions = [];
  const declined = await mountPage(freshSample(), {
    confirm: (question) => {
      questions.push(question);
      return false;
    },
  });
  await clickRow(declined, '[data-share-revoke="tok1"]');
  check(
    'revoke asks before killing the link, naming it',
    questions.length === 1 && questions[0] === t('share.revoke_ask', { ten: 'App' }),
    questions[0],
  );
  check(
    'answering No changes nothing',
    !declined.calls.some((req) => req.url === '/share/revoke') &&
      countRows(declined.el.innerHTML) === 2,
  );

  const page = await mountPage(freshSample());
  check('the list handles clicks on its buttons', typeof page.list.onclick === 'function');
  await clickRow(page, '[data-share-revoke="tok1"]');
  const revoke = page.calls.find((req) => req.url === '/share/revoke');
  check(
    "Yes calls /share/revoke with that row's token",
    !!revoke && JSON.parse(revoke.body).token === 'tok1',
    revoke && revoke.body,
  );
  check(
    'the revoked link leaves the list at once, totals drop',
    !rowTokens(page.el.innerHTML).includes('tok1') &&
      page.el.innerHTML.includes('<b class="share-total">1</b>'),
  );
}

async function editDialog() {
  const page = await mountPage(freshSample());
  await clickRow(page, '[data-share-edit="tok2"]');
  const dialog = lastDialog(page);
  check('Edit opens a dialog', !!dialog && dialog._html.includes('role="dialog"'));
  check(
    'the dialog shows the current name, the /s/ prefix and the token link',
    dialog._html.includes('value="Ghi chú"') &&
      dialog._html.includes('class="share-slug-pre">/s/<') &&
      dialog._html.includes('https://nas.example/s/tok2') &&
      dialog._html.includes(vi['share.slug_note']),
  );
  dialog.querySelector('[data-dlg-name]').value = 'Kế hoạch';
  dialog.querySelector('[data-dlg-slug]').value = 'Ke Hoach Q4';
  await dialog.querySelector('[data-dlg="save"]').onclick();
  const rename = page.calls.find((req) => req.url === '/share/rename');
  const sent = rename ? JSON.parse(rename.body) : {};
  check(
    'Save sends token, name and address together',
    !!rename && sent.token === 'tok2' && sent.nhan === 'Kế hoạch' && sent.slug === 'Ke Hoach Q4',
    rename && rename.body,
  );
  check('the dialog closes after saving', dialog.removed === true);
  check(
    'the row shows the new name and the new address without reloading',
    page.list._html.includes('>Kế hoạch<') &&
      page.list._html.includes('https://nas.example/s/ke-hoach-q4'),
  );

  const REFUSAL = 'Another link already uses this address';
  const refused = await mountPage(freshSample(), { renameError: REFUSAL });
  await clickRow(refused, '[data-share-edit="tok1"]');
  const refusedDialog = lastDialog(refused);
  await refusedDialog.querySelector('[data-dlg="save"]').onclick();
  check(
    "a refused address shows the server's reason and keeps the dialog open",
    refusedDialog.querySelector('[data-dlg-err]').textContent === REFUSAL && !refusedDialog.removed,
  );
  check(
    'and the row keeps its old address',
    refused.list._html.includes('https://nas.example/s/my-app'),
  );
  refusedDialog.querySelector('[data-dlg="close"]').onclick();
  check('Cancel closes the dialog', refusedDialog.removed === true);
}

async function qrDialog() {
  const page = await mountPage(freshSample());
  await clickRow(page, '[data-share-qr="tok1"]');
  const dialog = lastDialog(page);
  check('the QR button opens a dialog', !!dialog && dialog._html.includes('role="dialog"'));
  const imgMatch = /<img class="share-qr-img" src="([^"]+)"/.exec(dialog ? dialog._html : '');
  const src = (imgMatch || [])[1] || '';
  check(
    "the QR image asks the server for this link's token and the dashboard's origin",
    src.includes('/share/qr?token=tok1') &&
      src.includes('origin=' + encodeURIComponent('https://nas.example')) &&
      src.includes('fmt=svg'),
    src,
  );
  check(
    'the dialog shows the address the code points to',
    dialog._html.includes('https://nas.example/s/my-app'),
  );
  check(
    'there is a PNG download',
    /data-dlg="png" href="[^"]*fmt=png&amp;dl=1"[^>]*download/.test(dialog._html),
  );
  dialog.querySelector('[data-dlg="close"]').onclick();
  check('Close removes the QR dialog', dialog.removed === true);
  check(
    'opening a QR calls nothing but the image',
    !page.calls.some((req) => req.url !== '/share/list'),
  );
}

async function searchFilterSort() {
  const short = await mountPage(noteLinks(SEARCH_MIN));
  check(
    'a short list has no search box',
    short.el.innerHTML.indexOf('id="shareSearch"') < 0,
    'threshold ' + SEARCH_MIN,
  );
  check('the search box shows from the second link', SEARCH_MIN === 1);

  const page = await mountPage(
    noteLinks(5, (i) => (i === 0 ? { path: 'ke-hoach/Báo cáo quý.md', slug: 'bao-cao-sep' } : {})),
  );
  check('a longer list has the search box', typeof page.search.oninput === 'function');
  const typeSearch = (text) => {
    page.search.value = text;
    page.search.oninput();
  };
  typeSearch('bao cao');
  check(
    'typing without marks finds a name with marks',
    countRows(page.list._html) === 1 && page.list._html.includes('Báo cáo quý.md'),
  );
  typeSearch('bao-cao-sep');
  check('search also matches the custom address', countRows(page.list._html) === 1);
  typeSearch('ke-hoach note');
  check(
    'several words must ALL match, and an empty result says so',
    countRows(page.list._html) === 0 && page.list._html.includes(vi['share.no_match']),
  );
  const cardBefore = page.el._html;
  typeSearch('note-1');
  check('typing does not redraw the card (the box keeps focus)', page.el._html === cardBefore);
  typeSearch('');
  check('clearing the search brings the list back', countRows(page.list._html) === 5);

  // t0..t2 are files, t3 a conversation; views 5/0/40/0, last view 100/0/50/0.
  const mixed = noteLinks(4, (i) => ({
    loai: i === 3 ? 'hoi_thoai' : 'file',
    path: i === 3 ? '' : 'f' + i + '.md',
    stats: viewStats([5, 0, 40, 0][i], { last: [100, 0, 50, 0][i] }),
  }));
  const copyMixed = () => mixed.map((item) => ({ ...item }));
  const sorted = await mountPage(copyMixed());
  const chip = (value) => sorted.el.querySelectorAll('[data-share-filter="' + value + '"]')[0];
  const shownTokens = () => rowTokens(sorted.list._html);
  const pickSort = (value) => {
    sorted.sort.value = value;
    sorted.sort.onchange();
  };
  check(
    'four filter chips are drawn',
    ['all', 'file', 'chat', 'unseen'].every((value) => !!chip(value)),
  );
  chip('chat').onclick();
  check(
    'Conversations shows only conversation links',
    shownTokens().join() === 't3',
    shownTokens().join(),
  );
  chip('unseen').onclick();
  check('Never viewed shows only links with zero views', shownTokens().sort().join() === 't1,t3');
  check(
    'a filter shows the match count',
    sorted.el._count && sorted.el._count.textContent === t('share.count', { so: 2, tong: 4 }),
  );
  check(
    'the chosen filter is remembered for next time',
    JSON.parse(sorted.store['naota.share.view']).filter === 'unseen',
  );
  chip('all').onclick();
  pickSort('views');
  check(
    'Most viewed puts the busiest link first',
    shownTokens()[0] === 't2' && shownTokens()[1] === 't0',
  );
  pickSort('recent');
  check('Recently viewed orders by last view', shownTokens().slice(0, 2).join() === 't0,t2');
  pickSort('new');
  check('Newest orders by creation', shownTokens()[0] === 't3');

  const remembered = JSON.stringify({ filter: 'chat', sort: 'views' });
  const reopened = await mountPage(copyMixed(), { store: { 'naota.share.view': remembered } });
  check(
    'a remembered filter and sort are applied on open',
    rowTokens(reopened.list._html).join() === 't3' &&
      reopened.el._html.includes('<option value="views" selected>'),
  );
}

async function paging() {
  const total = PER_PAGE * 2 + 3;
  const lastPageRows = total - PER_PAGE * 2;
  const page = await mountPage(noteLinks(total));
  check(
    'one page draws at most ' + PER_PAGE + ' links',
    countRows(page.list._html) === PER_PAGE,
    countRows(page.list._html),
  );
  check('there is a pager', page.list._html.includes('nt-pager'));
  check(
    'the summary counts every link, not one page',
    page.el.innerHTML.includes('<b class="share-total">' + total + '</b>'),
  );
  for (let step = 0; step < 2; step++) page.list.querySelector('[data-pg="next"]').onclick();
  check(
    'the last page holds the rest',
    countRows(page.list._html) === lastPageRows,
    countRows(page.list._html),
  );
  await clickRow(page, '[data-share-edit]');
  const dialog = lastDialog(page);
  check(
    'buttons on page 3 work (they were dead past page 1 before)',
    !!dialog && dialog._html.includes('role="dialog"'),
  );
  await dialog.querySelector('[data-dlg="save"]').onclick();
  check(
    'editing a link on page 3 stays on page 3',
    countRows(page.list._html) === lastPageRows &&
      /data-pg="next"[^>]*disabled/.test(page.list._html),
  );
  page.search.value = 'note-1';
  page.search.oninput();
  const html = page.list._html;
  check(
    'searching goes back to page 1 of the results',
    !/data-pg="prev"[^>]*>/.test(html) || /data-pg="prev"[^>]*disabled/.test(html),
  );
}

function registeredEverywhere() {
  const uiActions = readRepo('dashboard', 'ui-actions.js');
  const uiTargets = readRepo('server', 'ui_targets.py');
  check('console.js has an icon for the page', /\n\s*share: ['"][^'"]+['"],/.test(consoleSrc));
  check(
    'the router knows the share page',
    /if \((\w+) === ['"]share['"]\) return renderSharePage\((\w+)\);/.test(consoleSrc),
  );
  check('ui-actions.js lists the share page', /['"]pet['"],\s*['"]share['"],?\s*\]/.test(uiActions));
  check(
    'ui_targets.py lists the share page and its spoken name',
    /"pet", "share",/.test(uiTargets) && /"chia se": "share"/.test(uiTargets),
  );
  const keys = new Set(
    (pageBody.match(/\bt\(['"](share\.[a-z0-9_.]+)['"]/g) || []).map((call) => call.slice(3, -1)),
  );
  ['page.share.label', 'page.share.title', 'page.share.sub', 'share.heading'].forEach((key) =>
    keys.add(key),
  );
  const untranslated = [...keys].filter(
    (key) => typeof vi[key] !== 'string' || typeof en[key] !== 'string',
  );
  check(
    'every label the page uses exists in BOTH languages (' + keys.size + ' keys)',
    untranslated.length === 0,
    untranslated.join(', '),
  );
}

async function main() {
  await drawsEveryPart();
  await emptyAndOffline();
  await revokeAsksFirst();
  await editDialog();
  await qrDialog();
  await searchFilterSort();
  await paging();
  registeredEverywhere();
  console.log(failed.length ? '\nFAIL: ' + failed.join(', ') : '\nAll OK');
  process.exit(failed.length ? 1 : 0);
}
main();
