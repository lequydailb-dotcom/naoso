/*
 * Clicking a chat-history search result opens that chat at the matching message.
 *
 *   node tests/js/test_chat_search_jump.js
 *
 * The click used to open the chat at its newest message, leaving the match pages above in a long
 * chat. This file holds three things in place:
 *   - the history list passes the hit (time and snippet) to chat-search-jump.js, loaded on demand;
 *   - app.js stamps every stored message it draws with its time, and lets a jump cancel the
 *     open's pin to the bottom (otherwise a late animation frame dragged the view back down);
 *   - the jump pulls older pages until the hit is drawn, lands on the right message, marks the
 *     word through quote-jump.js when it is present and flashes the message when it is not.
 */
const fs = require('fs');
const path = require('path');
const ROOT = path.join(__dirname, '..', '..');
const readRepo = (rel) => fs.readFileSync(path.join(ROOT, rel), 'utf8');

const failedNames = [];
function check(name, passed, detail) {
  const extra = passed || detail === undefined ? '' : `  -> ${JSON.stringify(detail)}`;
  console.log(`${passed ? 'ok   ' : 'FAIL '}${name}${extra}`);
  if (!passed) failedNames.push(name);
}

// Full text of `function <name>(...) {...}` inside `code`, found by counting braces.
function functionText(code, name) {
  const start = code.indexOf(`function ${name}(`);
  if (start < 0) return '';
  let depth = 0;
  for (let pos = code.indexOf('{', start); pos < code.length; pos++) {
    const ch = code[pos];
    if (ch === '{') depth += 1;
    if (ch === '}') {
      depth -= 1;
      if (depth === 0) return code.slice(start, pos + 1);
    }
  }
  return '';
}

const APP = readRepo('dashboard/app.js');
const SESSIONS_UI = readRepo('dashboard/sessions-ui.js');
const INDEX_HTML = readRepo('dashboard/index.html');

function checkHistoryList() {
  const searchBlock = SESSIONS_UI.slice(
    SESSIONS_UI.indexOf('function searchRowHtml(hit)'),
    SESSIONS_UI.indexOf('async function deleteChat('),
  );
  check(
    'a search result opens the chat through chat-search-jump.js, with the hit and the query',
    /NaotaNapCham/.test(searchBlock) &&
      /lazy\.goi\('chatjump', \(\) =>\s*window\.NaotaChatJump \? window\.NaotaChatJump\.openAt\(chat\.id, hit, query\) : openChat\(chat\.id\),\s*\)/.test(
        searchBlock,
      ) &&
      searchBlock.includes('() => openSearchHit(chat, hit, query)'),
    searchBlock.slice(-900),
  );
  check(
    '...and still opens the chat plainly when the hit has no time or the loader is missing',
    /if \(!lazy \|\| !hit\.ts\) return openChat\(chat\.id\);/.test(searchBlock),
  );
  const lazyMatch = INDEX_HTML.match(
    /<script id="naota-lazy" type="application\/json">([\s\S]*?)<\/script>/,
  );
  const lazyGroups = JSON.parse((lazyMatch || [])[1] || '{}');
  const jumpGroup = lazyGroups.chatjump || [];
  check(
    'chat-search-jump.js loads on demand (lazy group chatjump), not at start-up',
    jumpGroup.some((url) => /^\/static\/chat-search-jump\.js\?v=/.test(url)) &&
      !/<script[^>]+chat-search-jump\.js/.test(INDEX_HTML),
    lazyGroups.chatjump,
  );
}

function checkStoredTimes() {
  const drawStored = functionText(APP, 'drawStoredMsg');
  check(
    'each stored user and assistant message drawn carries its time',
    /appendUserMessage\([^\n]*\);\n\s*addTimestamp\(elm, msg\);/.test(drawStored) &&
      /addAssistantMessage\([^\n]*\);\n\s*addTimestamp\(elm, msg\);/.test(drawStored),
  );

  const stampTs = new Function(`${functionText(APP, 'addTimestamp')}; return addTimestamp;`)();
  const stamped = { dataset: {} };
  stampTs(stamped, { ts: 1765432100.123456 });
  check(
    "addTimestamp writes the server's epoch seconds as they are",
    stamped.dataset.ts === '1765432100.123456',
    stamped.dataset,
  );
  const untimed = { dataset: {} };
  stampTs(untimed, { ts: 0 });
  stampTs(null, { ts: 5 });
  check('...and nothing for a message without a time', !('ts' in untimed.dataset));

  check(
    'NaotaSessions exposes older() and hold() for the jump',
    /older: fetchOlderPage,\s*hold: \(\) => \{\s*pinStopAt = openCounter;\s*scrollCtl\.setStuck\(false\);\s*\}/.test(
      APP,
    ),
  );
  check(
    'a tapped quote loads older pages through the same function',
    /loadOlder: fetchOlderPage,/.test(APP),
  );
}

// Run pinBottom from app.js against a queue of fake animation frames.
function makePinHarness(openTicket) {
  const queuedFrames = [];
  let scrollCount = 0;
  const shared = { seq: openTicket };
  const pinStopDecl = (APP.match(/let pinStopAt = [^;]+;/) || ['let pinStopAt = 0;'])[0];
  const body =
    `let openCounter = env.seq; ${pinStopDecl} env.stop = (t) => { pinStopAt = t; };\n` +
    `${functionText(APP, 'pinBottom')}\nreturn pinBottom;`;
  const fakeChatArea = { addEventListener() {}, removeEventListener() {} };
  const pinBottom = new Function('env', 'chatArea', 'stickToBottom', 'requestAnimationFrame', body)(
    shared,
    fakeChatArea,
    () => {
      scrollCount += 1;
    },
    (frame) => queuedFrames.push(frame),
  );
  return {
    shared,
    pinBottom,
    queuedFrames,
    scrollCount: () => scrollCount,
    runFrame() {
      const frame = queuedFrames.shift();
      if (frame) frame();
    },
  };
}

function checkBottomPin() {
  const pin = makePinHarness(3);
  pin.pinBottom(3, 60000);
  pin.runFrame();
  check(
    'an open still pins the view to the bottom',
    pin.scrollCount() === 1 && pin.queuedFrames.length === 1,
  );
  pin.shared.stop(3);
  pin.runFrame();
  check(
    "a jump to a search hit stops that open's pin: no later frame pulls the view down",
    pin.scrollCount() === 1 && pin.queuedFrames.length === 0,
  );
  const startupPin = makePinHarness(0);
  startupPin.pinBottom(0, 60000);
  startupPin.runFrame();
  check(
    'the pin of the chat restored at start-up (ticket 0) is not stopped by default',
    startupPin.scrollCount() === 1 && startupPin.queuedFrames.length === 1,
  );
}

const Jump = require('../../dashboard/chat-search-jump.js');

function checkPureHelpers() {
  check(
    'termOf: the first word the server marked',
    Jump.termOf('… nói về >>>bánh<<< mì và >>>bánh<<< bao', 'banh') === 'bánh',
  );
  check(
    'termOf: the query when the snippet has no marks (LIKE search)',
    Jump.termOf('plain text', ' giá vàng ') === 'giá vàng',
  );
  const pickCases = [
    ['pick: the message at that time', [10, 20, 30], 20, 1],
    [
      'pick: a hit between two drawn messages (a tool step) lands on the one before',
      [10, 20, 30],
      25,
      1,
    ],
    ['pick: a hit older than everything drawn lands on the first', [10, 20, 30], 5, 0],
    ['pick: a time rounded to the millisecond still matches', ['10', '20.1234', '30'], 20.12345, 1],
  ];
  for (const [label, times, target, expected] of pickCases) {
    check(label, Jump.pick(times, target) === expected);
  }
  const sameMillisecond = [10, 20.0001, 20.0003, 30];
  check(
    'pick: two messages saved in the same millisecond, the exact one wins',
    Jump.pick(sameMillisecond, 20.0001) === 1 && Jump.pick(sameMillisecond, 20.0003) === 2,
  );
  check('pick: nothing drawn', Jump.pick([], 5) === -1);
}

// A fake drawn message: tracks its classes and how often it was scrolled into view.
function makeMessage(index) {
  const classes = new Set();
  return {
    i: index,
    dataset: { ts: String(1000 + index) },
    scrolled: 0,
    classList: {
      add: (name) => classes.add(name),
      remove: (name) => classes.delete(name),
      contains: (name) => classes.has(name),
    },
    get offsetWidth() {
      return 1;
    },
    querySelector: () => null,
    scrollIntoView() {
      this.scrolled += 1;
    },
  };
}

// A chat of 120 messages stamped 1000 + i. Opening draws the last 30; each older page adds 30.
// options.switchAway: another chat becomes current during the first older page.
// options.quoteJump: the NaotaQuoteJump stand-in, if any.
function installChat(options = {}) {
  const messages = Array.from({ length: 120 }, (_, index) => makeMessage(index));
  let firstDrawn = 120;
  let currentId = null;
  const log = { opened: [], holds: 0, older: 0 };
  const chatArea = {
    querySelectorAll: (selector) =>
      selector === '.msg[data-ts]' ? messages.slice(firstDrawn) : [],
  };
  global.document = { getElementById: (id) => (id === 'chatArea' ? chatArea : null) };
  global.window = {
    NaotaSessions: {
      open: async (id) => {
        log.opened.push(id);
        currentId = id;
        firstDrawn = 90;
      },
      current: () => currentId,
      hold: () => {
        log.holds += 1;
      },
      older: async () => {
        log.older += 1;
        if (options.switchAway && log.older === 1) currentId = 'other';
        if (firstDrawn === 0) return false;
        firstDrawn = Math.max(0, firstDrawn - 30);
        return true;
      },
    },
    NaotaQuoteJump: options.quoteJump,
  };
  return { messages, log };
}

const isFlashed = (message) => message.classList.contains('quote-flash');
const untouched = (messages) => messages.every((message) => !message.scrolled);

async function checkJumpWithoutQuote() {
  let chat = installChat();
  const landed = await Jump.openAt('s1', { ts: 1005, snippet: 'x' }, 'x');
  check(
    'openAt opens the chat, then stops its pin to the bottom',
    landed && chat.log.opened[0] === 's1' && chat.log.holds >= 1,
    chat.log,
  );
  check(
    '...loads older pages until the hit is drawn (3 pages back), no more',
    chat.log.older === 3,
    chat.log,
  );
  check(
    '...and lands on the message that matched (no quote-jump here: scrolled and flashed)',
    chat.messages[5].scrolled === 1 && isFlashed(chat.messages[5]),
  );

  chat = installChat();
  await Jump.openAt('s1', { ts: 1100.5 }, 'q');
  check(
    'a hit already on screen loads nothing and lands on the message before a tool step',
    chat.log.older === 0 && chat.messages[100].scrolled === 1,
    chat.log,
  );

  chat = installChat({ switchAway: true });
  const result = await Jump.openAt('s1', { ts: 1002 }, 'q');
  check(
    'another chat opened while pages load: nothing is scrolled',
    !result && untouched(chat.messages),
  );

  chat = installChat();
  await Jump.openAt('s1', {}, 'q');
  check(
    'a hit without a time just opens the chat',
    chat.log.opened[0] === 's1' && chat.log.older === 0 && untouched(chat.messages),
  );
}

// With quote-jump present the word is marked inside the matched message (tried first), no flash.
async function checkJumpWithQuote() {
  const seen = {};
  const quoteJump = {
    fold: (text) => String(text).toLowerCase(),
    visible: (text) => text,
    locate: (candidates, needle) => {
      seen.cands = candidates.map((candidate) => candidate.i);
      seen.needle = needle;
      return { el: candidates[0] };
    },
    go: async (request) => {
      seen.go = request;
      return true;
    },
  };
  let chat = installChat({ quoteJump });
  await Jump.openAt('s1', { ts: 1100, snippet: '… có >>>Bánh<<< mì' }, 'banh');
  check(
    "the matched word is handed to quote-jump.js, the hit's message searched first",
    seen.needle === 'bánh' &&
      seen.cands[0] === 100 &&
      seen.cands.length === 3 &&
      seen.go &&
      seen.go.quote === 'Bánh',
    seen,
  );
  const hit = chat.messages[100];
  check('...which marks it instead of a flash', !hit.scrolled && !isFlashed(hit));

  const wordMissing = {
    ...quoteJump,
    locate: () => null,
    go: async () => {
      seen.goMissing = true;
      return false;
    },
  };
  chat = installChat({ quoteJump: wordMissing });
  await Jump.openAt('s1', { ts: 1100, snippet: '>>>bánhmì<<<' }, 'banh');
  const flashedHit = chat.messages[100];
  check(
    'word not in the message: no quote-jump "not found" note, the message is flashed',
    !seen.goMissing && flashedHit.scrolled === 1 && isFlashed(flashedHit),
  );
}

checkHistoryList();
checkStoredTimes();
checkBottomPin();
checkPureHelpers();

(async () => {
  await checkJumpWithoutQuote();
  await checkJumpWithQuote();
  const summary = failedNames.length
    ? `\nFAILED (${failedNames.length}): ${failedNames.join(' | ')}`
    : '\nALL PASS';
  console.log(summary);
  process.exit(failedNames.length ? 1 : 0);
})().catch((err) => {
  console.log('FAIL threw: ' + (err && err.stack));
  process.exit(1);
});
