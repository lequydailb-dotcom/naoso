/* The Partners page chat box never stays locked in silence, and a new version starts with fresh batch lists.

       node tests/js/test_partner_chat_open_guard.js

   Seen after an update: on the Partners page "only clicking into the chat does not
   work", while the voice button and the effort picker did, and Ctrl+Shift+R changed nothing. The chat box is locked
   (disabled) until the partner's chat is open, and opening it waited on batched reads (fetch-gop.js) with no limit, so a
   read that never answered left the box locked for good with nothing on screen. The batch itself is pinned in
   tests/js/test_read_batch.js and tests/python/test_read_batch.py. Pinned here:
   - workspace.js: an open that hangs shows the error and its Retry after OPEN_WAIT_MS, and the box still unlocks (and
     the error goes) if the open finishes after all;
   - an open that is only slow does not show the error: it waits while fetch-gop.js is retrying reads (its reconnect
     band is on screen), the Naota Core POST is cut after CORE_SESSION_WAIT_MS instead of hanging for good, and app.js
     does not hand a load stuck in flight to the Retry that follows;
   - freshness.js: the first page opened on a new version drops the batch lists ("naota.batch.*") the previous
     version recorded, which Ctrl+Shift+R does not clear, and nothing else. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const ROOT = path.join(__dirname, '../..');
const fails = [];
function check(name, cond, extra) {
  console.log(
    (cond ? 'ok   ' : 'FAIL ') +
      name +
      (!cond && extra !== undefined ? '  ' + JSON.stringify(extra) : ''),
  );
  if (!cond) fails.push(name);
}
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), 'utf8');

// ---- workspace.js: moPhien with a chat that never opens -------------------------------------------------------------
async function openGuard() {
  const src = read('dashboard/workspace.js');
  const m = /var OPEN_WAIT_MS = (\d+);/.exec(src);
  check(
    'OPEN_WAIT_MS is a real wait, under 20 seconds',
    m && +m[1] >= 5000 && +m[1] <= 20000,
    m && m[1],
  );
  let piece = src.slice(
    src.indexOf('\tasync function openChat('),
    src.indexOf('\tasync function runWorkflow()'),
  );
  piece = piece
    .replace(/var OPEN_WAIT_MS = \d+;/, 'var OPEN_WAIT_MS = 60;')
    .replace(/var OPEN_RECHECK_MS = \d+;/, 'var OPEN_RECHECK_MS = 20;')
    .replace(/var CORE_SESSION_WAIT_MS = \d+;/, 'var CORE_SESSION_WAIT_MS = 40;');
  const wm = /var OPEN_WAIT_MS = (\d+);/.exec(src);
  check(
    'OPEN_WAIT_MS covers the 4 s a batched read may wait plus a slow open',
    wm && +wm[1] >= 16000,
    wm && wm[1],
  );

  function run(openSession, extra) {
    const errEls = [];
    const ident = {
      innerHTML: '',
      querySelectorAll: () =>
        errEls.splice(0).map((n) => ({
          remove() {
            ident.innerHTML = ident.innerHTML.replace(n, '');
          },
        })),
    };
    const ctx = {
      openTicket: 0,
      chatUsable: false,
      pageShown: true,
      setTimeout,
      clearTimeout,
      Promise,
      view: {
        loai: 'agent',
        sessionCuaPhien: {},
        el: { querySelector: (s) => (s === '#wsIdentity' ? ident : null) },
      },
      lastChatBy: {},
      lastChatKey: () => 'k',
      channelOf: (x) => 'agent:' + x.slug,
      brainKey: () => 'b',
      stillViewing: () => true,
      rightDrawnFor: () => true,
      drawRight() {},
      drawHeader() {},
      saveSpot() {},
      coTinChuaDoc: () => false,
      daDoc() {},
      mountAuto() {},
      t: (k) => k,
      formOf: (o) => o,
      getJson: async (u) => (u.indexOf('/sessions?') === 0 ? { sessions: [{ id: 's1' }] } : {}),
      showError(msg) {
        const tag = '<err:' + msg + '>';
        ident.innerHTML += tag;
        errEls.push(tag);
      },
      window: {
        NaotaSessions: {
          _cur: null,
          open: openSession,
          current() {
            return this._cur;
          },
          new() {},
        },
      },
    };
    Object.assign(ctx, (extra && extra.ctx) || {});
    Object.assign(ctx.window, (extra && extra.window) || {});
    ctx.setChatUsable = (v) => {
      ctx.chatUsable = v;
    };
    vm.createContext(ctx);
    vm.runInContext(piece, ctx);
    return { ctx, ident };
  }

  // A chat that never opens: the box stays locked, but the error and Retry show.
  let t = run(() => new Promise(() => {}));
  t.ctx.openChat({ slug: 'viet-email' }, false);
  await wait(150);
  check(
    'an open that hangs shows the slow-open error instead of a silent locked box',
    t.ctx.chatUsable === false && t.ident.innerHTML.includes('ws.err_session_slow'),
    t.ident.innerHTML,
  );

  // A chat that opens late: the box unlocks and the error leaves.
  let finish;
  t = run(function (id) {
    const self = this;
    return new Promise((ok) => {
      finish = () => {
        self._cur = id;
        ok();
      };
    });
  });
  const done = t.ctx.openChat({ slug: 'viet-email' }, false);
  await wait(150);
  const shown = t.ident.innerHTML.includes('ws.err_session_slow');
  finish();
  await done;
  check(
    'an open that finishes late unlocks the box and clears the error',
    shown && t.ctx.chatUsable === true && !t.ident.innerHTML.includes('ws.err_session_slow'),
    t.ident.innerHTML,
  );

  // A quick open: no error ever shows (the timer is cleared).
  t = run(function (id) {
    this._cur = id;
    return Promise.resolve();
  });
  await t.ctx.openChat({ slug: 'viet-email' }, false);
  await wait(150);
  check(
    'a quick open shows no error',
    t.ctx.chatUsable === true && t.ident.innerHTML === '',
    t.ident.innerHTML,
  );

  // no error while reads are being retried; it shows once the retries are over.
  let retrying = true;
  t = run(() => new Promise(() => {}), { window: { NaotaFetchGop: { retrying: () => retrying } } });
  t.ctx.openChat({ slug: 'viet-email' }, false);
  await wait(150);
  check(
    'while fetch-gop.js retries, the slow-open error waits',
    !t.ident.innerHTML.includes('ws.err_session_slow'),
    t.ident.innerHTML,
  );
  retrying = false;
  await wait(100);
  check(
    'once the retries end, the error and its Retry show',
    t.ident.innerHTML.includes('ws.err_session_slow'),
    t.ident.innerHTML,
  );

  // the Naota Core POST that never answers is cut, and the open ends with the error instead of hanging.
  let sawSignal = false;
  t = run(() => new Promise(() => {}), {
    ctx: {
      AbortController,
      getJson: (u, opt) => {
        if (u !== '/naota-core/session') return Promise.resolve({});
        sawSignal = !!(opt && opt.signal);
        return new Promise((ok, no) => {
          if (opt && opt.signal)
            opt.signal.addEventListener('abort', () => no(new Error('aborted')));
        });
      },
    },
  });
  const ended = t.ctx.openChat({ slug: 'naota-core', system: true }, false);
  const res = await Promise.race([ended, wait(400).then(() => 'hung')]);
  check('the Naota Core POST carries a time limit', sawSignal);
  check(
    'a Naota Core POST that hangs ends the open with the error',
    res === false && t.ident.innerHTML.includes('ws.err_session') && t.ctx.chatUsable === false,
    { res, html: t.ident.innerHTML },
  );

  for (const f of ['dashboard/i18n/vi.json', 'dashboard/i18n/en.json']) {
    check(f + ' has ws.err_session_slow', !!JSON.parse(read(f))['ws.err_session_slow']);
  }
}

// ---- app.js: Retry does not join a load stuck in flight --------------------------------------------------------
function staleLoad() {
  const app = read('dashboard/app.js');
  const start = app.indexOf('function fetchSession(');
  const fn = app.slice(app.lastIndexOf('\n', start) + 1, app.indexOf('\n}', start) + 2);
  let now = 1000000,
    fetches = 0;
  const ctx = {
    sessionLoads: new Map(),
    sessionUrl: (id) => '/sessions/' + id,
    writeSessionCache() {},
    Date: { now: () => now },
    fetch: () => {
      fetches++;
      return new Promise(() => {});
    },
  };
  vm.createContext(ctx);
  vm.runInContext(fn, ctx);
  const a = ctx.fetchSession('s1');
  const b = ctx.fetchSession('s1');
  check(
    'two loads of one chat at the same moment share one request',
    a === b && fetches === 1,
    fetches,
  );
  now += 11 * 1000;
  const c = ctx.fetchSession('s1');
  check(
    'a load stuck in flight for 10 s is not handed out again',
    c !== a && fetches === 2,
    fetches,
  );
  check('the new load is the one kept in flight', ctx.sessionLoads.get('s1') === c);
}

// ---- freshness.js: a new version drops the old batch lists ------------------------------------------------------------
function freshPage(version, store) {
  const keys = () => Object.keys(store);
  const ls = {
    get length() {
      return keys().length;
    },
    key: (i) => keys()[i] || null,
    getItem: (k) => (k in store ? store[k] : null),
    setItem: (k, v) => {
      store[k] = String(v);
    },
    removeItem: (k) => {
      delete store[k];
    },
  };
  const doc = {
    readyState: 'loading',
    hidden: false,
    getElementById: (id) =>
      id === 'naota-fresh' ? { textContent: JSON.stringify({ version, assets: {} }) } : null,
    addEventListener() {},
  };
  const win = {
    document: doc,
    localStorage: ls,
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    addEventListener() {},
    setTimeout() {},
    setInterval() {},
    fetch: () => new Promise(() => {}),
    navigator: {},
    isSecureContext: false,
    TextEncoder,
    t: (k) => k,
    Uint32Array,
    Uint8Array,
    Promise,
    JSON,
    Date,
    encodeURIComponent,
    Object,
    String,
    Number,
  };
  win.window = win;
  vm.createContext(win);
  vm.runInContext(read('dashboard/freshness.js'), win);
}

function versionCaches() {
  const store = {
    'naota.batch.chat': '["/x"]',
    'naota.batch.boot': '[]',
    'naota_last_page': 'workspace',
    'naota.theme': 'dark',
  };
  freshPage('0.507.2', store);
  check(
    'first ever page: nothing is dropped, the version is noted',
    store['naota.batch.chat'] && store['naota-fresh-version'] === '0.507.2',
    store,
  );
  freshPage('0.507.2', store);
  check(
    'same version again: the batch lists stay',
    !!store['naota.batch.chat'] && !!store['naota.batch.boot'],
  );
  freshPage('0.508.1', store);
  check(
    'a new version drops every batch list of the old one',
    !('naota.batch.chat' in store) &&
      !('naota.batch.boot' in store) &&
      store['naota-fresh-version'] === '0.508.1',
    store,
  );
  check(
    "and nothing else: the owner's own choices stay",
    store['naota_last_page'] === 'workspace' && store['naota.theme'] === 'dark',
  );

  const idx = read('dashboard/index.html');
  check(
    'freshness.js runs before fetch-gop.js reads the lists',
    idx.indexOf('src="/static/freshness.js"') > 0 &&
      idx.indexOf('src="/static/freshness.js"') < idx.indexOf('src="/static/fetch-gop.js'),
  );
  for (const f of [
    'dashboard/freshness.js',
    'dashboard/workspace.js',
    'dashboard/fetch-gop.js',
    'dashboard/app.js',
    'tests/js/test_partner_chat_open_guard.js',
  ]) {
    const s = read(f);
    check(
      f + ' has no long dash',
      s.indexOf(String.fromCharCode(0x2014)) < 0 && s.indexOf(String.fromCharCode(0x2013)) < 0,
    );
  }
}

openGuard()
  .then(staleLoad)
  .then(versionCaches)
  .then(
    () => {
      if (fails.length) {
        console.log('\nFAIL - test_partner_chat_open_guard: ' + fails.length);
        process.exit(1);
      }
      console.log('\nOK - test_partner_chat_open_guard: all pass');
    },
    (e) => {
      console.log('FAIL crashed: ' + ((e && e.stack) || e));
      process.exit(1);
    },
  );
