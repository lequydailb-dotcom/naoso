// Team chat opens with only the newest page; older pages load on their own near the top (owner,
// 18/11/2026: "phần tải tin nhắn trong nhóm ... tải rất lâu ... chỉ tải những tin gần nhất thôi
// lúc nào cuộn lên mới tải cả các tin bên trên").
//
//     python tests/run.py --js team_older_scroll -v
//
// The three loaders of teams.js (fetchOlder, topUpOlder, handleMsgsScroll) are cut out of the
// source and run in node against a fake state and a fake fetchMessages, so the real code is under test: one
// page at a time, a shared in-flight load, the spinner class added and removed, and a short page
// pulling more until the chat can scroll. The page wiring is read from the source.
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const ROOT = path.join(__dirname, '..', '..');
const readDashboard = (...parts) => fs.readFileSync(path.join(ROOT, 'dashboard', ...parts), 'utf8');
const src = readDashboard('teams.js');
const css = readDashboard('console.css');
const vi = JSON.parse(readDashboard('i18n', 'vi.json'));
const en = JSON.parse(readDashboard('i18n', 'en.json'));

let failureCount = 0;
function check(name, passed, detail) {
  const extra = passed || detail === undefined ? '' : '  ' + String(detail).slice(0, 500);
  console.log(`${passed ? 'ok   ' : 'FAIL '}${name}${extra}`);
  if (!passed) failureCount += 1;
}

// One function declared at one-tab indent inside teams.js, through its closing brace.
function functionSource(name) {
  const start = src.indexOf(`\n\tfunction ${name}(`);
  if (start < 0) return '';
  return src.slice(start, src.indexOf('\n\t}\n', start) + 4);
}

const nearMatch = /var OLDER_TRIGGER_PX = (\d+);/.exec(src);
const LOADER_NAMES = ['fetchOlder', 'topUpOlder', 'handleMsgsScroll'];
const loaderCode =
  (nearMatch ? nearMatch[0] : '') +
  LOADER_NAMES.map(functionSource).join('') +
  '\nthis.api = { loadOlder: fetchOlder, fillOlder: topUpOlder, onMsgsScroll: handleMsgsScroll };';

// Run the loaders inside a sandbox holding the team `state` and the given loadMsgs, which
// teams.js calls fetchMessages.
function runLoaders(state, loadMsgs) {
  const sandbox = vm.createContext({ state, Promise, fetchMessages: loadMsgs });
  vm.runInContext(loaderCode, sandbox);
  return sandbox.api;
}

function classSet() {
  const names = new Set();
  return {
    add: (name) => names.add(name),
    remove: (name) => names.delete(name),
    contains: (name) => names.has(name),
  };
}

// A fake page: the state S, the message list, and a loadMsgs(true) whose every call waits until
// the test releases it, then prepends one page of `page` older messages.
// options: clientHeight, scrollHeight, page, grow (scrollHeight added per page), lastPage.
function makePage(options = {}) {
  const list = {
    classList: classSet(),
    scrollTop: 0,
    clientHeight: options.clientHeight == null ? 600 : options.clientHeight,
    scrollHeight: options.scrollHeight == null ? 3000 : options.scrollHeight,
  };
  const state = {
    activeId: 'tm_a',
    team: { team_id: 'tm_a' },
    hasMore: true,
    filterTask: '',
    olderBusy: null,
    msgs: [{ id: 100 }, { id: 101 }],
    el: { querySelector: (selector) => (selector === '.tm-msgs' ? list : null) },
  };
  const loads = [];
  const pageSize = options.page || 30;

  function prependOlderPage() {
    const oldestId = state.msgs[0].id;
    const older = [];
    for (let back = pageSize; back >= 1; back--) older.push({ id: oldestId - back });
    state.msgs = older.concat(state.msgs);
    if (options.grow) list.scrollHeight += options.grow;
    if (options.lastPage && loads.length >= options.lastPage) state.hasMore = false;
  }

  function loadMsgs(older) {
    let resolveLoad;
    const pending = new Promise((resolve) => {
      resolveLoad = resolve;
    });
    loads.push({
      older,
      busyDuring: list.classList.contains('tm-older-busy'),
      release() {
        prependOlderPage();
        resolveLoad();
      },
      fail: () => resolveLoad(),
    });
    return pending;
  }

  return { S: state, box: list, loads, api: runLoaders(state, loadMsgs) };
}

const nextTurn = () => new Promise((resolve) => setImmediate(resolve));
const settleTwice = async () => {
  await nextTurn();
  await nextTurn();
};
const scrollEvent = (page) => page.api.onMsgsScroll({ currentTarget: page.box });
const isBusy = (page) => page.box.classList.contains('tm-older-busy');

function checkLoadersExist() {
  check(
    'the loaders are in teams.js',
    nearMatch &&
      functionSource('fetchOlder') &&
      functionSource('topUpOlder') &&
      functionSource('handleMsgsScroll'),
  );
  check(
    'auto-load starts within 240 px of the top, like the main chat',
    nearMatch && nearMatch[1] === '240',
    nearMatch && nearMatch[1],
  );
}

async function checkOnePageAtATime() {
  const page = makePage();
  const first = page.api.loadOlder();
  const second = page.api.loadOlder();
  check(
    'two asks while a page is on its way start ONE load (the same messages were put in twice before)',
    page.loads.length === 1 && page.loads[0].older === true,
    page.loads.length,
  );
  check('the second ask waits for the same load (the quote jump keeps going)', first === second);
  check('while it loads, the list wears the spinner class', isBusy(page));
  page.loads[0].release();
  const gotMore = await first;
  check(
    'done: older messages were added, the answer is true',
    gotMore === true && page.S.msgs.length === 32,
    page.S.msgs.length,
  );
  check(
    'done: the spinner class is gone and another page may load',
    !isBusy(page) && page.S.olderBusy === null,
  );
  page.api.loadOlder();
  check('the next ask starts the next page', page.loads.length === 2);
}

async function checkNothingToLoad() {
  const cases = [
    ['no more pages: nothing is asked', (S) => (S.hasMore = false)],
    ['a chat filtered on one job has no older pages', (S) => (S.filterTask = 't_1')],
    ['an empty chat (still loading) asks nothing', (S) => (S.msgs = [])],
  ];
  for (const [label, prepare] of cases) {
    const page = makePage();
    prepare(page.S);
    check(label, (await page.api.loadOlder()) === false && page.loads.length === 0);
  }
}

async function checkFailedPage() {
  const page = makePage();
  const pending = page.api.loadOlder();
  page.loads[0].fail();
  check(
    'a page that failed answers false and frees the loader',
    (await pending) === false && page.S.olderBusy === null && !isBusy(page),
  );

  // A network error: loadMsgs rejects outright.
  const offline = makePage();
  const offlineApi = runLoaders(offline.S, () => Promise.reject(new Error('offline')));
  check(
    'a network error answers false and frees the loader',
    (await offlineApi.loadOlder()) === false && offline.S.olderBusy === null,
  );
}

async function checkTeamSwitchMidLoad() {
  const page = makePage();
  const pending = page.api.loadOlder();
  // openTeam forgets the previous team's load and moves to another team.
  page.S.olderBusy = null;
  page.S.activeId = 'tm_b';
  page.loads[0].release();
  check(
    'a page of the team left behind does not count as more for the new one',
    (await pending) === false,
  );
}

function checkScrolling() {
  const page = makePage();
  page.box.scrollTop = 1500;
  scrollEvent(page);
  check('reading far from the top: nothing loads', page.loads.length === 0);
  page.box.scrollTop = 120;
  scrollEvent(page);
  scrollEvent(page);
  check(
    'near the top: the next older page loads, once for a burst of scroll events',
    page.loads.length === 1,
  );

  const noRecord = makePage();
  noRecord.S.team = null;
  noRecord.box.scrollTop = 0;
  scrollEvent(noRecord);
  check(
    "the team's record not here yet (chat shows Loading): a scroll to the top loads nothing",
    noRecord.loads.length === 0,
  );
}

async function checkShortChatFills() {
  const page = makePage({ scrollHeight: 300, clientHeight: 600, page: 5, grow: 200 });
  page.api.fillOlder();
  check('a newest page too short to scroll loads the page before it', page.loads.length === 1);
  page.loads[0].release();
  await settleTwice();
  check('still too short: one more page', page.loads.length === 2);
  page.loads[1].release();
  await settleTwice();
  check(
    'tall enough to scroll now: it stops',
    page.loads.length === 2 && page.box.scrollHeight === 700,
    page.box.scrollHeight,
  );

  const hidden = makePage({ scrollHeight: 300, clientHeight: 0 });
  hidden.api.fillOlder();
  check('a hidden chat (height 0) loads nothing', hidden.loads.length === 0);

  const reachesStart = makePage({
    scrollHeight: 300,
    clientHeight: 600,
    page: 1,
    grow: 10,
    lastPage: 2,
  });
  reachesStart.api.fillOlder();
  reachesStart.loads[0].release();
  await settleTwice();
  reachesStart.loads[1].release();
  await settleTwice();
  check(
    'the first message of the team reached: it stops',
    reachesStart.loads.length === 2 && reachesStart.S.hasMore === false,
  );
}

function checkWiring() {
  check(
    'page: the list listens to its own scroll (passive) to load older pages',
    src.includes("msgsEl.addEventListener('scroll', handleMsgsScroll, { passive: true });"),
  );
  check(
    'page: the Older button and the quote jump go through the same loader',
    src.includes("if (tm.classList.contains('tm-older')) return fetchOlder();") &&
      /loadOlder: function \(\) \{\s*return fetchOlder\(\);\s*\},/.test(src) &&
      !src.includes('return fetchMessages(true)'),
  );
  check(
    "page: opening a team forgets the last team's 'more above' and its load in flight, then fills a short chat",
    /state\.hasMore = false;\s*state\.olderBusy = null;/.test(src) &&
      /rememberTeam\(\);\s*fetchFolder\(\);\s*fetchSkills\(\);\s*if \(state\.side && state\.tab === 'info'\) fetchInfo\(\);\s*topUpOlder\(\);/.test(
        src,
      ),
  );
  check(
    "page: the button holds both labels, so a reused node never keeps 'Loading'",
    /<span class="tm-older-idle">' \+\s*escapeHtml\(tr\('teams\.older'\)\)/.test(src) &&
      /<span class="tm-older-wait">' \+\s*escapeHtml\(tr\('teams\.older_loading'\)\)/.test(src),
  );
  check(
    "CSS: the list's busy class swaps the label for a spinner line and blocks a second press",
    /\.tm-older-wait \{ display: none; \}/.test(css) &&
      /\.tm-msgs\.tm-older-busy \.tm-older \{ pointer-events: none;/.test(css) &&
      /\.tm-msgs\.tm-older-busy \.tm-older-idle \{ display: none; \}/.test(css) &&
      /\.tm-msgs\.tm-older-busy \.tm-older-wait \{ display: inline; \}/.test(css) &&
      /\.tm-older-wait::before \{[^}]*animation: tm-spin/.test(css),
  );
  const viLabel = vi['teams.older_loading'];
  const enLabel = en['teams.older_loading'];
  check(
    'i18n: the loading label in vi and en, no long dash',
    viLabel && enLabel && !/[\u2013\u2014]/.test(viLabel + enLabel),
  );
}

(async () => {
  checkLoadersExist();
  await checkOnePageAtATime();
  await checkNothingToLoad();
  await checkFailedPage();
  await checkTeamSwitchMidLoad();
  checkScrolling();
  await checkShortChatFills();
  checkWiring();

  console.log();
  if (failureCount) {
    console.log(failureCount + ' FAILED');
    process.exit(1);
  }
  console.log('ALL OK');
})();
