/*
 * Dashboard read batching (performance stage 2).
 *
 * fetch-gop.js notes which reads each moment of the app performs (start-up, a console page, a chat
 * switch). On the next visit of that moment it sends them all at once to POST /batch, and the
 * modules then find their answers already waiting. The server half is server/read_batch.py with
 * tests/python/test_read_batch.py.
 *
 * What this file holds in place:
 * - a first visit records its reads, the next visit sends exactly those in one batch, and the
 *   modules are served from it without requests of their own;
 * - a chat switch is stored as a template, so the next chat's own id is filled in;
 * - a failed batch, a read the batch skipped and a read with custom headers all reach the server
 *   as before;
 * - a write during an in-flight batch never strands a read already waiting on it (the root cause
 *   of the report below);
 * - a batch that never answers costs at most ANSWER_WAIT_MS, after which the read goes to the
 *   server and the tab stops batching (the Partners chat box stayed locked after the update, with
 *   or without Ctrl+Shift+R);
 * - a write throws away answers still on their way, but the batch post never drops page copies;
 * - app.js opens a "chat" moment on each switch, console.js a page moment on each page draw, and
 *   fetch-gop.js the "boot" moment while loading.
 *
 *   node tests/js/test_read_batch.js
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.join(__dirname, '..', '..');
const readRepo = (rel) => fs.readFileSync(path.join(ROOT, rel), 'utf8');

const failedNames = [];
function check(name, passed, detail) {
  const extra = !passed && detail !== undefined ? '  ' + JSON.stringify(detail) : '';
  console.log(`${passed ? 'ok   ' : 'FAIL '}${name}${extra}`);
  if (!passed) failedNames.push(name);
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const ORIGIN = 'https://j.example';
// Long enough for fetch-gop to close a moment and store what it learned.
const LEARN_MS = 2700;

const jsonResponse = (body) =>
  new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  });

const delayed = (ms, makeValue) =>
  new Promise((resolve) => setTimeout(() => resolve(makeValue()), ms));

// Turn the requested paths into the server-sent event stream /batch answers with.
function batchStream(paths) {
  let body = '';
  for (const p of paths) {
    const event = { p, s: 200, t: 'application/json', b: JSON.stringify({ from: 'batch', p }) };
    body += `data: ${JSON.stringify(event)}\n\n`;
  }
  return body;
}

// Load fetch-gop.js into a sandbox whose fetch logs every request and fakes the server.
// options.batchFails: /batch answers 500. options.batchHangs: /batch never answers.
// options.leaveOut: paths the batch silently skips.
function loadFetchGop(options = {}) {
  const requests = [];
  const storage = {};
  const win = new EventTarget();

  function fakeFetch(url, init) {
    const method = (init && init.method) || 'GET';
    requests.push(`${method} ${url}`);
    if (url !== '/batch') return delayed(5, () => jsonResponse({ from: 'server', p: url }));
    if (options.batchFails) return Promise.resolve(new Response('no', { status: 500 }));
    // Stands for a read stuck on the server or a proxy sitting on the stream.
    if (options.batchHangs) return new Promise(() => {});
    const skipped = options.leaveOut || [];
    const served = JSON.parse(init.body).paths.filter((p) => !skipped.includes(p));
    return delayed(
      5,
      () =>
        new Response(batchStream(served), {
          status: 200,
          headers: { 'Content-Type': 'text/event-stream' },
        }),
    );
  }

  Object.assign(win, {
    location: { origin: ORIGIN },
    localStorage: {
      getItem: (key) => (key in storage ? storage[key] : null),
      setItem: (key, value) => {
        storage[key] = String(value);
      },
    },
    fetch: fakeFetch,
  });
  const context = vm.createContext({
    window: win,
    location: win.location,
    localStorage: win.localStorage,
    Response,
    CustomEvent,
    URL,
    Promise,
    Date,
    setTimeout,
    clearTimeout,
    TextDecoder,
    document: {},
  });
  vm.runInContext(readRepo('dashboard/fetch-gop.js'), context);
  return { win, gop: win.NaotaFetchGop, requests, storage };
}

const getJson = async (win, url, init) => (await win.fetch(url, init)).json();

// First visit of a moment: perform its reads, then wait for fetch-gop to remember them.
async function teachMoment(app, moment, paths, extra) {
  app.gop.visit(moment, extra);
  for (const url of paths) await getJson(app.win, url);
  await sleep(LEARN_MS);
}

const storedPaths = (app, moment) => JSON.parse(app.storage[`naota.batch.${moment}`] || '[]');

async function checkLearnThenBatch() {
  const app = loadFetchGop();
  check(
    "the app's start is a moment of its own",
    app.requests.length === 0 && Object.keys(app.storage).length === 0,
  );
  await teachMoment(app, 'page:tasks', ['/kanban?brain=b', '/reminders?brain=b', '/version']);
  const learned = storedPaths(app, 'page:tasks');
  check(
    'a moment remembers the reads it made (only the ones a batch may carry)',
    learned.length === 2 &&
      learned.includes('/kanban?brain=b') &&
      learned.includes('/reminders?brain=b'),
    learned,
  );

  app.requests.length = 0;
  app.gop.visit('page:tasks');
  check(
    'on the next visit they leave together in one batch',
    app.requests.length === 1 && app.requests[0] === 'POST /batch',
  );
  const kanban = await getJson(app.win, '/kanban?brain=b');
  const reminders = await getJson(app.win, '/reminders?brain=b');
  check(
    "the modules' reads are served from the batch, with no request of their own",
    kanban.from === 'batch' && reminders.from === 'batch' && app.requests.length === 1,
    app.requests,
  );
  const ownHeaders = await getJson(app.win, '/kanban?brain=b', { headers: { 'X-Own': '1' } });
  check('a read with custom headers still goes to the server', ownHeaders.from === 'server');
}

async function checkChatTemplate() {
  const app = loadFetchGop();
  await teachMoment(
    app,
    'chat',
    ['/sessions/aaaaaa111111/meta', '/background?brain=b&chat_id=web%3Aaaaaaa111111'],
    { sid: 'aaaaaa111111' },
  );
  const template = storedPaths(app, 'chat');
  check(
    'a chat switch is learned with the chat id left as a slot',
    template.includes('/sessions/{sid}/meta') &&
      template.includes('/background?brain=b&chat_id=web%3A{sid}'),
    template,
  );
  app.requests.length = 0;
  app.gop.visit('chat', { sid: 'bbbbbb222222' });
  await sleep(10);
  const meta = await getJson(app.win, '/sessions/bbbbbb222222/meta');
  check(
    'the next switch batches the reads of the NEW chat',
    meta.from === 'batch' && meta.p === '/sessions/bbbbbb222222/meta' && app.requests.length === 1,
  );
}

async function checkFallbacks() {
  const failing = loadFetchGop({ batchFails: true });
  await teachMoment(failing, 'page:x', ['/skills?brain=b', '/plugins?brain=b']);
  failing.requests.length = 0;
  failing.gop.visit('page:x');
  const plugins = await getJson(failing.win, '/plugins?brain=b');
  check(
    'a failed batch: the read goes to the server',
    plugins.from === 'server' && failing.requests.length === 2,
  );

  const partial = loadFetchGop({ leaveOut: ['/teams?brain=b'] });
  await teachMoment(partial, 'page:y', ['/teams?brain=b', '/kanban?brain=b']);
  partial.requests.length = 0;
  partial.gop.visit('page:y');
  const teams = await getJson(partial.win, '/teams?brain=b');
  check('a read the batch skipped goes to the server', teams.from === 'server');

  const writer = loadFetchGop();
  await teachMoment(writer, 'page:z', ['/kanban?brain=b', '/reminders?brain=b']);
  writer.gop.visit('page:z');
  await writer.win.fetch('/kanban/move', { method: 'POST', body: 'x' });
  const afterWrite = await getJson(writer.win, '/kanban?brain=b');
  check(
    'a write throws away answers on their way: the next read asks the server',
    afterWrite.from === 'server',
  );
}

// The actual cause of the report: clicking a partner reads that chat's messages from the batch
// and posts /seen at the same instant. The write used to replace `pending`, so the batch answers
// were looked up in a fresh table, matched nobody, and the read already waiting never resolved,
// which left the chat box locked.
async function checkWriteDuringBatch() {
  const app = loadFetchGop();
  await teachMoment(
    app,
    'chat',
    ['/sessions/ffffff666666?limit=30&tools=0', '/sessions/ffffff666666/meta'],
    { sid: 'ffffff666666' },
  );
  app.gop.visit('chat', { sid: 'gggggg777777' });
  const startedAt = Date.now();
  // This read starts waiting on the batch, then a write lands while the batch is still in flight.
  const waiting = getJson(app.win, '/sessions/gggggg777777?limit=30&tools=0');
  await app.win.fetch('/seen', { method: 'POST', body: '{}' });
  const messages = await waiting;
  const elapsed = Date.now() - startedAt;
  check(
    'a write during an in-flight batch: the read already waiting still gets its batched answer at once',
    messages.from === 'batch' &&
      messages.p === '/sessions/gggggg777777?limit=30&tools=0' &&
      elapsed < 1000,
    { from: messages.from, took: elapsed },
  );
  check('and batching stays on', app.gop.batchOff() === false);
  const lateMeta = await getJson(app.win, '/sessions/gggggg777777/meta');
  check('a read started after the write still asks the server', lateMeta.from === 'server');
}

async function checkHangingBatch() {
  const app = loadFetchGop({ batchHangs: true });
  await teachMoment(
    app,
    'chat',
    ['/sessions/cccccc333333?limit=30&tools=0', '/sessions/cccccc333333/meta'],
    { sid: 'cccccc333333' },
  );
  app.gop.visit('chat', { sid: 'dddddd444444' });
  check(
    'the next switch sends a batch (one that will never answer)',
    app.requests.includes('POST /batch'),
    app.requests,
  );
  const limit = app.gop.ANSWER_WAIT_MS;
  const startedAt = Date.now();
  const messages = await getJson(app.win, '/sessions/dddddd444444?limit=30&tools=0');
  const elapsed = Date.now() - startedAt;
  check(
    'a batch that never answers: the read reaches the server after ANSWER_WAIT_MS, not never',
    messages.from === 'server' && elapsed >= limit - 50 && elapsed < limit + 1500,
    elapsed,
  );
  check('the wait is a few seconds at most', limit > 0 && limit <= 5000);
  check('from then on the tab stops batching', app.gop.batchOff() === true);

  app.requests.length = 0;
  app.gop.visit('chat', { sid: 'eeeeee555555' });
  const nextStart = Date.now();
  const nextMeta = await getJson(app.win, '/sessions/eeeeee555555/meta');
  check(
    'the following switch sends no batch and reads straight from the server',
    !app.requests.includes('POST /batch') &&
      nextMeta.from === 'server' &&
      Date.now() - nextStart < 500,
    app.requests,
  );

  const failing = loadFetchGop({ batchFails: true });
  await teachMoment(failing, 'page:q', ['/skills?brain=b', '/plugins?brain=b']);
  failing.gop.visit('page:q');
  await getJson(failing.win, '/plugins?brain=b');
  check('a failed batch also turns batching off for the tab', failing.gop.batchOff() === true);
}

function checkWiring() {
  const gopSource = readRepo('dashboard/fetch-gop.js');
  check(
    'the batch post itself never drops the page copies',
    /NO_CHANGE_POSTS =\s*[^\n]*\|batch\)/.test(gopSource) && /realFetch\('\/batch'/.test(gopSource),
  );
  check(
    'fetch-gop opens the boot moment while it loads',
    /api\.visit\('boot'\);\s*\n\}\)\(\);\s*$/.test(gopSource),
  );
  check('every page draw is a moment', /api\.visit\('page:' \+ page\);/.test(gopSource));
  check(
    'every chat switch is a moment',
    /window\.NaotaFetchGop\.visit\('chat', \{ sid: sessId \}\)/.test(readRepo('dashboard/app.js')),
  );
  const longDashes = [String.fromCharCode(0x2014), String.fromCharCode(0x2013)];
  for (const rel of ['dashboard/fetch-gop.js', 'tests/js/test_read_batch.js']) {
    const text = readRepo(rel);
    check(
      `${rel} has no long dash`,
      longDashes.every((dash) => text.indexOf(dash) < 0),
    );
  }
}

// A read stranded for good leaves no timer pending, so node would quietly exit 0 halfway through.
// Treat that early exit as a failure.
let reachedEnd = false;
process.on('exit', () => {
  if (reachedEnd) return;
  console.log('FAIL - test_read_batch ended before all checks ran (a read never got its answer)');
  process.exitCode = 1;
});

(async () => {
  try {
    await checkLearnThenBatch();
    await checkChatTemplate();
    await checkFallbacks();
    await checkWriteDuringBatch();
    await checkHangingBatch();
    checkWiring();
  } catch (err) {
    console.log('FAIL crashed: ' + ((err && err.stack) || err));
    process.exit(1);
  }
  if (failedNames.length) {
    console.log('\nFAIL - test_read_batch: ' + failedNames.length);
    process.exit(1);
  }
  reachedEnd = true;
  console.log('\nOK - test_read_batch: all pass');
})();
