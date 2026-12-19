/* Bot inbox on the Chatbot page ("Hòm thư bot"): what the search box shows after a rebuild.
 *
 * The bug: search, leave the inbox (Bot tab or another page), come back, and the list was still
 * filtered ("1 hội thoại") while the search box looked EMPTY, so clearing it changed nothing. The
 * query is kept in `_q`, which lives longer than the box; renderInbox drew a new empty box and
 * never wrote `_q` back into it. Opening the inbox from a bot card also kept that hidden query.
 *
 * The real conversations.js runs here against a very small fake DOM; the code from before the fix
 * fails this file.
 *
 *       node tests/js/test_inbox_search_restore.js
 */
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const REPO = path.join(__dirname, '..', '..');
const readRepo = (rel) => fs.readFileSync(path.join(REPO, rel), 'utf8');

const filtersJs = readRepo('dashboard/conversations-filters.js');
const conversationsJs = readRepo('dashboard/conversations.js');
// Companion files of the inbox; reading them makes the test fail loudly if one goes missing.
readRepo('dashboard/console.css');
readRepo('dashboard/index.html');
JSON.parse(readRepo('dashboard/i18n/vi.json'));
JSON.parse(readRepo('dashboard/i18n/en.json'));

const failures = [];
function check(label, passed, detail) {
  const note = !passed && detail !== undefined ? '  [' + detail + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failures.push(label);
}

// ---------------------------------------------------------------- fake DOM
// One fake element per selector. Assigning innerHTML throws away every cached element whose
// class shows up in that markup, so the next querySelector returns a brand new empty one. That
// mirrors what the browser does when the inbox is drawn again.
function classTokens(markup) {
  const tokens = new Set();
  for (const hit of String(markup || '').matchAll(/class="([^"]*)"/g)) {
    for (const token of hit[1].split(/\s+/)) if (token) tokens.add(token);
  }
  return tokens;
}

class FakeElement {
  constructor(selector, dom) {
    this.sel = selector;
    this.value = '';
    this.hidden = false;
    this.disabled = false;
    this.dataset = {};
    this.textContent = '';
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.clientHeight = 0;
    this.style = { setProperty() {}, removeProperty() {} };
    const classes = new Set();
    this.classList = {
      add: (name) => classes.add(name),
      remove: (name) => classes.delete(name),
      contains: (name) => classes.has(name),
      toggle: (name, force) => {
        const on = force === undefined ? !classes.has(name) : !!force;
        if (on) classes.add(name);
        else classes.delete(name);
        return on;
      },
    };
    this._dom = dom;
    this._markup = '';
  }
  get innerHTML() {
    return this._markup;
  }
  set innerHTML(markup) {
    this._markup = String(markup);
    this._dom.dropRebuilt(markup);
  }
  querySelector(selector) {
    return this._dom.get(selector);
  }
  querySelectorAll() {
    return [];
  }
  setAttribute() {}
  getAttribute() {
    return null;
  }
  removeAttribute() {}
  hasAttribute() {
    return false;
  }
  addEventListener() {}
  appendChild() {}
  focus() {}
  contains() {
    return true;
  }
  closest() {
    return null;
  }
  insertAdjacentHTML() {}
  getBoundingClientRect() {
    return { width: 0, height: 0 };
  }
}

class FakeDom {
  constructor() {
    this.cache = new Map();
  }
  create(selector) {
    return new FakeElement(selector, this);
  }
  get(selector) {
    if (!this.cache.has(selector)) this.cache.set(selector, this.create(selector));
    return this.cache.get(selector);
  }
  dropRebuilt(markup) {
    const tokens = classTokens(markup);
    for (const selector of [...this.cache.keys()]) {
      const parts = selector.split(/\s+/);
      if (parts.some((part) => tokens.has(part.replace(/^\./, '')))) this.cache.delete(selector);
    }
  }
}

// ---------------------------------------------------------------- fake server
const SAMPLE_CONVERSATIONS = [
  { id: 1, title: 'Nguyễn Văn A', last_message: 'a', chat_type: 'private', tags: [] },
  {
    id: 2,
    title: 'Trần Thị B',
    last_message: 'b',
    chat_type: 'private',
    tags: [],
    contact: '0912345678',
  },
  {
    id: 3,
    title: 'Hai Nguyen',
    last_message: 'c',
    chat_type: 'private',
    tags: [{ id: 5, name: '<b>VIP</b>', color: 'red' }],
  },
];
const queryOf = (url) => decodeURIComponent((url.match(/[?&]q=([^&]*)/) || [])[1] || '');

const requestedUrls = [];
function serverReply(url) {
  if (url.indexOf('/conversations?') === 0) {
    const needle = queryOf(url).toLowerCase();
    return {
      ok: true,
      items: SAMPLE_CONVERSATIONS.filter(
        (c) => !needle || c.title.toLowerCase().indexOf(needle) >= 0,
      ),
      stats: {},
      facets: { tong: 3, has_contact: 1, status: {}, type: {}, bots: {} },
      bots: [],
      tags: [{ id: 5, name: 'VIP', color: 'red', count: 1 }],
    };
  }
  if (url.indexOf('/channels/accounts') === 0) return { ok: true, accounts: [], channels: [] };
  return { ok: true };
}
function fakeFetch(url) {
  requestedUrls.push(url);
  const body = serverReply(url);
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });
}

// ---------------------------------------------------------------- page globals
const dom = new FakeDom();
const savedKeys = {};
// The translator echoes the key plus any values, which keeps the markup easy to inspect.
function translate(key, values) {
  if (!values) return key;
  return key + '#' + Object.values(values).join(',');
}
const fakeWindow = {
  t: translate,
  localStorage: {
    getItem: (key) => (key in savedKeys ? savedKeys[key] : null),
    setItem: (key, value) => {
      savedKeys[key] = String(value);
    },
    removeItem: (key) => {
      delete savedKeys[key];
    },
  },
};
const fakeDocument = {
  hidden: false,
  activeElement: null,
  body: { contains: () => true, classList: { add() {}, remove() {} } },
  querySelector: () => null,
  getElementById: () => null,
  addEventListener() {},
  createElement: () => dom.create('div'),
};
fakeWindow.document = fakeDocument;

const sandbox = vm.createContext({
  window: fakeWindow,
  document: fakeDocument,
  fetch: fakeFetch,
  console,
  setInterval: () => 1,
  clearInterval() {},
  setTimeout,
  clearTimeout,
  encodeURIComponent,
  decodeURIComponent,
  FormData: function () {
    this.append = () => {};
  },
  confirm: () => true,
  alert() {},
  JSON,
  Object,
  Array,
  String,
  Number,
  Math,
  Date,
  Promise,
  parseInt,
});
vm.runInContext(filtersJs, sandbox);
vm.runInContext(readRepo('dashboard/inbox-v5.js'), sandbox);
vm.runInContext(conversationsJs, sandbox);
const inbox = fakeWindow.NaotaConversations;

async function settle() {
  for (let round = 0; round < 12; round++) await new Promise((done) => setTimeout(done, 0));
}
function latestListUrl() {
  const listCalls = requestedUrls.filter((url) => url.indexOf('/conversations?') === 0);
  return listCalls[listCalls.length - 1] || '';
}
const visibleRows = () => (dom.get('.ht-list').innerHTML.match(/class="ht-item /g) || []).length;
async function typeSearch(text) {
  const box = dom.get('.ht-search');
  box.value = text;
  box.oninput();
  await settle();
  return box;
}

(async () => {
  // ---- 1. reproduce the search bug for real ----
  const container = dom.create('host');
  inbox.render(container);
  await settle();
  await typeSearch('Nguyễn');
  check(
    'typing a search asks the server for it',
    queryOf(latestListUrl()) === 'Nguyễn',
    latestListUrl(),
  );
  check('the list shows the one match', visibleRows() === 1, visibleRows());

  // Leaving the inbox and coming back draws the whole inbox again from nothing.
  inbox.render(container);
  await settle();
  let searchBox = dom.get('.ht-search');
  check(
    'REGRESSION: after the inbox is rebuilt, the search box shows the query that still filters the list',
    searchBox.value === queryOf(latestListUrl()),
    'box=' + JSON.stringify(searchBox.value) + ' url q=' + JSON.stringify(queryOf(latestListUrl())),
  );

  await typeSearch('');
  check(
    'clearing the box brings every conversation back',
    queryOf(latestListUrl()) === '' && visibleRows() === 3,
    visibleRows(),
  );

  await typeSearch('Hai');
  // Coming in from a bot card should list that bot's chats, not keep the old search.
  inbox.mo({ bot_id: 'b1' });
  await settle();
  searchBox = dom.get('.ht-search');
  check(
    'REGRESSION: opening the inbox from a bot card drops a leftover search',
    queryOf(latestListUrl()) === '' && searchBox.value === '',
    'box=' + JSON.stringify(searchBox.value) + ' url=' + latestListUrl(),
  );

  if (failures.length) {
    console.log('\nFAILED ' + failures.length + ': ' + failures.join(' | '));
    process.exit(1);
  }
  console.log('\nOK - test_inbox_search_restore: all pass');
})().catch((err) => {
  console.log('FAIL crashed: ' + ((err && err.stack) || err));
  process.exit(1);
});
