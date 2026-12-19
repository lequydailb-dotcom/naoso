/* Partners page: the chat box must not stay locked without a word, and a new release must not
   reuse the batch lists the old release learned.

   Run:  node tests/js/test_partner_chat_open_guard.js

   The bug report, after an update: on the Partners page clicking into the chat did nothing,
   though the voice button and the effort picker worked, and a hard reload (Ctrl+Shift+R) did
   not help. The input is disabled until the partner's chat session is open. Opening it waited
   on batched reads from fetch-gop.js with no time limit, so one read that never came back kept
   the input disabled forever and showed nothing. (The batching itself is covered by
   tests/js/test_read_batch.js and tests/python/test_read_batch.py.)

   This file covers:
   - workspace.js openChat: when the open hangs, the slow-open error with its Retry appears after
     OPEN_WAIT_MS; if the open completes later anyway, the input unlocks and the error goes away.
   - A merely slow open stays quiet: no error while fetch-gop.js is still retrying (its
     reconnect band is showing), the Naota Core POST is aborted after CORE_SESSION_WAIT_MS, and
     app.js does not hand a request stuck in flight to the Retry that follows.
   - freshness.js: the first page of a new version deletes the "naota.batch.*" lists saved by
     the previous version (a hard reload does not clear localStorage) and leaves every other key. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const REPO = path.join(__dirname, '../..');
const readRepoFile = (relPath) => fs.readFileSync(path.join(REPO, relPath), 'utf8');
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const failedLabels = [];
function expect(label, passed, detail) {
  let line = (passed ? 'ok   ' : 'FAIL ') + label;
  if (!passed && detail !== undefined) line += '  ' + JSON.stringify(detail);
  console.log(line);
  if (!passed) failedLabels.push(label);
}

const SLOW_ERROR_KEY = 'ws.err_session_slow';
const AGENT = { slug: 'viet-email' };
const neverSettles = () => new Promise(() => {});

// ---------- workspace.js: opening a partner chat ----------

// Cuts openChat (up to the next function) out of workspace.js and shrinks its waits so the test
// runs in milliseconds.
function extractOpenSession(workspaceJs) {
  const from = workspaceJs.indexOf('\tasync function openChat(');
  const to = workspaceJs.indexOf('\tasync function runWorkflow()');
  return workspaceJs
    .slice(from, to)
    .replace(/var OPEN_WAIT_MS = \d+;/, 'var OPEN_WAIT_MS = 60;')
    .replace(/var OPEN_RECHECK_MS = \d+;/, 'var OPEN_RECHECK_MS = 20;')
    .replace(/var CORE_SESSION_WAIT_MS = \d+;/, 'var CORE_SESSION_WAIT_MS = 40;');
}

// Builds a sandbox holding every global openChat touches, then evaluates openChat inside it.
// `sessionsOpen` stands in for window.NaotaSessions.open; `overrides.ctx` / `overrides.window`
// replace or add globals.
function sandboxWithOpenSession(source, sessionsOpen, overrides) {
  const pendingErrors = [];
  const identityPanel = {
    innerHTML: '',
    // Every error drawn so far is handed back as a removable node.
    querySelectorAll: () =>
      pendingErrors.splice(0).map((tag) => ({
        remove() {
          identityPanel.innerHTML = identityPanel.innerHTML.replace(tag, '');
        },
      })),
  };
  const fakeSessions = {
    _cur: null,
    open: sessionsOpen,
    current() {
      return this._cur;
    },
    new() {},
  };
  const sandbox = {
    openTicket: 0,
    chatUsable: false,
    pageShown: true,
    setTimeout,
    clearTimeout,
    Promise,
    view: {
      loai: 'agent',
      sessionCuaPhien: {},
      el: { querySelector: (sel) => (sel === '#wsIdentity' ? identityPanel : null) },
    },
    lastChatBy: {},
    lastChatKey: () => 'k',
    channelOf: (agent) => 'agent:' + agent.slug,
    brainKey: () => 'b',
    stillViewing: () => true,
    rightDrawnFor: () => true,
    drawRight() {},
    drawHeader() {},
    saveSpot() {},
    coTinChuaDoc: () => false,
    daDoc() {},
    mountAuto() {},
    t: (key) => key,
    formOf: (payload) => payload,
    getJson: async (url) => (url.indexOf('/sessions?') === 0 ? { sessions: [{ id: 's1' }] } : {}),
    showError(message) {
      const tag = '<err:' + message + '>';
      identityPanel.innerHTML += tag;
      pendingErrors.push(tag);
    },
    window: { NaotaSessions: fakeSessions },
  };
  const extra = overrides || {};
  Object.assign(sandbox, extra.ctx || {});
  Object.assign(sandbox.window, extra.window || {});
  sandbox.setChatUsable = (isReady) => {
    sandbox.chatUsable = isReady;
  };
  vm.createContext(sandbox);
  vm.runInContext(source, sandbox);
  return { page: sandbox, panel: identityPanel };
}

async function checkOpenTimeouts() {
  const workspaceJs = readRepoFile('dashboard/workspace.js');
  const waitSetting = /var OPEN_WAIT_MS = (\d+);/.exec(workspaceJs);
  const waitMs = waitSetting && +waitSetting[1];
  expect(
    'OPEN_WAIT_MS is set and stays below 20 s',
    waitSetting && waitMs >= 5000 && waitMs <= 20000,
    waitSetting && waitSetting[1],
  );
  expect(
    'OPEN_WAIT_MS leaves room for a 4 s batched read plus a slow open',
    waitSetting && waitMs >= 16000,
    waitSetting && waitSetting[1],
  );
  const openSessionSource = extractOpenSession(workspaceJs);
  const sandbox = (sessionsOpen, overrides) =>
    sandboxWithOpenSession(openSessionSource, sessionsOpen, overrides);

  // 1. The open never resolves: input stays disabled, but the user sees the error and Retry.
  {
    const { page, panel } = sandbox(neverSettles);
    page.openChat(AGENT, false);
    await sleep(150);
    expect(
      'a hung open shows the slow-open error, not a silent disabled box',
      page.chatUsable === false && panel.innerHTML.includes(SLOW_ERROR_KEY),
      panel.innerHTML,
    );
  }

  // 2. The open resolves only after the error appeared: input unlocks, error is removed.
  {
    let completeOpen;
    const { page, panel } = sandbox(function (sessionId) {
      const sessions = this;
      return new Promise((resolve) => {
        completeOpen = () => {
          sessions._cur = sessionId;
          resolve();
        };
      });
    });
    const opening = page.openChat(AGENT, false);
    await sleep(150);
    const errorWasShown = panel.innerHTML.includes(SLOW_ERROR_KEY);
    completeOpen();
    await opening;
    expect(
      'a late open unlocks the box and removes the error',
      errorWasShown && page.chatUsable === true && !panel.innerHTML.includes(SLOW_ERROR_KEY),
      panel.innerHTML,
    );
  }

  // 3. The open resolves at once: the slow-open timer is cancelled, nothing is drawn.
  {
    const { page, panel } = sandbox(function (sessionId) {
      this._cur = sessionId;
      return Promise.resolve();
    });
    await page.openChat(AGENT, false);
    await sleep(150);
    expect(
      'a fast open draws no error at all',
      page.chatUsable === true && panel.innerHTML === '',
      panel.innerHTML,
    );
  }

  // 4. fetch-gop.js reports it is retrying: hold the error back until it stops.
  {
    let stillRetrying = true;
    const { page, panel } = sandbox(neverSettles, {
      window: { NaotaFetchGop: { retrying: () => stillRetrying } },
    });
    page.openChat(AGENT, false);
    await sleep(150);
    expect(
      'no slow-open error while fetch-gop.js is retrying',
      !panel.innerHTML.includes(SLOW_ERROR_KEY),
      panel.innerHTML,
    );
    stillRetrying = false;
    await sleep(100);
    expect(
      'when retrying stops, the error and Retry appear',
      panel.innerHTML.includes(SLOW_ERROR_KEY),
      panel.innerHTML,
    );
  }

  // 5. The Naota Core session POST never answers: it must be aborted, ending the open with an error.
  {
    let postHadSignal = false;
    const hangingCoreApi = (url, options) => {
      if (url !== '/naota-core/session') return Promise.resolve({});
      const signal = options && options.signal;
      postHadSignal = !!signal;
      return new Promise((resolve, reject) => {
        if (signal) signal.addEventListener('abort', () => reject(new Error('aborted')));
      });
    };
    const { page, panel } = sandbox(neverSettles, {
      ctx: { AbortController, getJson: hangingCoreApi },
    });
    const opening = page.openChat({ slug: 'naota-core', system: true }, false);
    const outcome = await Promise.race([opening, sleep(400).then(() => 'hung')]);
    expect('the Naota Core POST is sent with an abort signal', postHadSignal);
    expect(
      'a hung Naota Core POST ends the open with an error',
      outcome === false && panel.innerHTML.includes('ws.err_session') && page.chatUsable === false,
      { res: outcome, html: panel.innerHTML },
    );
  }

  for (const dictPath of ['dashboard/i18n/vi.json', 'dashboard/i18n/en.json']) {
    const dictionary = JSON.parse(readRepoFile(dictPath));
    expect(dictPath + ' defines ' + SLOW_ERROR_KEY, !!dictionary[SLOW_ERROR_KEY]);
  }
}

// ---------- app.js: a stuck load is not reused by Retry ----------
function checkStuckLoadIsReplaced() {
  const appJs = readRepoFile('dashboard/app.js');
  const declAt = appJs.indexOf('function fetchSession(');
  const lineStart = appJs.lastIndexOf('\n', declAt) + 1;
  const bodyEnd = appJs.indexOf('\n}', declAt) + 2;
  const loaderSource = appJs.slice(lineStart, bodyEnd);

  let fakeNow = 1000000;
  let requestCount = 0;
  const sandbox = {
    sessionLoads: new Map(),
    sessionUrl: (id) => '/sessions/' + id,
    writeSessionCache() {},
    Date: { now: () => fakeNow },
    fetch: () => {
      requestCount += 1;
      return neverSettles();
    },
  };
  vm.createContext(sandbox);
  vm.runInContext(loaderSource, sandbox);

  const first = sandbox.fetchSession('s1');
  const sameMoment = sandbox.fetchSession('s1');
  expect(
    'two simultaneous loads of a chat reuse one request',
    first === sameMoment && requestCount === 1,
    requestCount,
  );

  fakeNow += 11 * 1000;
  const afterStall = sandbox.fetchSession('s1');
  expect(
    'a load hanging for over 10 s is replaced, not handed out again',
    afterStall !== first && requestCount === 2,
    requestCount,
  );
  expect('the replacement is what stays in flight', sandbox.sessionLoads.get('s1') === afterStall);
}

// ---------- freshness.js: a new version forgets old batch lists ----------

// Runs freshness.js once as if a page of `version` were loading, with `saved` as localStorage.
function loadPageAtVersion(version, saved) {
  const savedKeys = () => Object.keys(saved);
  const storage = {
    get length() {
      return savedKeys().length;
    },
    key: (index) => savedKeys()[index] || null,
    getItem: (key) => (key in saved ? saved[key] : null),
    setItem: (key, value) => {
      saved[key] = String(value);
    },
    removeItem: (key) => {
      delete saved[key];
    },
  };
  const freshnessTag = { textContent: JSON.stringify({ version, assets: {} }) };
  const fakeDocument = {
    readyState: 'loading',
    hidden: false,
    getElementById: (id) => (id === 'naota-fresh' ? freshnessTag : null),
    addEventListener() {},
  };
  const fakeWindow = {
    document: fakeDocument,
    localStorage: storage,
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    addEventListener() {},
    setTimeout() {},
    setInterval() {},
    fetch: neverSettles,
    navigator: {},
    isSecureContext: false,
    t: (key) => key,
  };
  // Built-ins the script expects to find as globals of its window.
  const builtIns = {
    TextEncoder,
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
  Object.assign(fakeWindow, builtIns);
  fakeWindow.window = fakeWindow;
  vm.createContext(fakeWindow);
  vm.runInContext(readRepoFile('dashboard/freshness.js'), fakeWindow);
}

function checkVersionDropsBatchLists() {
  const saved = {
    'naota.batch.chat': '["/x"]',
    'naota.batch.boot': '[]',
    'naota_last_page': 'workspace',
    'naota.theme': 'dark',
  };

  loadPageAtVersion('0.507.2', saved);
  expect(
    'very first load keeps everything and records the version',
    saved['naota.batch.chat'] && saved['naota-fresh-version'] === '0.507.2',
    saved,
  );

  loadPageAtVersion('0.507.2', saved);
  expect(
    'reloading the same version keeps the batch lists',
    !!saved['naota.batch.chat'] && !!saved['naota.batch.boot'],
  );

  loadPageAtVersion('0.508.1', saved);
  const batchGone = !('naota.batch.chat' in saved) && !('naota.batch.boot' in saved);
  expect(
    'a newer version removes all batch lists from the older one',
    batchGone && saved['naota-fresh-version'] === '0.508.1',
    saved,
  );
  expect(
    'other saved settings of the owner survive',
    saved['naota_last_page'] === 'workspace' && saved['naota.theme'] === 'dark',
  );

  const indexHtml = readRepoFile('dashboard/index.html');
  const freshnessAt = indexHtml.indexOf('src="/static/freshness.js"');
  expect(
    'freshness.js is loaded ahead of fetch-gop.js',
    freshnessAt > 0 && freshnessAt < indexHtml.indexOf('src="/static/fetch-gop.js'),
  );

  const EM_DASH = String.fromCharCode(0x2014);
  const EN_DASH = String.fromCharCode(0x2013);
  const filesWithoutDashes = [
    'dashboard/freshness.js',
    'dashboard/workspace.js',
    'dashboard/fetch-gop.js',
    'dashboard/app.js',
    'tests/js/test_partner_chat_open_guard.js',
  ];
  for (const relPath of filesWithoutDashes) {
    const text = readRepoFile(relPath);
    expect(relPath + ' contains no long dash', !text.includes(EM_DASH) && !text.includes(EN_DASH));
  }
}

async function main() {
  await checkOpenTimeouts();
  checkStuckLoadIsReplaced();
  checkVersionDropsBatchLists();
  if (failedLabels.length) {
    console.log('\nFAIL - test_partner_chat_open_guard: ' + failedLabels.length);
    process.exit(1);
  }
  console.log('\nOK - test_partner_chat_open_guard: all pass');
}

main().catch((err) => {
  console.log('FAIL crashed: ' + ((err && err.stack) || err));
  process.exit(1);
});
