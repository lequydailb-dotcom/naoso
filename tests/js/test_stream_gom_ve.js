// Streaming pieces are batched: the whole answer is no longer re-rendered for every piece.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const appSource = fs.readFileSync('dashboard/app.js', 'utf8');

const helpersStart = appSource.indexOf('const streamPaintDelay');
const cancelAt = appSource.indexOf('function cancelStreamPaint');
assert.ok(helpersStart > 0 && cancelAt > helpersStart, 'helpers present');
const helperSource = appSource.slice(helpersStart, appSource.indexOf('\n}\n', cancelAt) + 3);

// Fake clock and timer queue, reset before every case.
let clock = 0;
let queuedTimers = [];
let renderCount = 0;
let scrollCount = 0;

const sandbox = {
  Date: { now: () => clock },
  setTimeout: (callback, delay) => {
    queuedTimers.push({ callback, dueAt: clock + delay });
    return queuedTimers.length;
  },
  clearTimeout: (timerId) => {
    const timer = queuedTimers[timerId - 1];
    if (timer) timer.callback = null;
  },
  markdownToHtml: (markdown) => {
    renderCount++;
    return markdown;
  },
  stickToBottom: () => {
    scrollCount++;
  },
};
vm.createContext(sandbox);
// `const` would stay local to the script, so turn the first one into `var` and export both
// helpers onto the sandbox.
vm.runInContext(
  helperSource.replace(/^const /m, 'var ') +
    '\nthis.henVeStream=scheduleStreamPaint;this.huyVeStream=cancelStreamPaint;',
  sandbox,
);

// Moves the clock to `until`, firing every pending timer that falls due on the way.
function advanceTo(until) {
  for (const timer of queuedTimers) {
    if (!timer.callback || timer.dueAt > until) continue;
    const callback = timer.callback;
    timer.callback = null;
    clock = timer.dueAt;
    callback();
  }
  clock = until;
}

function attachedBubble() {
  const body = { innerHTML: '' };
  return { isConnected: true, dataset: {}, querySelector: () => body, body };
}

let failureCount = 0;
function test(description, body) {
  clock = 1000;
  queuedTimers = [];
  renderCount = 0;
  scrollCount = 0;
  try {
    body();
    console.log('ok', description);
  } catch (err) {
    failureCount++;
    console.error('FAIL', description, err.message);
  }
}

test('2,700 pieces over about 10 seconds render a few dozen times, not once per piece', () => {
  const turn = { text: '', bubble: attachedBubble() };
  for (let piece = 0; piece < 2700; piece++) {
    turn.text += 'abc';
    sandbox.henVeStream(turn);
    advanceTo(clock + 4);
  }
  advanceTo(clock + 1000);
  assert.ok(renderCount < 200, 'renders ' + renderCount);
  assert.equal(turn.bubble.body.innerHTML, turn.text, 'last render holds the whole text');
  assert.equal(renderCount, scrollCount);
});

test('the first piece is drawn at once, without waiting', () => {
  const turn = { text: 'Chao', bubble: attachedBubble() };
  sandbox.henVeStream(turn);
  assert.equal(renderCount, 1);
  assert.equal(turn.bubble.body.innerHTML, 'Chao');
});

test('cancelling before the turn finalizes stops a queued render from overwriting the final text', () => {
  const turn = { text: 'a', bubble: attachedBubble() };
  sandbox.henVeStream(turn); // drawn immediately
  turn.text += 'b';
  sandbox.henVeStream(turn); // queued for later
  sandbox.huyVeStream(turn);
  turn.bubble.body.innerHTML = 'BAN CUOI';
  advanceTo(clock + 1000);
  assert.equal(turn.bubble.body.innerHTML, 'BAN CUOI');
  assert.equal(renderCount, 1);
});

test('a bubble that has left the page does not scroll', () => {
  const turn = { text: 'x', bubble: attachedBubble() };
  turn.bubble.isConnected = false;
  sandbox.henVeStream(turn);
  assert.equal(renderCount, 1);
  assert.equal(scrollCount, 0);
});

test('the stream branch and the finalize step call the batching helpers', () => {
  const streamAt = appSource.indexOf("pkt.type === 'stream'");
  const responseAt = appSource.indexOf("pkt.type === 'response'", streamAt);
  const streamBranch = appSource.slice(streamAt, responseAt);
  assert.ok(streamBranch.includes('scheduleStreamPaint(run)'));
  assert.ok(
    !streamBranch.includes('markdownToHtml(run.text'),
    'stream branch must not rebuild the whole answer per piece',
  );
  const finalizeAt = appSource.indexOf('const answerText = askStripped', responseAt);
  assert.ok(appSource.slice(responseAt, finalizeAt).includes('cancelStreamPaint(run)'));
});

if (failureCount) process.exit(1);
