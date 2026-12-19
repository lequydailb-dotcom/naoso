/* Speed of moving around the dashboard: chats, the Tasks page and the Teams page should paint
   right away from data already on hand.

   First round of guarantees:
   - nap-cham.js starts every file of a page group in one go (async=false keeps them in order),
     instead of chaining them;
   - app.js remembers recently opened chats: reopening paints from memory, an identical server
     reply causes no repaint, and a hover prefetch is reused by the click that follows it;
   - workspace.js opens a partner's last known chat while it is still asking which chat is newest;
   - the Tasks page paints its previous state when you come back, the Teams page keeps teams it
     has opened and skips a refetch of the open team on a "read" event.

   Second round, same day (owner complaint: New conversation and history switching on Partners
   feel slow):
   - a chat New conversation just created opens blank and never asks for its empty message list,
     and the previous chat disappears on the click itself;
   - the right column (settings form, history list) is left alone when the partner is the same;
   - an ordinary switch (event reason "open") only moves the highlight in history, with no list,
     unread, job or inbox request;
   - the model bar and the project chip reuse one /sessions/<id>/meta call.

   Third round (owner: an old chat takes seconds to open, on Chat, Workflow and Teams as well),
   measured with the CPU slowed 4x: history bubbles skip the fade-in (every bubble had become its
   own compositor layer, roughly 660 ms per switch), Alpine stops observing chat nodes, the chat
   view no longer downloads stored tool calls it never renders, and Teams sends its requests
   before painting rather than after. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.join(__dirname, '..', '..');
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), 'utf8');
const failures = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failures.push(label);
}
const nextTurn = () => new Promise((resolve) => setTimeout(resolve, 0));

/* Slice one top-level `function name(` out of a source text, up to its closing brace at column 0. */
function topLevelFunction(source, name) {
  const at = source.indexOf('function ' + name + '(');
  if (at < 0) throw new Error('missing ' + name);
  const lineStart = source.lastIndexOf('\n', at) + 1;
  return source.slice(lineStart, source.indexOf('\n}', at) + 2);
}

/* Text between two markers, used to lift one inner function out of an IIFE module. */
const between = (source, from, to) => source.slice(source.indexOf(from), source.indexOf(to));

// nap-cham.js: all files of one group go out together.
async function groupLoader() {
  const inserted = [];
  const fakeTag = (tag) => ({ tag });
  const collect = (node) => inserted.push(node);
  const fakeDocument = {
    readyState: 'loading',
    getElementById: () => ({
      textContent: JSON.stringify({
        a: ['/static/x.css?v=1', '/static/x.js?v=1', '/static/y.js?v=1'],
      }),
    }),
    createElement: fakeTag,
    head: { appendChild: collect },
    body: { appendChild: collect },
  };
  const fakeWindow = { addEventListener() {}, requestIdleCallback: null };
  const sandbox = vm.createContext({
    window: fakeWindow,
    document: fakeDocument,
    setTimeout,
    Promise,
    JSON,
    Array,
  });
  vm.runInContext(read('dashboard/nap-cham.js'), sandbox);
  const loader = fakeWindow.NaotaNapCham;
  const groupReady = loader.cho('a');
  await nextTurn();
  check(
    'every file of the group is requested before the first one has loaded',
    inserted.length === 3,
  );
  const urls = inserted.map((node) => node.href || node.src);
  check(
    'CSS first, then the scripts in the declared order',
    urls.join(',') === '/static/x.css?v=1,/static/x.js?v=1,/static/y.js?v=1',
  );
  const scripts = inserted.filter((node) => node.src);
  check(
    'scripts keep their run order (async = false)',
    scripts.every((node) => node.async === false),
  );

  let resolved = false;
  groupReady.then(() => {
    resolved = true;
  });
  inserted[0].onload();
  inserted[1].onload();
  await nextTurn();
  check('the group is not done while one file is still loading', !resolved && !loader.daXong('a'));
  inserted[2].onload();
  await groupReady;
  check('the group is done once every file has loaded', loader.daXong('a'));

  check(
    'the Tasks page is among the first groups of the background load',
    /UU_TIEN = \['congviec', 'teams', 'nhiemvu'/.test(read('dashboard/nap-cham.js')),
  );
  check(
    "pointing at a rail item starts loading that page's code",
    /closest\(['"]\.rail-item\[data-page\]['"]\)/.test(read('dashboard/console.js')) &&
      /:data-page="it\.id"/.test(read('dashboard/index.html')),
  );
}

// app.js: the per-chat cache.
const APP = read('dashboard/app.js');

/* `const NAME = ...` from app.js as a `var`, so it can be run again inside a sandbox. */
function appConstAsVar(name) {
  const found = new RegExp('^const ' + name + ' = [^\\n]*$', 'm').exec(APP);
  if (!found) throw new Error('missing const ' + name);
  return found[0].replace(/^const /, 'var ');
}

const CACHE_CONSTS = [
  'SESSION_CACHE_LIMIT',
  'SESSION_CACHE_AGE',
  'PREFETCH_FRESH_MS',
  'sessionCache',
  'sessionLoads',
];
const CACHE_FUNCTIONS = [
  'sessionUrl',
  'writeSessionCache',
  'readSessionCache',
  'sessionFingerprint',
  'fetchSession',
  'warmSession',
  'forgetSessionIfChanged',
  'loadSession',
];

const message = (id, sha) => ({ id, role: 'assistant', content: 'x', content_sha: sha, ts: id });

async function chatCache() {
  let requestCount = 0;
  const serverChats = {};
  const paints = [];
  const sandbox = {
    MSGS_PER_PAGE: 30,
    activeSid: null,
    chatLog: [],
    talkMode: false,
    openCounter: 0,
    currentBrainPath: () => 'b',
    stopHandsFree() {},
    dropOldSessionWork() {},
    ignoreError() {},
    window: {},
    Date,
    Map,
    JSON,
    Promise,
    encodeURIComponent,
    setTimeout,
    clearTimeout,
    OPEN_SLOW_MS: 8000,
    clearOpenNotice() {},
    showOpenNoticeLine() {}, // slow or failed open line, covered by test_chat_open_notice.js
    fetch(url) {
      requestCount += 1;
      const chatId = decodeURIComponent(url.split('/')[2].split('?')[0]);
      // Copy at read time, so later edits to serverChats never leak into an earlier reply.
      const snapshot = () => JSON.parse(JSON.stringify(serverChats[chatId]));
      return Promise.resolve({ json: () => Promise.resolve(snapshot()) });
    },
  };
  vm.createContext(sandbox);
  for (const name of CACHE_CONSTS) vm.runInContext(appConstAsVar(name), sandbox);
  vm.runInContext('var openedSnapshot = null; var keptChatsPromise = null;', sandbox);
  for (const name of CACHE_FUNCTIONS) vm.runInContext(topLevelFunction(APP, name), sandbox);
  // Painting really touches the DOM; this stand-in logs each paint and keeps the same bookkeeping.
  sandbox.repaintSession = (id, sess, ticket, capNhat) => {
    paints.push({ id, n: sess.messages.length, capNhat });
    sandbox.activeSid = id;
    sandbox.chatLog = sess.messages.slice();
    vm.runInContext('openedSnapshot = { id: activeSid, len: chatLog.length };', sandbox);
  };
  const open = (...args) => sandbox.loadSession(...args);

  serverChats.A = { brain: 'b', has_more: false, messages: [message(1, 'a'), message(2, 'b')] };
  serverChats.B = { brain: 'b', has_more: false, messages: [message(3, 'c')] };

  await open('A');
  check(
    'first open of a chat draws once, from the server',
    paints.length === 1 && paints[0].id === 'A' && requestCount === 1,
  );
  await open('B');
  paints.length = 0;
  const reopen = open('A');
  check(
    'opening a chat seen before draws it at once, before the server answers',
    paints.length === 1 && paints[0].id === 'A',
  );
  await reopen;
  check('a server answer equal to what is on screen redraws nothing', paints.length === 1);

  serverChats.B.messages.push(message(4, 'd'));
  paints.length = 0;
  await open('B');
  check(
    'a newer server answer redraws the chat once more',
    paints.length === 2 && paints[1].n === 2 && paints[1].capNhat === true,
  );

  // The owner just typed into B, so it grew. Leaving it must refresh its cached copy right away
  // (it used to be thrown away, and returning to that chat always waited on the server).
  sandbox.chatLog.push(message(5, 'e'));
  serverChats.B.messages.push(message(5, 'e'));
  requestCount = 0;
  await open('A');
  await nextTurn();
  await nextTurn();
  const cachedB = sandbox.sessionCache.get('B');
  check(
    'a chat that grew while open is fetched again when left, and its copy kept',
    requestCount === 2 && sandbox.sessionCache.has('B') && cachedB.sess.messages.length === 3,
  );

  // Two hover prefetches and a click share a single request.
  serverChats.C = { brain: 'b', has_more: false, messages: [message(6, 'f')] };
  requestCount = 0;
  sandbox.warmSession('C');
  sandbox.warmSession('C');
  await open('C');
  check('a hover prefetch and the click after it make one request', requestCount === 1);
  check('NaotaSessions exposes prefetch', /prefetch: warmSession/.test(APP));

  // A chat created a moment ago paints empty and asks nothing.
  requestCount = 0;
  paints.length = 0;
  await open('NEW', null, { empty: true });
  check(
    'a just-created chat opens empty without a request',
    requestCount === 0 && paints.length === 1 && paints[0].id === 'NEW' && paints[0].n === 0,
  );
  check(
    'NaotaSessions exposes blank (clear the view at the click)',
    /blank: clearChat,/.test(APP) && /function clearChat\(\)/.test(APP),
  );
  check(
    'a switch tells listeners its reason',
    /announceSessions\('open'\)/.test(APP) &&
      /detail: \{ reason: why2 \|\| '' \}/.test(APP),
  );
}

// workspace.js: the remembered chat is opened alongside the "which is newest" request.
async function partnerChat() {
  const src = read('dashboard/workspace.js');
  const section = src.slice(
    src.indexOf('\tasync function openChat('),
    src.indexOf('\tfunction showError('),
  );
  const order = [];
  let current = null;
  const reqs = [];
  const ctx = {
    openTicket: 0,
    chatUsable: false,
    pageShown: true,
    setTimeout,
    clearTimeout,
    view: { loai: 'agent', sessionCuaPhien: {} },
    lastChatBy: { 'b|agent:a': 's-old' },
    lastChatKey: (x) => 'b|agent:' + x.slug,
    setChatUsable(v) {
      ctx.chatUsable = v;
    },
    drawHeader() {},
    drawRight() {
      order.push('vePhai');
    },
    rightDrawnFor: () => ctx.drawnFor === 'a',
    drawSteps() {},
    saveSpot() {},
    daDoc() {},
    coTinChuaDoc: () => false,
    mountAuto() {},
    brainKey: () => 'b',
    channelOf: (x) => 'agent:' + x.slug,
    formOf: (x) => x,
    t: (k) => k,
    stillViewing: () => true,
    selectedItem: () => ({ slug: 'a' }),
    progressFor: () => ({}),
    showError() {},
    getJson: (url) => {
      order.push('api');
      return new Promise((r) => reqs.push(r));
    },
    window: {
      NaotaSessions: {
        current: () => current,
        new: () => {
          current = null;
        },
        blank: () => {
          order.push('blank');
        },
        open: async (id, still, opts) => {
          order.push('open:' + id + (opts && opts.empty ? ':empty' : ''));
          current = id;
        },
      },
    },
  };
  vm.createContext(ctx);
  vm.runInContext(section, ctx);
  const p = ctx.openChat({ slug: 'a' }, false);
  const net = order.filter((x) => x !== 'vePhai');
  check(
    "the remembered chat opens before the 'which chat is newest' answer",
    net[0] === 'open:s-old' && net[1] === 'api',
  );
  reqs[0]({ sessions: [{ id: 's-old' }] });
  check(
    'still the newest: it is not opened a second time',
    (await p) === true && order.filter((x) => x.indexOf('open:') === 0).length === 1,
  );
  order.length = 0;
  const p2 = ctx.openChat({ slug: 'a' }, false);
  reqs[1]({ sessions: [{ id: 's-new' }] });
  await p2;
  check(
    'a newer chat on the server wins',
    current === 's-new' && ctx.lastChatBy['b|agent:a'] === 's-new',
  );
  // New conversation for the partner whose column is already drawn.
  ctx.drawnFor = 'a';
  order.length = 0;
  const p3 = ctx.openChat({ slug: 'a' }, true);
  check(
    'New conversation clears the chat at the click and does not rebuild the right column',
    order[0] === 'blank' && order.indexOf('vePhai') < 0,
  );
  reqs[2]({ id: 's-made' });
  await p3;
  check(
    'the chat it made opens empty, with no request for its messages',
    order.indexOf('open:s-made:empty') >= 0 && current === 's-made',
  );
  ctx.drawnFor = '';
  order.length = 0;
  const p4 = ctx.openChat({ slug: 'a' }, false);
  check('another partner still gets its right column drawn', order[0] === 'vePhai');
  reqs[3]({ sessions: [{ id: 's-new' }] });
  await p4;
}

// An ordinary switch must not trigger extra requests.
function plainSwitch() {
  const historySide = read('dashboard/sessions-ui.js');
  check(
    'the history list only re-lights its row on a switch',
    /const justOpened = !!\(evt && evt\.detail && evt\.detail\.reason === 'open'\);\s*if \(!justOpened \|\| !highlightOpenRow\(\)\) scheduleRefresh\(\);/.test(
      historySide,
    ) && /function highlightOpenRow\(\)/.test(historySide),
  );
  const workspaceSrc = read('dashboard/workspace.js');
  check(
    'job and unread counts are not reread on a switch',
    /if \(!isPlainSwitch\(evt\)\) scheduleJobCounts\(\);/.test(workspaceSrc) &&
      /if \(!isPlainSwitch\(evt\)\) scheduleUnread\(\);/.test(workspaceSrc),
  );
  check(
    'the Jobs tab does not reload on a switch',
    /var justOpened = event && event\.detail && event\.detail\.reason === 'open';\s*if \(!justOpened\) schedule\(\);/.test(
      read('dashboard/agent-jobs.js'),
    ),
  );

  // Inbox: skip the read POST and the reload when this chat has nothing unread.
  const notifications = read('dashboard/notifications.js');
  const inboxCheck = between(
    notifications,
    '\tfunction mayHaveUnreadFor(',
    '\tasync function sendInboxRead(',
  );
  const sandbox = vm.createContext({ state: { thuTai: false, thuChuaDoc: 0, thu: [] } });
  vm.runInContext(inboxCheck, sandbox);
  const needsRead = (sid) =>
    vm.runInContext('mayHaveUnreadFor(' + JSON.stringify(sid) + ')', sandbox);
  check('inbox not loaded yet: mark read to be safe', needsRead('x') === true);
  sandbox.state.thuTai = true;
  check('nothing unread: no inbox round trip', needsRead('x') === false);
  sandbox.state.thuChuaDoc = 1;
  sandbox.state.thu = [{ session_id: 'y', read: false }];
  check('unread for another chat only: no round trip', needsRead('x') === false);
  check('unread for this chat: marked read', needsRead('y') === true);
  sandbox.state.thuChuaDoc = 5;
  check('more unread than the list holds: marked read to be safe', needsRead('x') === true);
  check(
    'docPhien goes through that check',
    /docPhien\(sid\) \{\s*if \(!sid\) return;\s*if \(!mayHaveUnreadFor\(sid\)\) return;/.test(notifications),
  );

  const merger = require(path.join(ROOT, 'dashboard', 'fetch-gop.js'));
  check(
    'the model bar and the project chip share one meta request',
    merger.gopDuoc('/sessions/abc123/meta', undefined, 'http://x') &&
      !merger.gopDuoc('/sessions/abc123?limit=30', undefined, 'http://x'),
  );
}

// Tasks and Teams pages.
function tasksAndTeams() {
  const tasks = read('dashboard/tasks.js');
  check(
    'the Tasks page keeps what it showed when it closes',
    /function unmountPage\(\) \{\s*if \(!state\) return;\s*rememberView\(\);/.test(tasks),
  );
  check(
    'the Tasks page draws that at once on return, then refreshes',
    /if \(restoreView\(\)\) \{\s*try \{\s*fixView\(\);\s*draw\(\);/.test(tasks) &&
      /await refreshData\(\);/.test(tasks),
  );
  check(
    'a load that lands after the page closed writes nothing',
    /if \(!state \|\| state !== asked\) return;/.test(tasks),
  );
  const teams = read('dashboard/teams.js');
  check(
    'a team opened before draws from the cache',
    /applyTeam\(ident\);[\s\S]{0,600}?renderAll\(true\);/.test(teams),
  );
  check(
    "a 'read' event does not refetch the open team",
    /data\.type !== 'team_read' && data\.team_id === state\.activeId/.test(teams),
  );
}

// Third round: painting a chat from history stays cheap.
function lightHistoryPaint() {
  const css = read('dashboard/style.css');
  const staticBubble =
    /if \(\(buildingBatch \|\| insertingOlder\) && elm && elm\.classList\) elm\.classList\.add\('msg-tinh'\);/;
  check(
    'bubbles drawn from history skip the fade-in',
    staticBubble.test(APP) && /\.msg\.msg-tinh \{ animation: none; \}/.test(css),
  );
  check(
    'a message arriving live still fades in',
    /\.msg \{ animation: fadeIn 0\.2s ease; \}/.test(css),
  );
  check(
    'Alpine does not walk the chat area',
    /chatArea\._x_ignoreMutationObserver = true;/.test(APP),
  );
  check(
    "building a chat or a page of older messages runs outside Alpine's watcher",
    (APP.match(/outsideAlpine\(\(\) =>\s*list\.forEach/g) || []).length === 2,
  );

  // outsideAlpine: a plain call without Alpine, wrapped in mutateDom when Alpine is loaded.
  const helperStart = APP.indexOf('function outsideAlpine(');
  const helperSrc = APP.slice(helperStart, APP.indexOf('\n}', helperStart) + 2);
  const wrapped = [];
  const sandbox = vm.createContext({ window: {} });
  vm.runInContext(helperSrc, sandbox);
  check(
    'without Alpine the build still runs',
    vm.runInContext('outsideAlpine(() => 7)', sandbox) === 7,
  );
  sandbox.window.Alpine = {
    mutateDom: (callback) => {
      wrapped.push('paused');
      return callback();
    },
  };
  check(
    'with Alpine the build runs inside mutateDom',
    vm.runInContext('outsideAlpine(() => 8)', sandbox) === 8 && wrapped.length === 1,
  );
  check(
    'the chat view asks for messages without tool calls',
    /\?limit=\$\{MSGS_PER_PAGE\}&tools=0`/.test(APP) &&
      /\/messages\?limit=\$\{MSGS_PER_PAGE\}&tools=0`/.test(APP),
  );

  const teams = read('dashboard/teams.js');
  const requestsFirst =
    /var loadCount = Promise\.all\(\[fetchTeam\(\), fetchQueue\(\), fetchMessages\(false\)\]\);\s*\n\s*renderAll\(true\);\s*\n\s*loadCount\.then\(/;
  check('Teams: the three requests leave before the page is drawn', requestsFirst.test(teams));
  check(
    "Teams: the message list is kept out of Alpine's watcher",
    /boxEl\._x_ignoreMutationObserver = true;/.test(teams) && /alpine\.mutateDom\(syncFn\)/.test(teams),
  );
}

async function main() {
  await groupLoader();
  await chatCache();
  await partnerChat();
  plainSwitch();
  lightHistoryPaint();
  tasksAndTeams();
  if (failures.length) {
    console.log('\nFAIL - test_hieu_nang_chuyen_trang: ' + failures.length);
    process.exit(1);
  }
  console.log('\nOK - test_hieu_nang_chuyen_trang: all pass');
}

main().catch((err) => {
  console.log('FAIL crashed: ' + ((err && err.stack) || err));
  process.exit(1);
});
