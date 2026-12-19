/* Naota Core's model as shown on the chat model chip.
 *
 * Since 2026-11-05 Core's card is the ordinary agent editor, and its Model field is the same
 * Naota Core pin, so the old standalone card script (core-model.js) no longer exists.
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const repoRoot = path.resolve(__dirname, '..', '..');
const pickerSource = fs.readFileSync(path.join(repoRoot, 'dashboard', 'model-picker.js'), 'utf8');

let failureCount = 0;
function check(label, passed, detail) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label + (passed ? '' : '  [' + detail + ']'));
  if (!passed) failureCount++;
}

check(
  'thanh model báo cho trang biết khi pin của Naota Core đổi',
  pickerSource.includes("'naota:core-model'") && pickerSource.includes('announceCoreChange()'),
  '',
);

// A stand-in DOM node: only the class list behaves for real, the rest just has to exist.
function fakeNode() {
  const classes = new Set();
  return {
    textContent: '',
    title: '',
    hidden: false,
    innerHTML: '',
    dataset: {},
    style: {},
    classList: {
      toggle: (name, on) => {
        if (on) classes.add(name);
        else classes.delete(name);
      },
      contains: (name) => classes.has(name),
    },
    setAttribute() {},
    querySelector: () => null,
    insertBefore() {},
    has: (name) => classes.has(name),
  };
}

const jsonResponse = (body) => Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
const settingsPayload = {
  model: {
    providers: [{ id: 'anthropic-cli', label: 'Claude Code', configured: true }],
    main: { provider: 'anthropic-cli', model: 'opus' },
    routing: { defaults: {} },
  },
};

// Reported as "the Core pin does not stick: changing the main chat's model changes Core too".
// One cause: after a message in an UNPINNED Core chat, noteStamped() showed the main model as
// this chat's pin (pin icon on the chip), as it does for an ordinary chat. The server never
// stamps a Core chat (it runs on Core's pin or the main model), so the chip was wrong.
(async () => {
  const nodesById = { mbModelTxt: fakeNode(), mbOpen: fakeNode() };
  let sessionMeta = {};
  let currentSessionId = 'CORE1';

  const sandbox = {
    console,
    Promise,
    setTimeout,
    CustomEvent: function (type, init) {
      this.type = type;
      this.detail = (init || {}).detail;
    },
    document: {
      activeElement: null,
      addEventListener() {},
      createElement: () => fakeNode(),
      getElementById: (id) => nodesById[id] || null,
    },
    // /settings gets the provider list; every other URL gets the current session's metadata.
    fetch: (url) =>
      jsonResponse(String(url).startsWith('/settings') ? settingsPayload : sessionMeta),
    NaotaSessions: { current: () => currentSessionId, brain: () => 'brain' },
    t: (key) => key,
    addEventListener: () => {},
    dispatchEvent: () => {},
    matchMedia: () => ({ matches: false }),
  };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(pickerSource, sandbox);

  const chipIsPinned = () => nodesById.mbOpen.has('is-pinned');
  async function openSessionAndStamp(id, meta) {
    currentSessionId = id;
    sessionMeta = meta;
    await sandbox.initModelBar();
    sandbox.NaotaModelBar.noteStamped(id);
  }

  await openSessionAndStamp('CORE1', {
    id: 'CORE1',
    channel: 'agent:naota-core',
    agent_slug: 'naota-core',
    agent_reasoning: 'medium',
  });
  check(
    'chat Naota Core chưa ghim không bị vẽ thành đã ghim sau khi gửi tin',
    !chipIsPinned(),
    'is-pinned set',
  );

  await openSessionAndStamp('MAIN1', { id: 'MAIN1', channel: 'web' });
  check('chat thường vẫn hiện đúng model đã đóng dấu', chipIsPinned(), 'no pin on a normal chat');

  if (failureCount) {
    console.log('\nFAILED ' + failureCount);
    process.exit(1);
  }
  console.log('\nOK - test_core_model_card');
})();
