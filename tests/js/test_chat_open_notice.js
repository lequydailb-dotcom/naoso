/* When a chat cannot be brought up to date, the screen has to say so (customer report,
   2026-11-20).

   For a week a customer's computer showed an old last message while the phone had the new ones,
   and one chat of 193 messages refused to open. dashboard/app.js had two quiet ways to get there:
   - the server's answer for a chat hung or failed. The copy kept in this browser stayed on screen
     as though it were current, and a chat without a copy simply did not open; neither case said a
     word;
   - one stored message that broke the renderer ended the drawing at that point (a single
     try/catch wrapped the whole chat), so the screen stopped on an older message and the error
     vanished without a trace.

   What this file holds in place:
   - openStoredSession shows "slow" (nothing on screen) or "stale" (a kept copy on screen) after
     OPEN_SLOW_MS, shows "failed" or "stale" when the read fails or returns an error, clears the
     line once a late answer arrives, and forgets a chat deleted elsewhere;
   - Retry asks the server again rather than waiting on the read that hung;
   - _safeDraw falls back to plain text for a message that throws (without a second bubble when
     the first one was already made) and reports the error;
   - restoreSession, opening a chat and loading older messages all draw through _safeDraw;
   - loi-may-khach.js offers report() for errors caught on purpose, and the new strings exist in
     vi and en.

    node tests/js/test_chat_open_notice.js
*/
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.join(__dirname, '..', '..');
const readRepoFile = (relative) => fs.readFileSync(path.join(ROOT, relative), 'utf8');
const APP = readRepoFile('dashboard/app.js');

const failures = [];
function check(label, passed, detail) {
  const suffix = !passed && detail !== undefined ? '  ' + JSON.stringify(detail) : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failures.push(label);
}
const nextTurn = () => new Promise((resolve) => setTimeout(resolve, 0));

// The source of one top-level function of app.js, from its line start to its closing brace.
function appFunction(name) {
  const at = APP.indexOf('function ' + name + '(');
  if (at < 0) throw new Error('missing ' + name);
  const lineStart = APP.lastIndexOf('\n', at) + 1;
  return APP.slice(lineStart, APP.indexOf('\n}', at) + 2);
}

// A one-line top-level const of app.js, turned into a var so the vm can hold it.
function appConstAsVar(name) {
  const found = new RegExp('^const ' + name + ' = [^\\n]*$', 'm').exec(APP);
  if (!found) throw new Error('missing const ' + name);
  return found[0].replace(/^const /, 'var ');
}

const storedMessage = (id) => ({
  id,
  role: 'assistant',
  content: 'x' + id,
  content_sha: 's' + id,
  ts: id,
});
const jsonResponse = (value) =>
  Promise.resolve({ json: () => Promise.resolve(JSON.parse(JSON.stringify(value))) });
const neverAnswers = () => new Promise(() => {});

// ---- loadSession and its slow / stale / failed line ----

const OPEN_CONSTS = [
  'SESSION_CACHE_LIMIT',
  'SESSION_CACHE_AGE',
  'PREFETCH_FRESH_MS',
  'OPEN_SLOW_MS',
  'sessionCache',
  'sessionLoads',
];
const OPEN_FUNCTIONS = [
  'sessionUrl',
  'writeSessionCache',
  'readSessionCache',
  'sessionFingerprint',
  'fetchSession',
  'forgetSessionIfChanged',
  'loadSession',
];

function bootOpener() {
  const state = {
    notices: [],
    hidden: 0,
    drawn: [],
    timers: [],
    fetches: 0,
    answer: null,
    deleted: [],
  };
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
    Date,
    Map,
    JSON,
    Promise,
    encodeURIComponent,
    window: {
      NaotaChatCache: {
        del(id) {
          state.deleted.push(id);
        },
      },
    },
    // Timers wait for the test: setTimeout hands back an id, state.fire() runs those still armed.
    setTimeout(callback, ms) {
      state.timers.push({ fn: callback, ms, on: true });
      return state.timers.length;
    },
    clearTimeout(timerId) {
      const timer = state.timers[timerId - 1];
      if (timer) timer.on = false;
    },
    fetch() {
      state.fetches++;
      return state.answer();
    },
    showOpenNoticeLine(id, kind) {
      state.notices.push(id + ':' + kind);
    },
    clearOpenNotice() {
      state.hidden++;
    },
  };
  vm.createContext(sandbox);
  for (const name of OPEN_CONSTS) vm.runInContext(appConstAsVar(name), sandbox);
  vm.runInContext('var openedSnapshot = null; var keptChatsPromise = null;', sandbox);
  for (const name of OPEN_FUNCTIONS) vm.runInContext(appFunction(name), sandbox);

  sandbox.repaintSession = (id, session, ticket, capNhat) => {
    state.drawn.push({ id, n: session.messages.length, capNhat });
    sandbox.activeSid = id;
    sandbox.chatLog = session.messages.slice();
    vm.runInContext('openedSnapshot = { id: activeSid, len: chatLog.length };', sandbox);
  };
  state.fire = () => {
    for (const timer of state.timers) {
      if (!timer.on) continue;
      timer.on = false;
      timer.fn();
    }
  };
  return { ctx: sandbox, st: state };
}

// An opener that already keeps a one-message copy of chat `id`.
function bootOpenerWithCopy(id) {
  const opener = bootOpener();
  opener.ctx.sessionCache.set(id, {
    sess: { brain: 'b', has_more: false, messages: [storedMessage(1)] },
    at: Date.now(),
  });
  return opener;
}

async function checkOpenNotice() {
  check('the wait before the line is a few seconds', /^const OPEN_SLOW_MS = 8000;/m.test(APP));

  // Nothing kept and the server stays silent: "slow" once the wait runs out.
  let { ctx, st } = bootOpener();
  st.answer = neverAnswers;
  ctx.loadSession('A');
  await nextTurn();
  check(
    'no line before the wait is over',
    st.notices.length === 0 && st.timers.length === 1 && st.timers[0].ms === 8000,
  );
  st.fire();
  check('a chat with no copy that hangs says it is slow', st.notices.join() === 'A:slow');

  // A copy is kept and the server stays silent: "stale".
  ({ ctx, st } = bootOpenerWithCopy('B'));
  st.answer = neverAnswers;
  ctx.loadSession('B');
  await nextTurn();
  st.fire();
  check(
    'a kept copy on screen while the server hangs is called stale',
    st.drawn.length === 1 && st.notices.join() === 'B:stale',
  );

  // The answer turns up after the line: the line goes and the chat is redrawn.
  ({ ctx, st } = bootOpenerWithCopy('C'));
  let answerLate;
  st.answer = () =>
    new Promise((resolve) => {
      answerLate = resolve;
    });
  const opening = ctx.loadSession('C');
  await nextTurn();
  st.fire();
  const hiddenBeforeAnswer = st.hidden;
  const fresh = { brain: 'b', has_more: false, messages: [storedMessage(1), storedMessage(2)] };
  answerLate({ json: () => Promise.resolve(fresh) });
  await opening;
  check(
    'a late answer removes the line and redraws the chat',
    st.hidden > hiddenBeforeAnswer &&
      st.drawn.length === 2 &&
      st.drawn[1].n === 2 &&
      st.drawn[1].capNhat === true,
  );

  // A quick answer: no line at all, and its timer is cancelled.
  ({ ctx, st } = bootOpener());
  st.answer = () => jsonResponse({ brain: 'b', has_more: false, messages: [storedMessage(1)] });
  await ctx.loadSession('D');
  st.fire();
  check('a fast answer leaves no line behind', st.notices.length === 0 && st.drawn.length === 1);

  // The read fails: no network left after the retries, or an HTML page where JSON was expected.
  ({ ctx, st } = bootOpener());
  st.answer = () => Promise.reject(new Error('Failed to fetch'));
  await ctx.loadSession('E');
  check(
    'a failed read with nothing on screen says failed',
    st.notices.join() === 'E:failed' && st.drawn.length === 0,
  );
  ({ ctx, st } = bootOpenerWithCopy('F'));
  st.answer = () =>
    Promise.resolve({ json: () => Promise.reject(new SyntaxError('Unexpected token <')) });
  await ctx.loadSession('F');
  check('a failed read with a copy on screen says stale', st.notices.join() === 'F:stale');

  // The chat was deleted somewhere else: every kept copy of it goes.
  ({ ctx, st } = bootOpenerWithCopy('G'));
  st.answer = () => jsonResponse({ error: 'not found' });
  await ctx.loadSession('G');
  check(
    'a chat the server no longer has is forgotten here',
    !ctx.sessionCache.has('G') && st.deleted.join() === 'G',
  );

  // The owner moves to another chat before the wait ends: the abandoned chat gets no line.
  ({ ctx, st } = bootOpener());
  st.answer = neverAnswers;
  ctx.loadSession('H');
  await nextTurn();
  ctx.openCounter++;
  st.fire();
  check('a chat left before the wait is over gets no line', st.notices.length === 0);
  check(
    'opening a chat removes the line of the one before',
    /const token = \+\+openCounter;\n\tclearOpenNotice\(\);/.test(APP),
  );

  // Retry starts a new read instead of joining the stuck one.
  const noticeSource = appFunction('showOpenNoticeLine');
  check(
    'Retry drops the hung read, then opens the chat again',
    /sessionLoads\.delete\(sessId\);[^\n]*\n\s*loadSession\(sessId\);/.test(noticeSource),
  );
  check(
    'the line speaks through i18n',
    /slow: 'app\.open_slow', stale: 'app\.open_stale', failed: 'app\.open_failed'/.test(
      noticeSource,
    ) && /window\.t\('app\.open_retry'\)/.test(noticeSource),
  );

  // Coming back to the tab after the device slept: a resync that gives up must now say so.
  const resyncSource = appFunction('syncIfDrifted');
  check(
    'the resync that gives up says the chat is stale',
    /else if \(chatId === activeSid[^\n]*\n\s*showOpenNoticeLine\(chatId, 'stale'\)/.test(resyncSource),
  );
  check(
    'the resync that finds the chat current removes the line',
    /else clearOpenNotice\(\);/.test(resyncSource),
  );
}

// ---- drawSafely: one broken message must not cut the chat short ----

function fakeElement(tag) {
  return {
    tag,
    className: '',
    dataset: {},
    children: [],
    textContent: '',
    attrs: {},
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    setAttribute(name, value) {
      this.attrs[name] = value;
    },
  };
}

function bootDrawer() {
  const area = [];
  const reported = [];
  const sandbox = {
    document: { createElement: fakeElement },
    chatArea: {
      querySelectorAll: (selector) =>
        selector === '.msg' ? area.filter((node) => /\bmsg\b/.test(node.className)) : [],
    },
    appendToChat(node) {
      area.push(node);
    },
    chuNguoiGo: (text) => String(text).replace(/^\[FILE ĐANG MỞ[^\]]*\]\n\n/, ''),
    window: {
      NaotaLoiMayKhach: {
        report(where, error) {
          reported.push(where + ':' + error.message);
        },
      },
    },
    console: { error() {} },
  };
  vm.createContext(sandbox);
  for (const name of ['reportClientError', 'drawPlainMsg', 'drawSafely']) {
    vm.runInContext(appFunction(name), sandbox);
  }
  return { ctx: sandbox, area, reported };
}

const throwing = (message) => () => {
  throw new Error(message);
};

function checkSafeDraw() {
  const assistantMessage = {
    id: 7,
    role: 'assistant',
    content: 'Bang ket qua <!-- NAOTA_VIEC: {} -->\nDong 2',
    content_sha: 'h',
    ts: 2,
  };

  let { ctx, area, reported } = bootDrawer();
  const fallbackEntry = ctx.drawSafely(throwing('render broke'), assistantMessage, 'brainX');
  check(
    'a message the renderer throws on is still drawn, as plain text',
    area.length === 1 &&
      /msg-naota/.test(area[0].className) &&
      /msg-plain/.test(area[0].className) &&
      area[0].children[0].textContent === 'Bang ket qua \nDong 2',
  );
  check(
    'its convo entry keeps the id, so reactions and reloads still work',
    fallbackEntry &&
      fallbackEntry.role === 'naota' &&
      fallbackEntry.mid === 7 &&
      fallbackEntry.sha === 'h' &&
      fallbackEntry.ts === 2000 &&
      fallbackEntry.brain === 'brainX',
  );
  check('the error reaches the Health page', reported.join() === 'chat.message:render broke');

  ({ ctx, area, reported } = bootDrawer());
  const normalEntry = ctx.drawSafely(
    () => {
      area.push({ className: 'msg msg-naota' });
      return { role: 'naota' };
    },
    assistantMessage,
    'b',
  );
  check(
    'a message that draws fine is untouched',
    area.length === 1 && normalEntry.role === 'naota' && reported.length === 0,
  );

  ({ ctx, area, reported } = bootDrawer());
  const afterBubble = ctx.drawSafely(
    () => {
      area.push({ className: 'msg msg-naota' });
      throw new Error('pin failed');
    },
    assistantMessage,
    'b',
  );
  check(
    'no second bubble when the bubble made it and only an extra after it failed',
    area.length === 1 && afterBubble === null && reported.length === 1,
  );

  ({ ctx, area } = bootDrawer());
  const userMessage = {
    id: 8,
    role: 'user',
    content: '[FILE ĐANG MỞ trong trình sửa của Naota: a.md]\n\nSua giup anh',
    ts: 3,
  };
  const userEntry = ctx.drawSafely(throwing('x'), userMessage, 'b');
  check(
    'a user message falls back without the context block the app added',
    /msg-user/.test(area[0].className) &&
      area[0].children[0].textContent === 'Sua giup anh' &&
      userEntry.text === 'Sua giup anh',
  );

  ({ ctx, area } = bootDrawer());
  check(
    'an unknown role draws nothing',
    ctx.drawSafely(throwing('x'), { role: 'tool' }, 'b') === null && area.length === 0,
  );

  check(
    'opening a chat draws each message through _safeDraw',
    /drawSafely\(\s*\(\) => drawStoredMsg\(msg, session\.brain, sessId\),\s*msg,\s*session\.brain,?\s*\)/.test(APP),
  );
  check(
    'loading older messages draws each one through _safeDraw',
    APP.includes('drawSafely(() => drawStoredMsg(msg, snap.brain, snap.sid), msg, snap.brain)'),
  );
  check(
    'the copy restored after a reload draws each message through _safeDraw',
    /chatLog\.forEach\(\(run, idx\) =>\s*drawSafely\(\s*\(\) => \{/.test(appFunction('reloadSession')),
  );
  check(
    'an error while opening a chat is reported, not only swallowed',
    /reportClientError\('chat\.open', err\)/.test(appFunction('repaintSession')),
  );
}

// ---- loi-may-khach.js, the strings and the style ----

function checkWiring() {
  const errorBox = readRepoFile('dashboard/loi-may-khach.js');
  check(
    'the error box takes errors caught on purpose',
    /api\.report = (?:function )?\(where, err\)/.test(errorBox) && /\(['"]caught['"]/.test(errorBox),
  );

  const vi = JSON.parse(readRepoFile('dashboard/i18n/vi.json'));
  const en = JSON.parse(readRepoFile('dashboard/i18n/en.json'));
  const noticeKeys = ['app.open_slow', 'app.open_stale', 'app.open_failed', 'app.open_retry'];
  check(
    "the line's strings exist in Vietnamese and English",
    noticeKeys.every((key) => vi[key] && en[key]),
  );
  check(
    'the line is readable on a phone',
    /\.msg-ghichu\.msg-open-notice \{ font-size: 16px;/.test(readRepoFile('dashboard/style.css')),
  );

  const emDash = String.fromCharCode(0x2014);
  const enDash = String.fromCharCode(0x2013);
  const changedFunctions = [
    'reportClientError',
    'drawPlainMsg',
    'drawSafely',
    'showOpenNoticeLine',
    'clearOpenNotice',
    'loadSession',
  ];
  const changedText =
    changedFunctions.map(appFunction).join('\n') +
    noticeKeys.map((key) => vi[key] + en[key]).join('');
  check(
    'no em or en dash in what changed',
    !changedText.includes(emDash) && !changedText.includes(enDash),
  );
}

(async () => {
  try {
    await checkOpenNotice();
    checkSafeDraw();
    checkWiring();
  } catch (error) {
    check('crashed: ' + ((error && error.stack) || error), false);
  }
  if (failures.length) {
    console.log('\nFAIL - test_chat_open_notice: ' + failures.length);
    process.exit(1);
  }
  console.log('\nOK - test_chat_open_notice: all pass');
})();
