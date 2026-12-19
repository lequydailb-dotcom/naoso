// On load the dashboard must open the brain the owner chose, even if the brain list is not
// available yet.
//
// How it showed up: make team A, update Naota, and team A vanished from the Teams page (Naota
// Core still knew it). Make team B, update again, and B vanished while A came back. Each time the
// page loaded while the server was restarting after the update. app.js could not select the
// saved brain because its <option> only arrives with GET /brains, so it settled on Brain Default;
// brains-ui.js never retried the failed /brains, and the rest of the visit, Teams page included,
// ran on the wrong brain. That is where team B got created.
//
// Run: node tests/js/test_brain_restore_on_boot.mjs
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const dashboardFile = (name) => fs.readFileSync(path.join(here, '../../dashboard', name), 'utf8');
const brainsUiJs = dashboardFile('brains-ui.js');
const appJs = dashboardFile('app.js');
const teamsJs = dashboardFile('teams.js');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}
const nativeSetTimeout = setTimeout;
const pause = (ms = 30) => new Promise((done) => nativeSetTimeout(done, ms));

// ---- A tiny <select>: options, fragments, and only the selectors the code really uses ----
const isFragment = (node) => node instanceof StubFragment;
const nodesOf = (node) => (isFragment(node) ? node._kids : [node]);

class StubOption {
  constructor(value = '', text = '') {
    this.value = value;
    this.textContent = text;
    this.dataset = {};
    this._parent = null;
  }
  remove() {
    const siblings = this._parent && this._parent._kids;
    const at = siblings ? siblings.indexOf(this) : -1;
    if (at >= 0) siblings.splice(at, 1);
    this._parent = null;
  }
}

class StubFragment {
  constructor() {
    this._kids = [];
  }
  appendChild(option) {
    this._kids.push(option);
    return option;
  }
}

const SELECTOR_TESTS = {
  'option[data-brain]': (opt) => opt.dataset.brain !== undefined,
  'option[data-custom]': (opt) => opt.dataset.custom !== undefined,
  'option[value="brain"]': (opt) => opt.value === 'brain',
  'optgroup': () => false,
};

class StubSelect {
  constructor() {
    this._kids = [];
    this._value = 'brain';
    this.changes = [];
  }
  // Unknown selectors only throw once an option is actually tested, so an empty list never does.
  _matcher(selector) {
    return (opt) => {
      const test = SELECTOR_TESTS[selector];
      if (!test) throw new Error('selector not mocked: ' + selector);
      return test(opt);
    };
  }
  querySelectorAll(selector) {
    return this._kids.filter(this._matcher(selector));
  }
  querySelector(selector) {
    return this._kids.find(this._matcher(selector)) || null;
  }
  _adopt(node, position) {
    const incoming = nodesOf(node);
    for (const option of incoming) option._parent = this;
    this._kids.splice(position, 0, ...incoming);
    if (isFragment(node)) node._kids = [];
    return node;
  }
  appendChild(node) {
    return this._adopt(node, this._kids.length);
  }
  insertBefore(node, before) {
    const at = before ? this._kids.indexOf(before) : -1;
    return this._adopt(node, at < 0 ? this._kids.length : at);
  }
  get options() {
    return this._kids;
  }
  get selectedIndex() {
    return this._kids.findIndex((opt) => opt.value === this._value);
  }
  get value() {
    return this._value;
  }
  set value(next) {
    this._value = next;
  }
  dispatchEvent() {
    this.changes.push(this._value);
    return true;
  }
}

const BRAINS_DIR = '/brains';
const SHOP_VALUE = 'path:' + BRAINS_DIR + '/Shop';
const SERVER_BRAINS = [
  { name: 'Brain Default', path: BRAINS_DIR + '/Brain Default', notes: 3, is_default: true },
  { name: 'Shop', path: BRAINS_DIR + '/Shop', notes: 40 },
];

function storageOver(saved) {
  return {
    getItem: (key) => (key in saved ? saved[key] : null),
    setItem: (key, value) => {
      saved[key] = String(value);
    },
  };
}

// The self-running block in app.js that restores the brain picker at startup.
function restoreBlockOfApp() {
  const from = appJs.indexOf('(function loadGraphSource() {');
  if (from < 0) throw new Error('loadGraphSource not found in app.js');
  const to = appJs.indexOf('})();', from);
  return appJs.slice(from, to + 5);
}

// Runs that restore block over `saved` storage, exactly as a fresh page load would.
function startApp(saved) {
  const picker = new StubSelect();
  picker.appendChild(new StubOption('brain', 'Brain Default'));
  const sandbox = {
    graphSource: picker,
    localStorage: storageOver(saved),
    document: { createElement: () => new StubOption() },
    prevBrainPath: 'brain',
  };
  sandbox.currentBrainPath = () =>
    picker.value.startsWith('path:') ? picker.value.slice(5) : 'brain';
  vm.createContext(sandbox);
  vm.runInContext(restoreBlockOfApp(), sandbox);
  return { picker, sandbox };
}

// Loads brains-ui.js against `picker`; `answerBrains` plays GET /brains. Retry timers fire after
// 1 ms instead of the real 2 to 30 seconds.
function startBrainsUi(picker, saved, answerBrains) {
  global.document = {
    getElementById: (id) => (id === 'graphSource' ? picker : { addEventListener() {} }),
    createElement: () => new StubOption(),
    createDocumentFragment: () => new StubFragment(),
  };
  global.localStorage = storageOver(saved);
  global.window = {};
  global.Event = class {
    constructor(type) {
      this.type = type;
    }
  };
  global.setTimeout = (callback) => nativeSetTimeout(callback, 1);
  global.clearTimeout = (handle) => clearTimeout(handle);
  global.fetch = async (url) => {
    if (url !== '/brains') throw new Error('fetch not mocked: ' + url);
    return answerBrains();
  };
  eval(brainsUiJs);
}

const brainsReply = (brains) => ({ ok: true, status: 200, json: async () => ({ brains }) });
// What a proxy returns while the server is down: a 502 HTML page that is not JSON.
function gatewayDown() {
  return {
    ok: false,
    status: 502,
    json: async () => {
      throw new SyntaxError('HTML error page');
    },
  };
}
const hasProvisional = (picker) => picker.options.some((opt) => opt.dataset.pending);

// ---- 1. app.js picks the saved brain straight away, before /brains replies ----
{
  const saved = { 'naota.graphSource': SHOP_VALUE };
  const { picker, sandbox } = startApp(saved);
  const provisional = picker.options.find((opt) => opt.dataset.pending);
  check(
    'app.js: the saved brain is selected at startup, not Brain Default',
    picker.value === SHOP_VALUE,
  );
  check(
    'app.js: under a provisional option named after its folder',
    !!provisional &&
      provisional.dataset.brain === '1' &&
      provisional.textContent === 'Shop' &&
      provisional.dataset.brainName === 'Shop',
  );
  check(
    'app.js: the chat starts from the brain really in use',
    sandbox.prevBrainPath === BRAINS_DIR + '/Shop',
  );
  check(
    'app.js: nothing is written back to the saved choice',
    saved['naota.graphSource'] === SHOP_VALUE,
  );
}
{
  const { picker, sandbox } = startApp({ 'naota.graphSource': 'brain' });
  check(
    'app.js: a saved Brain Default stays Brain Default, no extra option',
    picker.value === 'brain' && picker.options.length === 1 && sandbox.prevBrainPath === 'brain',
  );
}
{
  const { picker } = startApp({});
  check(
    'app.js: nothing saved means Brain Default',
    picker.value === 'brain' && picker.options.length === 1,
  );
}

// ---- 2. /brains fails during the restart and then answers; the saved brain holds throughout ----
{
  const saved = { 'naota.graphSource': SHOP_VALUE };
  const { picker } = startApp(saved);
  // First a 502 page, then a dropped connection, then the real list.
  const attempts = [
    () => gatewayDown(),
    () => {
      throw new TypeError('Failed to fetch');
    },
  ];
  let requestCount = 0;
  startBrainsUi(picker, saved, async () => {
    const attempt = attempts[requestCount];
    requestCount += 1;
    return attempt ? attempt() : brainsReply(SERVER_BRAINS);
  });
  await pause(5);
  check(
    'brains-ui: the brain stays the saved one while /brains fails',
    picker.value === SHOP_VALUE,
  );
  await pause(60);
  const shopOption = picker.options.find((opt) => opt.value === SHOP_VALUE);
  check('brains-ui: a failed first load is tried again until the list arrives', requestCount === 3);
  check(
    'brains-ui: the provisional option is replaced by the real one',
    !hasProvisional(picker) && !!shopOption && shopOption.textContent.includes('40'),
  );
  check('brains-ui: the saved brain is still selected', picker.value === SHOP_VALUE);
  check(
    'brains-ui: no brain switch is announced (same brain, no page redraw)',
    picker.changes.length === 0,
  );
  check('brains-ui: the saved choice is untouched', saved['naota.graphSource'] === SHOP_VALUE);
}

// ---- 3. The saved brain was deleted: fall back to Brain Default and say so once ----
{
  const saved = { 'naota.graphSource': 'path:' + BRAINS_DIR + '/Deleted' };
  const { picker } = startApp(saved);
  startBrainsUi(picker, saved, async () => brainsReply(SERVER_BRAINS));
  await pause(40);
  check(
    'brains-ui: a saved brain that is gone falls back to Brain Default',
    picker.value === 'brain',
  );
  check(
    'brains-ui: every page is told (one change event)',
    picker.changes.length === 1 && picker.changes[0] === 'brain',
  );
  check('brains-ui: the stale choice is forgotten', saved['naota.graphSource'] === 'brain');
  check('brains-ui: no provisional option is left', !hasProvisional(picker));
}

// ---- 4. Redrawing the list later (rename, reload) does not count as switching brains ----
{
  const saved = { 'naota.graphSource': SHOP_VALUE };
  const { picker } = startApp(saved);
  startBrainsUi(picker, saved, async () => brainsReply(SERVER_BRAINS));
  await pause(40);
  picker.changes.length = 0;
  await global.window.NaotaBrains.reload();
  check(
    'brains-ui: reloading the list keeps the selection and fires nothing',
    picker.value === SHOP_VALUE && picker.changes.length === 0,
  );
}

// ---- 5. Teams page: a list that arrives late, for an older draw or another brain, is dropped ----
{
  const from = teamsJs.indexOf('function fetchTeams(appendRows) {');
  const fetchTeamsBody = teamsJs.slice(from, teamsJs.indexOf('\n\t}\n', from));
  const staleGuard = 'if (state !== stateAtCall || currentBrain() !== brainKey) return;';
  check(
    'teams.js: fetchTeams remembers which draw and brain asked',
    /var stateAtCall = state,\s*brainKey = currentBrain\(\);/.test(fetchTeamsBody),
  );
  check(
    'teams.js: fetchTeams ignores an answer for another draw or brain',
    fetchTeamsBody.includes(staleGuard) &&
      fetchTeamsBody.indexOf(staleGuard) < fetchTeamsBody.indexOf('state.teams ='),
  );
}

global.setTimeout = nativeSetTimeout;
console.log();
if (failed.length) {
  console.log(`${failed.length} FAIL: ${failed.join(', ')}`);
  process.exit(1);
}
console.log('ALL PASS');
