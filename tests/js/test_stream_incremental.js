// Streaming answers draw each finished block a single time; only the block still being typed is
// drawn again (change of 2026-11-10).
//   node tests/js/test_stream_incremental.js
//
// The old flush parsed the entire answer and swapped the entire bubble, so the browser laid out
// all of the text on every tick (20,000 characters on a throttled phone gave 43 long tasks).
// Here the real stream helpers from app.js run with the real splitter from chat-render.js on a
// tiny fake DOM. Three promises are pinned: settled text goes through the renderer once, the
// bubble always ends up holding the whole answer in order, and a bubble redrawn by someone else
// is rebuilt from scratch rather than mixing two states.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { streamCut, mdToHtml } = require('../../dashboard/chat-render.js');
const source = fs.readFileSync('dashboard/app.js', 'utf8');

// The helper block runs from the throttle delay down to the closing brace of the cancel function.
function streamHelpersSource() {
  const from = source.indexOf('const streamPaintDelay');
  const lastFn = source.indexOf('function cancelStreamPaint');
  assert.ok(from >= 0 && lastFn > from, 'app.js still has the stream helpers');
  return source.slice(from, source.indexOf('\n}\n', lastFn) + 3);
}

// ---------- fake DOM: the helpers only need ordered children under a parent ----------

const partsOf = (node) => (node.kind === 'fragment' ? node.parts : [node]);

function makeNode(kind, text) {
  return {
    kind,
    text,
    parentNode: null,
    get nextSibling() {
      const parent = this.parentNode;
      if (!parent) return null;
      return parent.children[parent.children.indexOf(this) + 1] || null;
    },
  };
}

function makeContainer() {
  const box = {
    children: [],
    _ntStream: undefined,
    appendChild(node) {
      for (const part of partsOf(node)) {
        part.parentNode = box;
        box.children.push(part);
      }
      return node;
    },
    insertBefore(node, ref) {
      const parts = partsOf(node);
      parts.forEach((part) => {
        part.parentNode = box;
      });
      box.children.splice(box.children.indexOf(ref), 0, ...parts);
      return node;
    },
    removeChild(node) {
      box.children.splice(box.children.indexOf(node), 1);
      node.parentNode = null;
      return node;
    },
    set textContent(_ignored) {
      box.children.forEach((child) => {
        child.parentNode = null;
      });
      box.children = [];
    },
    get html() {
      let joined = '';
      for (const child of box.children) if (child.kind === 'html') joined += child.text;
      return joined;
    },
  };
  return box;
}

function makeBubble() {
  const inner = makeContainer();
  return { isConnected: true, dataset: {}, querySelector: () => inner, inner };
}

// Index of the tail marker comment, and the text of everything placed before it.
const markerIndex = (box) => box.children.findIndex((child) => child.kind === 'comment');
const settledText = (box) =>
  box.children
    .slice(0, markerIndex(box))
    .map((child) => child.text)
    .join('');

// ---------- sandbox: a fake clock, a recording renderer and a scroll counter ----------

const state = { now: 0, timers: [], rendered: [], scrolls: 0 };

const sandbox = {
  Date: { now: () => state.now },
  setTimeout(fn, ms) {
    state.timers.push({ fn, at: state.now + ms });
    return state.timers.length;
  },
  clearTimeout(id) {
    const timer = state.timers[id - 1];
    if (timer) timer.fn = null;
  },
  // Identity renderer, so the bubble ends up holding the markdown source itself.
  markdownToHtml(text) {
    state.rendered.push(text);
    return text;
  },
  stickToBottom() {
    state.scrolls += 1;
  },
  window: { NaotaStreamCut: streamCut },
  document: {
    body: {},
    createComment: (text) => makeNode('comment', text),
    createRange: () => ({
      selectNodeContents() {},
      createContextualFragment: (html) => ({ kind: 'fragment', parts: [makeNode('html', html)] }),
    }),
  },
};
vm.createContext(sandbox);
vm.runInContext(
  streamHelpersSource().replace(/^const /m, 'var ') +
    '\nthis.scheduleStreamPaint=scheduleStreamPaint;this.cancelStreamPaint=cancelStreamPaint;' +
    'this.paintStreamNow=paintStreamNow;',
  sandbox,
);
const flushNow = (turn) => sandbox.paintStreamNow(turn);

// Fire every pending timer due by `until`, then move the clock there.
function advanceTo(until) {
  for (const timer of state.timers) {
    if (!timer.fn || timer.at > until) continue;
    const fn = timer.fn;
    timer.fn = null;
    state.now = timer.at;
    fn();
  }
  state.now = until;
}

let failureCount = 0;
function test(name, body) {
  Object.assign(state, { now: 1000, timers: [], rendered: [], scrolls: 0 });
  try {
    body();
    console.log('ok', name);
  } catch (err) {
    failureCount += 1;
    console.error('FAIL', name, err.message);
  }
}

// A long answer: 60 sections of heading, paragraph and list, with a code block every fourth one.
function sectionText(n) {
  const prose =
    `### Section ${n}\n\nRevenue this week reached ${120 + n} million, up ${(n % 9) + 1}% on last week.\n\n` +
    `- item one ${n}\n- item two\n\nClosing line ${n}.\n\n`;
  const code =
    n % 4 === 0 ? '```python\ndef f' + n + '(x):\n\n    return x + ' + n + '\n```\n\n' : '';
  return prose + code;
}
const FULL = Array.from({ length: 60 }, (_, i) => sectionText(i + 1)).join('');

test('a long answer: settled text is rendered once, the bubble holds the whole answer', () => {
  const turn = { text: '', bubble: makeBubble() };
  for (let offset = 0; offset < FULL.length; offset += 20) {
    turn.text += FULL.slice(offset, offset + 20);
    sandbox.scheduleStreamPaint(turn);
    advanceTo(state.now + 16);
  }
  advanceTo(state.now + 1000);
  const box = turn.bubble.inner;
  assert.equal(box.html, FULL, 'the bubble holds the full answer, in order');

  const renderedChars = state.rendered.reduce((sum, piece) => sum + piece.length, 0);
  // Redrawing everything each time would cost about flushes * FULL.length / 2 characters. Now a
  // character is drawn once when it settles, plus a few times while it sits in the growing block.
  const flushes = state.scrolls;
  assert.ok(flushes > 20, 'flushes ' + flushes);
  assert.ok(
    renderedChars < FULL.length * 12,
    `rendered ${renderedChars} chars for a ${FULL.length} char answer over ${flushes} flushes`,
  );
  assert.ok(
    renderedChars < (flushes * FULL.length) / 2 / 4,
    'at least four times cheaper than redrawing everything on every flush',
  );
  const markers = box.children.filter((child) => child.kind === 'comment');
  assert.equal(markers.length, 1, 'exactly one tail marker');
  assert.ok(box.children.indexOf(markers[0]) > 10, 'settled blocks come before the marker');
});

test('nodes of settled blocks are the same objects flush after flush', () => {
  const turn = { text: 'One.\n\nTwo.\n\nThree is still being ', bubble: makeBubble() };
  const box = turn.bubble.inner;
  flushNow(turn);
  const marker = markerIndex(box);
  const settledNodes = box.children.filter(
    (child, index) => child.kind === 'html' && index < marker,
  );
  assert.ok(settledNodes.length >= 1, 'something settled');
  turn.text += 'written.\n\nFour.\n\nFive';
  flushNow(turn);
  for (const node of settledNodes)
    assert.equal(node.parentNode, box, 'a settled node was swapped out');
  assert.equal(box.html, turn.text);
});

test('one flush redraws only the growing block', () => {
  const turn = { text: 'Alpha.\n\nBeta.\n\nGam', bubble: makeBubble() };
  flushNow(turn);
  state.rendered = [];
  turn.text += 'ma';
  flushNow(turn);
  // "Beta." is whole yet still in the tail: a block only settles once a complete plain line comes
  // after it, because the line being typed might still turn out to continue it.
  assert.deepEqual(
    state.rendered,
    ['Beta.\n\nGamma'],
    'only the tail reached the renderer, "Alpha." did not',
  );
});

test('a code block and a list stay in the growing part until plain text follows', () => {
  const turn = { text: 'Intro.\n\n```js\nlet a = 1;\n\nlet b = 2;\n', bubble: makeBubble() };
  const box = turn.bubble.inner;
  flushNow(turn);
  assert.equal(settledText(box), '', 'nothing settles inside an open fence');
  turn.text += '```\n\n1. one\n\n2. two\n\n';
  flushNow(turn);
  assert.equal(settledText(box), '', 'nor inside a list');
  turn.text += 'Plain again.\n\nAnd more.\n';
  flushNow(turn);
  assert.ok(settledText(box).endsWith('Plain again.\n\n'));
  assert.equal(box.html, turn.text);
});

test('a bubble somebody else redrew starts over', () => {
  const turn = { text: 'A.\n\nB.\n\nC', bubble: makeBubble() };
  const box = turn.bubble.inner;
  flushNow(turn);
  // Someone else draws into the bubble, for example the final render or a session redraw.
  box.textContent = '';
  box.appendChild(makeNode('html', 'SOMETHING ELSE'));
  turn.text += 'D';
  flushNow(turn);
  assert.equal(box.html, turn.text, 'nothing left from the other draw and no block lost');
});

test('text that is no longer the settled text plus more starts over', () => {
  const turn = { text: 'A.\n\nB.\n\nC.\n\nD', bubble: makeBubble() };
  const box = turn.bubble.inner;
  flushNow(turn);
  turn.text = 'Different answer.\n\nSecond.\n\nThird'; // a new turn reuses the same bubble
  flushNow(turn);
  assert.equal(box.html, turn.text);
  turn.text = 'Dif'; // now shorter than what had settled
  flushNow(turn);
  assert.equal(box.html, 'Dif');
});

test('without the splitter the whole bubble is rendered as before', () => {
  const savedSplitter = sandbox.window.NaotaStreamCut;
  sandbox.window.NaotaStreamCut = undefined;
  const plainInner = { innerHTML: '' };
  flushNow({
    text: 'x\n\ny\n\nz',
    bubble: { isConnected: true, dataset: {}, querySelector: () => plainInner },
  });
  sandbox.window.NaotaStreamCut = savedSplitter;
  assert.equal(plainInner.innerHTML, 'x\n\ny\n\nz');
});

// ---------- the splitter on its own ----------

test('streamCut: only complete plain blocks, never inside a fence, a list, a table, a comment or frontmatter', () => {
  const head = (text) => text.slice(0, streamCut(text, 0));
  assert.equal(head('a\n\nb\n\nc'), 'a\n\n', 'the last line is still being typed');
  assert.equal(head('a\n\nb\n\nc\n'), 'a\n\nb\n\n');
  assert.equal(head('1. a\n\n2. b\n\n3. c\n'), '', 'a loose numbered list counts as one block');
  assert.equal(head('- a\n\n- b\n\ntext\n\nmore\n'), '- a\n\n- b\n\ntext\n\n');
  assert.equal(head('```js\na\n\nb\n```\n\nx\n\ny\n'), '```js\na\n\nb\n```\n\nx\n\n');
  assert.equal(
    head('a\n\n```\nopen\n\nstill open\n\nplain looking\n'),
    '',
    'nothing settles after an open fence',
  );
  assert.equal(head('a\n\n| x |\n|---|\n| 1 |\n\nb\n\nc\n'), 'a\n\n| x |\n|---|\n| 1 |\n\nb\n\n');
  assert.equal(
    head('a\n\n<!-- NAOTA_ASK: {\n\n"q": 1} -->\n\nb\n\nc\n'),
    'a\n\n<!-- NAOTA_ASK: {\n\n"q": 1} -->\n\nb\n\n',
  );
  assert.equal(
    head('a\n\n<!-- open\n\nb\n\nc\n'),
    '',
    'an unclosed hidden block holds back everything after it',
  );
  assert.equal(head('---\nt: 1\n'), '', 'unclosed frontmatter');
  assert.equal(head('---\nt: 1\n---\n\na\n\nb\n\nc\n'), '---\nt: 1\n---\n\na\n\nb\n\n');
  assert.equal(
    head('a\n\n---\n\nb\n'),
    '',
    'never next to a rule line, since it could be read as frontmatter',
  );
  assert.equal(streamCut('a\n\nb\n\nc\n\nd\n', 3), 9, 'resumes from an earlier cut');
  assert.equal(streamCut('', 0), 0);
  assert.equal(streamCut(null, 0), 0);
});

// Feed FULL in growing prefixes, render each settled piece, then render the leftover tail.
function renderInPieces(step) {
  let consumed = 0;
  let html = '';
  for (let upTo = step; ; upTo += step) {
    const visible = FULL.slice(0, Math.min(upTo, FULL.length));
    const cut = streamCut(visible, consumed);
    if (cut > consumed) {
      html += mdToHtml(visible.slice(consumed, cut));
      consumed = cut;
    }
    if (upTo >= FULL.length) return html + mdToHtml(visible.slice(consumed));
  }
}

test('rendering the pieces gives the same HTML as rendering the whole answer', () => {
  const squash = (html) => html.replace(/\s+/g, ' ').replace(/> </g, '><').trim();
  const whole = squash(mdToHtml(FULL));
  for (const step of [1, 7, 20, 64]) {
    assert.equal(squash(renderInPieces(step)), whole, 'step ' + step);
  }
});

test('app.js: the final render still replaces the whole bubble', () => {
  const start = source.indexOf("pkt.type === 'response'");
  const end = source.indexOf('drawContextLine(msgNode, pkt)', start);
  assert.ok(start >= 0 && end > start, 'the response branch and its context line are still there');
  assert.ok(
    /\.querySelector\('\.bubble'\)\.innerHTML = markdownToHtml\(\s*displayText/.test(source.slice(start, end)),
  );
});

if (failureCount) process.exit(1);
console.log('\nOK - test_stream_incremental');
