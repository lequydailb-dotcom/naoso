/* After the socket reconnects, a turn that is still running is shown again.

   Why: switching apps on a phone drops the dashboard socket. The "connection lost" notice
   borrows the chat's activity chip, and when `hello` comes back showOffline(false) clears that
   chip, taking the running turn's chip with it. Frames sent while the page was away are gone,
   so the chat looked frozen until the final answer arrived even though the server never
   stopped. repaintRunningTurn() restores the chip and paints whatever text the server holds.

   node tests/js/test_running_turn_redraw.js
*/
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const appSource = fs.readFileSync(path.join(__dirname, '..', '..', 'dashboard', 'app.js'), 'utf8');

// Cuts one top-level `function name(...) {...}` out of app.js.
function topLevelFunction(name) {
  const from = appSource.indexOf('\nfunction ' + name + '(');
  assert.ok(from >= 0, 'missing ' + name);
  const to = appSource.indexOf('\n}\n', from);
  return appSource.slice(from, to + 2);
}

// A bubble as the chat builds it: a `.bubble` child that holds the HTML.
function fakeBubble(html, { connected = true, dataset = {} } = {}) {
  const body = { innerHTML: html };
  return { isConnected: connected, dataset, querySelector: () => body, body };
}

// Runs one case. A failing assert is rethrown with the case's expectation in front, so the
// error says which situation broke.
function scenario(expectation, run) {
  try {
    run();
  } catch (err) {
    err.message = expectation + ': ' + err.message;
    throw err;
  }
}

// Loads repaintRunningTurn into a sandbox around one turn of session s1.
//   withChip: an activity chip is already on screen.
//   following: the voice reader is following the text aloud.
function sandboxFor(turn, { withChip = false, following = false } = {}) {
  const chipsShown = [];
  const appendedNodes = [];
  const sandbox = {
    activeSid: 's1',
    turns: { s1: turn },
    activityNode: withChip ? { id: 'chip' } : null,
    window: { t: (key) => 'T(' + key + ')' },
    Icons: { msg: (icon, text) => icon + ':' + text },
    followActive: () => following,
    markdownToHtml: (md) => '<p>' + md + '</p>',
    bubblesMade: 0,
    makeStreamBubble() {
      sandbox.bubblesMade++;
      return fakeBubble('', { dataset: { anhV: '1' } });
    },
    showActivity(html) {
      chipsShown.push(html);
      sandbox.activityNode = { id: 'chip' };
    },
    appendToChat(node) {
      appendedNodes.push(node);
    },
    stickToBottom() {},
  };
  vm.createContext(sandbox);
  vm.runInContext(topLevelFunction('repaintRunningTurn'), sandbox);
  return { sandbox, chipsShown, appendedNodes };
}

scenario(
  'Running but silent so far, chip lost: only the "thinking" chip returns, no empty bubble',
  () => {
    const { sandbox, chipsShown } = sandboxFor({ text: '', bubble: null, running: true });
    sandbox.repaintRunningTurn();
    assert.deepEqual(chipsShown, ['T(app.act_thinking)']);
    assert.equal(sandbox.bubblesMade, 0, 'no bubble for a turn that has written nothing');
  },
);

scenario("Running with text this page never got: a fresh bubble shows the server's copy", () => {
  const turn = { text: 'Doan 1. Doan 2.', bubble: null, running: true };
  const { sandbox, chipsShown } = sandboxFor(turn);
  sandbox.repaintRunningTurn();
  assert.equal(sandbox.bubblesMade, 1);
  assert.equal(turn.bubble.body.innerHTML, '<p>Doan 1. Doan 2.</p>');
  assert.equal(turn.bubble.dataset.md, 'Doan 1. Doan 2.');
  assert.deepEqual(chipsShown, ['pen-line:T(app.act_writing)']);
});

scenario(
  'Bubble still attached: fill it with the full text; a chip already showing stays as it is',
  () => {
    const bubble = fakeBubble('<p>Doan 1.</p>', { dataset: { anhV: '9' } });
    const turn = { text: 'Doan 1. Doan 2.', bubble, running: true };
    const { sandbox, chipsShown, appendedNodes } = sandboxFor(turn, { withChip: true });
    sandbox.repaintRunningTurn();
    assert.equal(sandbox.bubblesMade, 0, 'an attached bubble is reused');
    assert.equal(bubble.body.innerHTML, '<p>Doan 1. Doan 2.</p>');
    assert.deepEqual(chipsShown, [], 'an existing chip (a tool step) is not overwritten');
    assert.deepEqual(appendedNodes, [{ id: 'chip' }], 'the chip moves back under the bubble');
  },
);

scenario(
  'Bubble detached by a chat redraw: build a new one rather than write into the orphan',
  () => {
    const orphan = { isConnected: false, dataset: {}, querySelector: () => ({}) };
    const turn = { text: 'abc', bubble: orphan, running: true };
    const { sandbox } = sandboxFor(turn);
    sandbox.repaintRunningTurn();
    assert.equal(sandbox.bubblesMade, 1);
    assert.equal(turn.bubble.isConnected, true);
  },
);

scenario(
  'Voice is reading along: the visible text tracks the speaker, so only the markdown updates',
  () => {
    const bubble = fakeBubble('<p>da doc</p>');
    const turn = { text: 'da doc va chua doc', bubble, running: true };
    const { sandbox } = sandboxFor(turn, { following: true });
    sandbox.repaintRunningTurn();
    assert.equal(bubble.body.innerHTML, '<p>da doc</p>');
    assert.equal(turn.bubble.dataset.md, 'da doc va chua doc');
  },
);

scenario(
  'No running turn in the open chat (none at all, or one already finished): draw nothing',
  () => {
    const idleTurns = [undefined, { text: 'x', bubble: null, running: false }];
    for (const turn of idleTurns) {
      const { sandbox, chipsShown } = sandboxFor(turn);
      sandbox.repaintRunningTurn();
      assert.deepEqual(chipsShown, []);
      assert.equal(sandbox.bubblesMade, 0);
    }
  },
);

scenario(
  'The `hello` handler must redraw only AFTER showOffline(false) has cleared the shared chip',
  () => {
    const helloStart = appSource.indexOf("if (pkt.type === 'hello') {");
    const helloBody = appSource.slice(
      helloStart,
      appSource.indexOf('flushOffline();', helloStart),
    );
    const clearAt = helloBody.indexOf('showOffline(false);');
    const redrawAt = helloBody.indexOf('repaintRunningTurn();');
    assert.ok(
      clearAt > 0 && redrawAt > clearAt,
      'hello must call repaintRunningTurn() after showOffline(false)',
    );
  },
);

console.log('OK - running turn is redrawn after a reconnect');
