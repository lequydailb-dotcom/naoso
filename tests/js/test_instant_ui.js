// Making pages and chats show up without waiting.
//
// Run: node tests/js/test_instant_ui.js
//
// The owner complained that switching pages or jumping between chats in the history paused for
// a few seconds ("load các trang, load lịch sử chuyển từ hội thoại này sang hội thoại khác bị
// delay mấy giây"). Over a tunnel with 250 ms of latency, a chat not held in memory needed about
// 330 ms to appear and a page between 0.3 and 1.4 s, on every single visit.
//
// The fix has four parts, and each section below guards one of them:
//   1. chat-cache.js, the IndexedDB store of chats: at most 50, nothing older than a week, and it
//      quietly keeps nothing when IndexedDB is missing.
//   2. app.js: loads that store on start, paints a stored chat immediately (even straight after
//      a reload), asks for a fresh copy when the open chat has grown instead of throwing it away,
//      refreshes chats that finished answering off screen, and pre-loads the top of the history
//      list one chat at a time (skipped entirely when the browser asks to save data).
//   3. fetch-gop.js: during the first paint of a console page it answers reads (including ones
//      carrying their own timeout signal) from the copy kept from the last visit while it asks
//      the server, tells console.js when the fresh answer differs, sends later reads of that
//      visit to the server, and throws all copies away on any write (bookkeeping posts aside)
//      and when a chat turn finishes.
//   4. console.js: repaints such a page unless the owner has already clicked or typed on it,
//      and clears the stored chats on sign out.
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const repoRoot = path.join(__dirname, '..', '..');
const readRepoFile = (relPath) => fs.readFileSync(path.join(repoRoot, relPath), 'utf8');

const failedLabels = [];

function check(label, passed, detail) {
  let line = (passed ? 'ok   ' : 'FAIL ') + label;
  if (!passed && detail !== undefined) line += '  ' + JSON.stringify(detail);
  console.log(line);
  if (!passed) failedLabels.push(label);
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const nextTurn = () => sleep(0);

const ONE_DAY_MS = 864e5;

// Section 1: the chat store on its own (under node there is no IndexedDB).
async function testChatStore() {
  const chatCache = require(path.join(repoRoot, 'dashboard', 'chat-cache.js'));
  const now = 1e12;

  // Sixty chats opened one second apart, newest first, plus one that is eight days old.
  const records = Array.from({ length: 60 }, (_, index) => ({
    id: 'c' + index,
    at: now - index * 1000,
  }));
  records.push({ id: 'old', at: now - 8 * ONE_DAY_MS });

  const dropped = chatCache.toDrop(records, now, chatCache.MAX, chatCache.MAX_AGE);
  check('the store holds 50 chats at most', chatCache.MAX === 50 && dropped.length === 11);
  check(
    'the least recently opened chats are dropped first',
    dropped.includes('c59') && dropped.includes('c50') && !dropped.includes('c49'),
  );
  check(
    'a chat stored for more than a week is dropped',
    dropped.includes('old') && chatCache.MAX_AGE === 7 * ONE_DAY_MS,
  );

  const allStored = await chatCache.all();
  const putResult = await chatCache.put('x', { messages: [] });
  const clearResult = await chatCache.clear();
  check(
    'with no IndexedDB the store keeps nothing and never throws',
    allStored.length === 0 && putResult === null && clearResult === null,
  );
}

// Section 2: app.js. We lift only the functions and constants we need out of the real source
// and run them inside a vm sandbox whose globals stand in for the rest of the page.
const appSource = readRepoFile('dashboard/app.js');

// Cut a top-level `function name(...) { ... }` out of app.js, from its line start to the
// closing brace sitting at column 0.
function extractFunction(name) {
  const declAt = appSource.indexOf('function ' + name + '(');
  if (declAt < 0) throw new Error('missing ' + name);
  const lineStart = appSource.lastIndexOf('\n', declAt) + 1;
  const bodyEnd = appSource.indexOf('\n}', declAt) + 2;
  return appSource.slice(lineStart, bodyEnd);
}

// Cut a one-line top-level `const name = ...;` out of app.js and turn it into `var`, so it
// becomes a property of the sandbox that the test can reach.
function extractConstAsVar(name) {
  const match = new RegExp('^const ' + name + ' = [^\\n]*$', 'm').exec(appSource);
  if (!match) throw new Error('missing const ' + name);
  return match[0].replace(/^const /, 'var ');
}

const APP_CONSTANTS = [
  'SESSION_CACHE_LIMIT',
  'SESSION_CACHE_AGE',
  'PREFETCH_FRESH_MS',
  'WARM_LIMIT',
  'WARM_FRESH_FOR',
  'sessionCache',
  'sessionLoads',
];

const APP_FUNCTIONS = [
  'sessionUrl',
  'writeSessionCache',
  'readSessionCache',
  'sessionFingerprint',
  'fetchSession',
  'warmSession',
  'prefetchMany',
  'forgetSessionIfChanged',
  'loadSession',
];

// Fake /sessions/<id> endpoint: records which chat was asked for and answers after 5 ms with a
// deep copy of whatever the test placed in `serverChats`.
function makeSessionFetch(log) {
  return (url) => {
    const chatId = decodeURIComponent(url.split('/')[2].split('?')[0]);
    log.requested.push(chatId);
    const reply = () => JSON.parse(JSON.stringify(log.serverChats[chatId]));
    return new Promise((resolve) =>
      setTimeout(() => resolve({ json: () => Promise.resolve(reply()) }), 5),
    );
  };
}

function buildAppSandbox(overrides) {
  const log = { requested: [], painted: [], serverChats: {} };
  const pageGlobals = {
    MSGS_PER_PAGE: 30,
    activeSid: null,
    chatLog: [],
    talkMode: false,
    openCounter: 0,
    currentBrainPath: () => 'b',
    stopHandsFree() {},
    dropOldSessionWork() {},
    ignoreError() {},
    Date,
    Map,
    JSON,
    Promise,
    encodeURIComponent,
    setTimeout,
    clearTimeout,
    OPEN_SLOW_MS: 8000,
    clearOpenNotice() {},
    // The "slow / failed to open" notice has its own test: test_chat_open_notice.js
    showOpenNoticeLine() {},
    navigator: {},
    fetch: makeSessionFetch(log),
  };
  const sandbox = Object.assign(pageGlobals, overrides || {});
  vm.createContext(sandbox);

  for (const name of APP_CONSTANTS) vm.runInContext(extractConstAsVar(name), sandbox);
  vm.runInContext(
    'var openedSnapshot = null; var keptChatsPromise = null; var warmingUp = false;',
    sandbox,
  );
  for (const name of APP_FUNCTIONS) vm.runInContext(extractFunction(name), sandbox);

  // Stand-in for the real painter: note what was drawn and update the "open chat" state the
  // way app.js does after a paint.
  sandbox.repaintSession = (id, sess, ticket, capNhat) => {
    log.painted.push({ id, n: sess.messages.length, capNhat });
    sandbox.activeSid = id;
    sandbox.chatLog = sess.messages.slice();
    vm.runInContext('openedSnapshot = { id: activeSid, len: chatLog.length };', sandbox);
  };
  return { sandbox, log };
}

const assistantMessage = (n) => ({
  id: n,
  role: 'assistant',
  content: 'x' + n,
  content_sha: 's' + n,
  ts: n,
});

const chatWith = (...messageNumbers) => ({
  brain: 'b',
  has_more: false,
  messages: messageNumbers.map(assistantMessage),
});

async function testStoredChats() {
  check(
    'room for 50 chats, kept for a week instead of five minutes',
    /^const SESSION_CACHE_LIMIT = 50;$/m.test(appSource) &&
      /^const SESSION_CACHE_AGE = 7 \* 24 \* 3600 \* 1000;$/m.test(appSource),
  );
  check(
    'each fresh copy is saved into the store',
    /window\.NaotaChatCache\.put\(sessId, session, stamp\)/.test(appSource),
  );
  check(
    'the store is loaded a single time on start',
    /window\.NaotaChatCache\.all\(\)\s*\.then/.test(appSource),
  );

  // Just after a reload the stored copy comes out of IndexedDB before the server replies,
  // and it should be painted the moment it arrives.
  const { sandbox, log } = buildAppSandbox();
  log.serverChats.A = chatWith(1, 2);
  let finishLoadingStore;
  sandbox.keptChatsPromise = new Promise((resolve) => {
    finishLoadingStore = resolve;
  });
  const openingA = sandbox.loadSession('A');
  check(
    'the server request goes out first, without waiting for the store',
    log.requested.join() === 'A',
  );

  const oneHourAgo = Date.now() - 3600e3;
  sandbox.sessionCache.set('A', { sess: chatWith(1, 2), at: oneHourAgo });
  finishLoadingStore();
  await nextTurn();
  await nextTurn();
  check(
    'the stored chat is painted once loaded, ahead of the server reply',
    log.painted.length === 1 && log.painted[0].n === 2,
  );
  await openingA;
  check('a server reply identical to the copy causes no repaint', log.painted.length === 1);

  // Copies used to expire after five minutes; an hour-old one must still be painted first,
  // then corrected by the newer reply.
  log.serverChats.B = chatWith(3, 4);
  sandbox.sessionCache.set('B', { sess: chatWith(3), at: Date.now() - 3600e3 });
  log.painted.length = 0;
  await sandbox.loadSession('B');
  const [firstPaint, secondPaint] = log.painted;
  check(
    'an hour-old copy paints immediately, then the newer reply paints once more',
    log.painted.length === 2 &&
      firstPaint.n === 1 &&
      secondPaint.n === 2 &&
      secondPaint.capNhat === true,
  );

  check(
    'a chat that finished answering off screen gets its copy reloaded',
    /pkt\.type === 'turn_saved' && chatId && chatId !== activeSid && sessionCache\.has\(chatId\)\)\s*fetchSession\(chatId\)/.test(
      appSource,
    ),
  );
}

async function testPreloading() {
  const historyIds = ['a', 'b', 'c', 'd', 'e', 'f', 'g', 'h', 'i', 'j'];
  const { sandbox, log } = buildAppSandbox({ requestIdleCallback: (fn) => setTimeout(fn, 0) });
  for (const id of historyIds) log.serverChats[id] = chatWith(1);

  // 'a' is the chat on screen and 'b' already has a fresh copy, so both should be skipped.
  sandbox.activeSid = 'a';
  sandbox.sessionCache.set('b', { sess: log.serverChats.b, at: Date.now() });
  sandbox.prefetchMany(historyIds);
  await nextTurn();
  check('preloading asks for one chat at a time', log.requested.length === 1);

  for (let round = 0; round < 40; round++) await sleep(6);
  check(
    'it passes over the open chat and fresh copies, and stops after 8',
    log.requested.join() === 'c,d,e,f,g,h,i,j',
    log.requested,
  );

  const dataSaver = buildAppSandbox({ navigator: { connection: { saveData: true } } });
  dataSaver.sandbox.prefetchMany(['x', 'y']);
  await nextTurn();
  check(
    'nothing is preloaded when the browser asks to save data',
    dataSaver.log.requested.length === 0,
  );

  const sessionsUi = readRepoFile('dashboard/sessions-ui.js');
  check(
    'the history list preloads its top 8 chats',
    /const api = sessionsApi\(\);\s*if \(api && api\.prefetchMany\)\s*attempt\(\(\) => api\.prefetchMany\(rows\.slice\(0, 8\)/.test(
      sessionsUi,
    ) &&
      /const sessionsApi = \(\) => window\.NaotaSessions;/.test(sessionsUi) &&
      /prefetchMany: prefetchMany/.test(appSource),
  );
}

// Section 3: fetch-gop.js, answering page reads from the previous visit.
const TEST_ORIGIN = 'https://j.example';

// A fake browser window whose fetch logs "METHOD url" and replies with the current value of
// `server.body` after 5 ms. fetch-gop.js wraps this fetch when it is loaded.
function buildFakeWindow(server) {
  const win = new EventTarget();
  const jsonReply = () =>
    new Response(JSON.stringify(server.body), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  win.location = { origin: TEST_ORIGIN };
  win.fetch = (url, init) => {
    const method = (init && init.method) || 'GET';
    server.calls.push(method + ' ' + url);
    return new Promise((resolve) => setTimeout(() => resolve(jsonReply()), 5));
  };
  return win;
}

async function testPageCopies() {
  const fetchGop = require(path.join(repoRoot, 'dashboard', 'fetch-gop.js'));
  check(
    'reads made by console pages may be served from a copy',
    fetchGop.swrKey('/skills?brain=brain', undefined, TEST_ORIGIN) === '/skills?brain=brain' &&
      fetchGop.swrKey('/connect/catalog', undefined, TEST_ORIGIN) !== '' &&
      fetchGop.swrKey('/telegram/status', undefined, TEST_ORIGIN) !== '',
  );
  check(
    'chats, live boards and forced refreshes are never served from a copy',
    fetchGop.swrKey('/sessions/abc?limit=30', undefined, TEST_ORIGIN) === '' &&
      fetchGop.swrKey('/kanban?brain=b', undefined, TEST_ORIGIN) === '' &&
      fetchGop.swrKey('/settings', { cache: 'no-store' }, TEST_ORIGIN) === '' &&
      fetchGop.swrKey('/usage/insights?refresh=1', undefined, TEST_ORIGIN) === '',
  );
  check(
    'marking a chat read leaves copies alone, saving a setting does not',
    fetchGop.keepsCopies('/sessions/x/read', { method: 'POST' }, TEST_ORIGIN) &&
      !fetchGop.keepsCopies('/settings', { method: 'POST', body: '{}' }, TEST_ORIGIN),
  );

  // Now load the real script into a sandbox with the fake window and drive it.
  const server = { calls: [], body: { v: 1 } };
  const win = buildFakeWindow(server);
  const pageDataEvents = [];
  win.addEventListener('naota:page-data', (event) => pageDataEvents.push(event.detail));
  const sandbox = vm.createContext({
    window: win,
    location: win.location,
    Response,
    CustomEvent,
    URL,
    Promise,
    Date,
    setTimeout,
    document: {},
  });
  vm.runInContext(readRepoFile('dashboard/fetch-gop.js'), sandbox);
  const gop = win.NaotaFetchGop;
  const getJson = async (url) => (await win.fetch(url)).json();
  const SKILLS_URL = '/skills?brain=b';

  // First visit: nothing kept yet.
  gop.pageStart('skills');
  check(
    'on the first visit the read reaches the server',
    (await getJson(SKILLS_URL)).v === 1 && server.calls.length === 1,
  );
  check(
    'reads during the first paint reuse that one reply',
    (await getJson(SKILLS_URL)).v === 1 && server.calls.length === 1,
  );

  // Second visit, after the 1.5 s sharing window has closed; the server now says v=2.
  await sleep(1600);
  server.body = { v: 2 };
  gop.pageStart('skills');
  const startedAt = Date.now();
  const copyReply = await getJson(SKILLS_URL);
  check(
    'on the next visit the page gets the kept copy instantly',
    copyReply.v === 1 && Date.now() - startedAt < 5,
  );
  await sleep(20);
  check('...and the server is asked again behind it', server.calls.length === 2);
  check(
    '...and the page is told the reply changed',
    pageDataEvents.length === 1 && pageDataEvents[0].page === 'skills',
  );
  check(
    'the repaint that follows reads the new reply with no extra request',
    (await getJson(SKILLS_URL)).v === 2 && server.calls.length === 2,
  );

  // Once the first paint of this visit is over, reads go back to the server so the page is
  // never a step behind.
  await sleep(2600);
  check(
    'a later read in the same visit goes to the server',
    (await getJson(SKILLS_URL)).v === 2 && server.calls.length === 3,
  );

  // Settings, Channels and Models pass their own abort signal for a timeout; those reads must
  // still be served from the copy.
  await sleep(1600);
  gop.pageStart('channels');
  const timeout = new AbortController();
  const signalStartedAt = Date.now();
  const signalReply = await (await win.fetch(SKILLS_URL, { signal: timeout.signal })).json();
  check(
    'a read with its own timeout signal also gets the copy instantly',
    signalReply.v === 2 && Date.now() - signalStartedAt < 5,
  );
  await sleep(20);

  // A bookkeeping post (mark as read) must not throw the copies away.
  await sleep(1600);
  await win.fetch('/sessions/abc/read', { method: 'POST' });
  server.body = { v: 3 };
  gop.pageStart('skills');
  check('marking a chat read keeps the copy', (await getJson(SKILLS_URL)).v === 2);
  await sleep(20);
  await sleep(20);

  // Any real write does, so the next read has to wait for the server.
  await win.fetch('/skills', { method: 'POST', body: 'x' });
  gop.pageStart('skills');
  const callsBeforeRead = server.calls.length;
  await getJson(SKILLS_URL);
  check(
    'any other write discards the copies, so the next read waits for the server',
    server.calls.length === callsBeforeRead + 1,
  );

  gop.forget();
  check(
    'forget() exists and runs when a chat turn ends',
    typeof gop.forget === 'function' &&
      /pkt\.type === 'turn_done'\) \{[\s\S]{0,3000}window\.NaotaFetchGop\.forget\(\);[\s\S]{0,40}announceSessions\(\);/.test(
        appSource,
      ),
  );
}

// Section 4: how console.js and index.html hook all this up.
const PAGES_REPAINTED = [
  'skills',
  'mcp',
  'channels',
  'settings',
  'models',
  'learn',
  'usage',
  'webhooks',
];
const PAGES_NOT_REPAINTED = ['chat', 'workspace', 'teams', 'conversations', 'files', 'tasks'];

// Also scan this file itself: it is listed so nobody slips a long dash into the test.
const FILES_WITHOUT_LONG_DASH = [
  'dashboard/chat-cache.js',
  'dashboard/fetch-gop.js',
  'tests/js/test_instant_ui.js',
];

function testWiring() {
  const consoleSource = readRepoFile('dashboard/console.js');
  check(
    'each page paint tells fetch-gop which page is showing',
    /async function renderPage\((\w+)\) \{[\s\S]{0,400}window\.NaotaFetchGop\.pageStart\(\1\);/.test(
      consoleSource,
    ),
  );

  const redrawMatch = /const REDRAW_PAGES = new Set\(\[([^\]]+)\]\)/.exec(consoleSource);
  const redrawList = redrawMatch ? redrawMatch[1] : '';
  const isListed = (page) =>
    redrawList.includes('"' + page + '"') || redrawList.includes("'" + page + "'");
  check('list and card pages repaint when their data changed', PAGES_REPAINTED.every(isListed));
  check(
    'chat pages, the editor and the live Tasks board do not',
    PAGES_NOT_REPAINTED.every((page) => !isListed(page)),
  );

  check(
    'a page the owner has already clicked or typed on is not repainted',
    /if \(Alpine\.store\(['"]nav['"]\)\.active !== (\w+) \|\| _pageTouched\) return;/.test(consoleSource) &&
      /\[['"]click['"], ['"]keydown['"], ['"]input['"], ['"]change['"]\]/.test(consoleSource),
  );
  check(
    'signing out empties the chat store',
    /await fetch\(['"]\/auth\/logout['"][\s\S]{0,300}window\.NaotaChatCache\.clear\(\)/.test(
      consoleSource,
    ),
  );

  const indexHtml = readRepoFile('dashboard/index.html');
  const chatCacheTagAt = indexHtml.indexOf('/static/chat-cache.js?v=');
  check(
    'index.html loads chat-cache.js ahead of app.js',
    chatCacheTagAt > 0 && chatCacheTagAt < indexHtml.indexOf('/static/app.js?v='),
  );

  const emDash = String.fromCharCode(0x2014);
  const enDash = String.fromCharCode(0x2013);
  for (const relPath of FILES_WITHOUT_LONG_DASH) {
    const text = readRepoFile(relPath);
    check(relPath + ' has no long dash', !text.includes(emDash) && !text.includes(enDash));
  }
}

async function main() {
  await testChatStore();
  await testStoredChats();
  await testPreloading();
  await testPageCopies();
  testWiring();
}

main().then(
  () => {
    if (failedLabels.length) {
      console.log('\nFAIL - test_instant_ui: ' + failedLabels.length);
      process.exit(1);
    }
    console.log('\nOK - test_instant_ui: all pass');
  },
  (error) => {
    console.log('FAIL crashed: ' + ((error && error.stack) || error));
    process.exit(1);
  },
);
