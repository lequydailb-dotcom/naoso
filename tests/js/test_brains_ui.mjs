// brains-ui.js: cleaning outside-folder entries (📁) from the brain picker, plus switching the
// default brain. Runs the real file against a tiny fake DOM, fetch and localStorage.
// Run: node tests/js/test_brains_ui.mjs
//
// The first scenario is the real bug: a 📁 "brain" folder already deleted from disk and a 📁 entry
// pointing at the same path as a real brain must both go, while a valid outside folder
// (D:\My Second Brain) must STAY.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SRC = fs.readFileSync(path.join(HERE, '../../dashboard/brains-ui.js'), 'utf8');

const failedNames = [];
function check(name, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${name}`);
  if (!passed) failedNames.push(name);
}

const REAL = [
  {
    name: 'Brain Default',
    path: 'D:\\Project\\naota\\brains\\Brain Default',
    notes: 90,
    is_default: true,
  },
  { name: 'My Second Brain', path: 'D:\\Project\\naota\\brains\\My Second Brain', notes: 576 },
  { name: 'Lan Trần', path: 'D:\\Project\\naota\\brains\\Lan Trần', notes: 111 },
];

// What the server says about each outside path.
const FOLDER_STATE = {
  'D:\\Project\\naota\\brain': { exists: false, is_dir: false }, // the deleted 📁 brain
  'D:\\My Second Brain': { exists: true, is_dir: true }, // a valid outside folder
};

// ---------- fake DOM ----------

class FakeOption {
  constructor(value = '', text = '') {
    this.value = value;
    this.textContent = text;
    this.dataset = {};
    this._parent = null;
  }
  get siblings() {
    return this._parent ? this._parent._kids : null;
  }
  get nextSibling() {
    const list = this.siblings;
    if (!list) return null;
    const index = list.indexOf(this);
    return index >= 0 && index + 1 < list.length ? list[index + 1] : null;
  }
  remove() {
    const list = this.siblings;
    const index = list ? list.indexOf(this) : -1;
    if (index >= 0) list.splice(index, 1);
    this._parent = null;
  }
}

class FakeFragment {
  constructor() {
    this._kids = [];
  }
  appendChild(node) {
    this._kids.push(node);
    return node;
  }
}

// Take the nodes out of a fragment (emptying it) or wrap a single node.
function takeNodes(node) {
  if (!(node instanceof FakeFragment)) return [node];
  const nodes = node._kids;
  node._kids = [];
  return nodes;
}

// Only the selectors brains-ui.js really uses are understood.
const SELECTOR_TESTS = {
  'option[data-brain]': (opt) => opt.dataset.brain !== undefined,
  'option[data-custom]': (opt) => opt.dataset.custom !== undefined,
  'option[value="brain"]': (opt) => opt.value === 'brain',
  // Outside folders now sit inside an <optgroup>, because an <option> cannot show an icon and a
  // group is how they are told apart. This fake only builds flat options, never a group, so
  // matching nothing is the honest answer rather than throwing.
  optgroup: () => false,
};

class FakeSelect {
  constructor() {
    this._kids = [];
    this._value = 'brain';
  }
  _matcher(selector) {
    const test = SELECTOR_TESTS[selector];
    if (!test) throw new Error('selector not faked: ' + selector);
    return test;
  }
  querySelectorAll(selector) {
    return this._kids.filter(this._matcher(selector));
  }
  querySelector(selector) {
    return this._kids.find(this._matcher(selector)) || null;
  }
  appendChild(node) {
    return this.insertBefore(node, null);
  }
  insertBefore(node, ref) {
    const nodes = takeNodes(node);
    const found = ref ? this._kids.indexOf(ref) : -1;
    const at = found < 0 ? this._kids.length : found;
    nodes.forEach((child) => {
      child._parent = this;
    });
    this._kids.splice(at, 0, ...nodes);
    return node;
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
    return true;
  }
}

function customOption(value, text) {
  const opt = new FakeOption(value, text);
  opt.dataset.custom = '1';
  return opt;
}

// ---------- shared globals; each scenario points them at its own select and storage ----------

const otherElements = {};
const fakeStorage = (data) => ({
  getItem: (key) => (key in data ? data[key] : null),
  setItem: (key, value) => {
    data[key] = String(value);
  },
});

global.document = {
  createElement: () => new FakeOption(),
  createDocumentFragment: () => new FakeFragment(),
};
global.window = {};
global.Event = class {
  constructor(type) {
    this.type = type;
  }
};

function useScenario(select, storage, fetchImpl) {
  global.document.getElementById = (id) => {
    if (id === 'graphSource') return select;
    if (!otherElements[id]) otherElements[id] = { addEventListener() {} };
    return otherElements[id];
  };
  global.localStorage = fakeStorage(storage);
  global.fetch = fetchImpl;
}

const notFaked = (url) => {
  throw new Error('fetch not faked: ' + url);
};
const settle = () => new Promise((resolve) => setTimeout(resolve, 50));

// ---------- scenario 1: stale and duplicate 📁 entries are cleaned ----------

// Starting point: the default plus three 📁 options, as app.js drew them from localStorage.
const picker = new FakeSelect();
const defaultOption = new FakeOption('brain', '🧠 Brain Default');
picker.appendChild(defaultOption);
picker.appendChild(customOption('path:D:\\Project\\naota\\brain', '📁 brain'));
picker.appendChild(customOption('path:D:\\My Second Brain', '📁 My Second Brain'));
// This one duplicates a real brain.
picker.appendChild(
  customOption('path:D:\\Project\\naota\\brains\\My Second Brain', '📁 My Second Brain'),
);

// Three stored entries, one of them the same path as a real brain.
const firstStore = {
  'naota.brains': JSON.stringify([
    { name: 'brain', path: 'D:\\Project\\naota\\brain' },
    { name: 'My Second Brain', path: 'D:\\My Second Brain' },
    { name: 'My Second Brain', path: 'D:\\Project\\naota\\brains\\My Second Brain' },
  ]),
  'naota.graphSource': 'brain',
};

useScenario(picker, firstStore, async (url) => {
  if (url === '/brains') return { json: async () => ({ dir: 'D:\\...', brains: REAL }) };
  if (!url.startsWith('/path/exists?path=')) notFaked(url);
  const asked = decodeURIComponent(url.split('path=')[1]);
  const state = FOLDER_STATE[asked] || { exists: false, is_dir: false };
  return { ok: true, json: async () => ({ path: asked, ...state }) };
});

// Loading the module runs its IIFE, which calls loadBrains(null, true) and works asynchronously.
eval(SRC);
await settle();

const customValues = picker.querySelectorAll('option[data-custom]').map((opt) => opt.value);
const brainNames = picker
  .querySelectorAll('option[data-brain]')
  .map((opt) => opt.dataset.brainName);
const keptEntries = JSON.parse(firstStore['naota.brains']);

check(
  "📁 'brain' (deleted from disk) is removed from the menu",
  !customValues.includes('path:D:\\Project\\naota\\brain'),
);
check(
  '📁 entry duplicating a real brain is removed from the menu',
  !customValues.includes('path:D:\\Project\\naota\\brains\\My Second Brain'),
);
check('📁 valid outside folder is KEPT', customValues.includes('path:D:\\My Second Brain'));
check('EXACTLY 1 📁 option is left', customValues.length === 1);
check(
  'localStorage holds EXACTLY 1 entry',
  keptEntries.length === 1 && keptEntries[0].path === 'D:\\My Second Brain',
);
check(
  '🧠 both real (non-default) brains are drawn',
  brainNames.length === 2 &&
    brainNames.includes('My Second Brain') &&
    brainNames.includes('Lan Trần'),
);
check(
  'the default option label is updated with its note count',
  defaultOption.textContent.includes('Brain Default') && defaultOption.textContent.includes('90'),
);

// ---------- scenario 2: the existence check answers 404 (server not restarted yet) ----------
// Nothing may be deleted on that answer.

const offlinePicker = new FakeSelect();
offlinePicker.appendChild(new FakeOption('brain', '🧠 Brain Default'));
offlinePicker.appendChild(customOption('path:D:\\mot\\folder', '📁 folder'));
const offlineStore = {
  'naota.brains': JSON.stringify([{ name: 'folder', path: 'D:\\mot\\folder' }]),
  'naota.graphSource': 'brain',
};
useScenario(offlinePicker, offlineStore, async (url) => {
  if (url === '/brains') return { json: async () => ({ brains: [REAL[0]] }) };
  if (url.startsWith('/path/exists')) {
    return { ok: false, status: 404, json: async () => ({ error: 'not found' }) };
  }
  notFaked(url);
});
eval(SRC);
await settle();
const offlineEntries = JSON.parse(offlineStore['naota.brains']);
check(
  'fail-safe: a 404 from the endpoint KEEPS the entry (nothing deleted by mistake)',
  offlineEntries.length === 1 && offlinePicker.querySelectorAll('option[data-custom]').length === 1,
);

// ---------- scenario 3: another brain becomes the default ----------
// Brain Default is the default ("brain") and is on screen. After POST /brains/default the server
// lists Shop as the default, so "brain" now means Shop. Whoever was looking at the old default
// must be moved to it by its path, not be shown Shop under the same value without notice.

const OLD_DEFAULT_PATH = 'D:\\j\\brains\\Brain Default';
const SHOP_PATH = 'D:\\j\\brains\\Shop';
let serverBrains = [
  { name: 'Brain Default', path: OLD_DEFAULT_PATH, notes: 3, is_default: true },
  { name: 'Shop', path: SHOP_PATH, notes: 5, is_default: false },
];
const switchPicker = new FakeSelect();
switchPicker.appendChild(new FakeOption('brain', 'Brain Default'));
let changeEvents = 0;
switchPicker.dispatchEvent = () => {
  changeEvents += 1;
  return true;
};
const switchStore = { 'naota.brains': '[]', 'naota.graphSource': 'brain' };
const postedBrains = [];

global.FormData = class {
  constructor() {
    this.f = {};
  }
  append(key, value) {
    this.f[key] = value;
  }
};
global.window = { t: (key) => key };
useScenario(switchPicker, switchStore, async (url, init) => {
  if (url === '/brains') return { json: async () => ({ brains: serverBrains }) };
  if (url !== '/brains/default') notFaked(url);
  postedBrains.push(init.body.f.brain);
  const [oldDefault, shop] = serverBrains;
  serverBrains = [
    { ...oldDefault, is_default: false },
    { ...shop, is_default: true },
  ];
  return {
    json: async () => ({ ok: true, name: 'Shop', label: 'Shop', previous: 'Brain Default' }),
  };
});
eval(SRC);
await settle();

const brainEntry = () => switchPicker.querySelector('option[value="brain"]');
check(
  'set default: the old default carries its folder path',
  brainEntry().dataset.brainPath === OLD_DEFAULT_PATH,
);
changeEvents = 0;
const switched = await global.window.NaotaBrains.setDefault('path:' + SHOP_PATH);
check(
  'set default: posts the chosen brain',
  switched.ok === true && postedBrains[0] === 'path:' + SHOP_PATH,
);
check("set default: the 'brain' entry now carries Shop", brainEntry().dataset.brainName === 'Shop');
check(
  'set default: the old default is listed by its path',
  switchPicker.options.some((opt) => opt.value === 'path:' + OLD_DEFAULT_PATH),
);
check(
  'set default: the screen stays on the old default',
  switchPicker.value === 'path:' + OLD_DEFAULT_PATH &&
    switchStore['naota.graphSource'] === 'path:' + OLD_DEFAULT_PATH,
);
check('set default: pages are told once', changeEvents === 1);
const refused = await global.window.NaotaBrains.setDefault('brain');
check(
  'set default: refuses an entry that is not a listed brain',
  refused.ok === false && postedBrains.length === 1,
);

console.log();
if (failedNames.length) {
  console.log(`${failedNames.length} FAIL: ${failedNames.join(', ')}`);
  process.exit(1);
}
console.log('TẤT CẢ PASS');
