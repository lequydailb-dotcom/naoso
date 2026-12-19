/* Folder picker (NaotaFolderPicker), exercised for real: load the module, call open(), click.
 *
 *     node tests/js/test_hop_chon_thu_muc.js
 *
 * Why this exists: a user once asked that "add folder" should OPEN a picker instead of asking
 * them to type a path. Grepping the source for NaotaFolderPicker only proves the name is there;
 * it says nothing about whether clicking a folder walks into it or whether the chosen path comes
 * back correctly. So here the picker actually runs.
 *
 * The repo has no jsdom. The fake DOM below does not parse HTML at all: an element just keeps
 * the last string written to innerHTML, and querySelector hands back one stub element per
 * selector. That is enough because the picker looks up its own parts by fixed selectors, and
 * what we care about is the FLOW: which /browse URLs it calls, how many rows it builds, where a
 * row click leads, and what "Use this folder" returns.
 *
 * Test style notes: see the long header in test_go_ket_noi_hoi_lai.js. */
const fs = require('fs');
const path = require('path');

const REPO = path.resolve(__dirname, '..', '..');
const PICKER_FILE = path.join(REPO, 'dashboard', 'folder-picker.js');

const failed = [];
function check(label, passed, detail) {
  const extra = !passed && detail ? '  [' + detail + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + extra);
  if (!passed) failed.push(label);
}

// ---- Minimal fake DOM -------------------------------------------------------------------

class FakeClassList {
  constructor() {
    this.names = new Set();
  }
  add(name) {
    this.names.add(name);
  }
  remove(name) {
    this.names.delete(name);
  }
  toggle(name, on) {
    if (on) this.names.add(name);
    else this.names.delete(name);
  }
  contains(name) {
    return this.names.has(name);
  }
}

class FakeElement {
  constructor(tagName) {
    this.tagName = tagName;
    this.id = '';
    this.className = '';
    this.disabled = false;
    this.value = '';
    this.textContent = '';
    this.parentNode = null;
    this.onclick = null;
    this.onkeydown = null;
    this.style = {};
    this.classList = new FakeClassList();
    // Test-side bookkeeping, never read by the picker itself.
    this.kids = [];
    this.markup = '';
    this.stubsBySelector = {};
  }
  get innerHTML() {
    return this.markup;
  }
  set innerHTML(html) {
    this.markup = String(html);
    // Clearing the markup is how the picker empties its list before redrawing.
    if (html === '') this.kids = [];
  }
  appendChild(child) {
    this.kids.push(child);
    child.parentNode = this;
    return child;
  }
  removeChild(child) {
    this.kids = this.kids.filter((kid) => kid !== child);
    child.parentNode = null;
  }
  querySelector(selector) {
    if (!this.stubsBySelector[selector]) this.stubsBySelector[selector] = new FakeElement('div');
    return this.stubsBySelector[selector];
  }
  querySelectorAll() {
    return [];
  }
  addEventListener(type, handler) {
    this['on' + type] = handler;
  }
  focus() {}
  getBoundingClientRect() {
    return { left: 0, top: 0 };
  }
  setAttribute() {}
  getAttribute() {
    return null;
  }
}

// Install fake document/window/fetch globals. Every fetched URL is recorded in order.
function installFakeBrowser(answerFor) {
  const body = new FakeElement('body');
  const browseCalls = [];
  global.document = {
    body,
    activeElement: null,
    createElement: (tag) => new FakeElement(tag),
    getElementById: () => null,
    addEventListener() {},
  };
  global.fetch = async (url) => {
    browseCalls.push(url);
    return { json: async () => answerFor(url) };
  };
  global.window = {
    t: (key) => key,
    ic: (name) => '<svg data-ic="' + name + '"></svg>',
    innerWidth: 1200,
  };
  return { body, browseCalls };
}

// ---- Fake server data -------------------------------------------------------------------

function homeListing() {
  return {
    path: '/home/me',
    parent: '/home',
    here_md: null,
    git: false,
    dirs: [
      { name: 'du-an', path: '/home/me/du-an', md: null, git: true },
      { name: 'tai-lieu', path: '/home/me/tai-lieu', md: null, git: false },
    ],
  };
}

// The server treats an empty path as the home folder, so '' and '/home/me' list the same thing.
const FOLDER_TREE = {
  '/home/me': homeListing(),
  '': homeListing(),
  '/home/me/du-an': {
    path: '/home/me/du-an',
    parent: '/home/me',
    here_md: null,
    git: true,
    dirs: [{ name: 'server', path: '/home/me/du-an/server', md: null, git: false }],
  },
};

const START_POINTS = [
  {
    ten: 'My Second Brain',
    duong_dan: '/home/me/brains/My Second Brain',
    ghi_chu: 'brain',
    git: false,
  },
  { ten: 'brains', duong_dan: '/home/me/brains', ghi_chu: 'brains', git: false },
  { ten: '~', duong_dan: '/home/me', ghi_chu: 'home', git: false },
];

function currentServer(url) {
  if (url.indexOf('/browse/starts') === 0) return { diem: START_POINTS };
  const match = /[?&]path=([^&]*)/.exec(url);
  const asked = decodeURIComponent(match ? match[1] : '');
  return FOLDER_TREE[asked] || { error: 'Không phải thư mục', path: asked, parent: null, dirs: [] };
}

// An older server with no start-point list yet: the picker must fall back quietly.
function olderServer(url) {
  if (url.indexOf('/browse/starts') === 0) return { diem: [] };
  return currentServer(url);
}

// ---- Helpers ----------------------------------------------------------------------------

async function settle(rounds) {
  for (let i = 0; i < rounds; i++) await new Promise((done) => setImmediate(done));
}

// Fresh copy of the module each time, so no state leaks between scenarios.
function loadPicker() {
  delete require.cache[require.resolve(PICKER_FILE)];
  return require(PICKER_FILE);
}

// Install the fakes, open the picker with the given options and let the first fetches land.
async function openPicker(answerFor, options, rounds = 2) {
  const env = installFakeBrowser(answerFor);
  loadPicker().open(options);
  await settle(rounds);
  return { env, modal: env.body.kids[0] };
}

const noopChoose = async () => '';

async function typePathAndEnter(modal, typed) {
  const pathBox = modal.querySelector('.fp-go');
  pathBox.value = typed;
  pathBox.onkeydown({ key: 'Enter', preventDefault() {} });
  await settle(2);
}

// ---- Scenarios --------------------------------------------------------------------------

async function walkFromStartPointsToChoice() {
  let delivered = null;
  const { env, modal } = await openPicker(currentServer, {
    demMd: false,
    chon: async (picked) => {
      delivered = picked;
      return '';
    },
  });
  const calls = env.browseCalls;

  // Opening shows the START POINTS first rather than diving into home: on a VPS the home folder
  // often holds only hidden files, the box looked empty and people went back to typing paths.
  check('the modal is attached to body', !!modal && modal.id === 'fpModal');
  check(
    'opening asks for start points and browses nothing yet',
    calls.length === 1 && calls[0].indexOf('/browse/starts') === 0,
    calls.join(' '),
  );
  const startList = modal.querySelector('.fm-list');
  check(
    'one row per start point the server returned',
    startList.kids.length === START_POINTS.length,
    'có ' + startList.kids.length,
  );
  check(
    'each start point says what kind of place it is',
    startList.kids[0].markup.includes('fp.start_brain') &&
      startList.kids[2].markup.includes('fp.start_home'),
  );
  check(
    'each start point shows its full path as tooltip',
    startList.kids[0].title === START_POINTS[0].duong_dan,
  );
  check(
    'Use stays disabled while no folder is open',
    modal.querySelector('[data-dung]').disabled === true,
  );

  // Clicking a start point browses into it. Row 2 is "~", i.e. /home/me.
  startList.kids[2].onclick();
  await settle(2);
  check(
    'clicking a start point browses exactly its path',
    /\/browse\?md=0&path=%2Fhome%2Fme$/.test(calls[1] || ''),
    calls.join(' '),
  );
  check(
    'browse uses md=0: picking a CODE folder must not count .md files',
    /\/browse\?md=0&/.test(calls[1] || ''),
    calls[1],
  );

  const homeRows = modal.querySelector('.fm-list');
  check(
    'rows built: one "go up" plus the two subfolders',
    homeRows.kids.length === 3,
    'có ' + homeRows.kids.length,
  );
  check('first row is "go up"', homeRows.kids[0].className.includes('up'));
  check(
    'a git repo folder carries the git badge',
    homeRows.kids[1].markup.includes('folder-git') && homeRows.kids[1].markup.includes('fp.git'),
  );
  check(
    'a plain folder has no git badge',
    !homeRows.kids[2].markup.includes('folder-git') && !homeRows.kids[2].markup.includes('fp.git'),
  );
  check('no .md label when md=0', !/\.md/.test(homeRows.kids[1].markup + homeRows.kids[2].markup));

  // Clicking a folder row walks INTO that folder.
  homeRows.kids[1].onclick();
  await settle(2);
  check(
    'clicking a subfolder browses into it',
    /path=%2Fhome%2Fme%2Fdu-an$/.test(calls[2] || ''),
    (calls[2] || '') + '',
  );
  const projectRows = modal.querySelector('.fm-list');
  check(
    'the list is redrawn for the new folder',
    projectRows.kids.length === 2,
    'có ' + projectRows.kids.length,
  );
  const pathBox = modal.querySelector('.fp-go');
  check('the path box shows where we stand', pathBox.value === '/home/me/du-an', pathBox.value);

  // "Use this folder" hands back the current path and then closes.
  await modal.querySelector('[data-dung]').onclick();
  await settle(1);
  check('the current path is handed back', delivered === '/home/me/du-an', String(delivered));
  check('the modal closes after a good choice', env.body.kids.length === 0);
}

async function pastePathAndPressEnter() {
  const { env, modal } = await openPicker(currentServer, { demMd: false, chon: noopChoose });
  await typePathAndEnter(modal, '/home/me/du-an');
  check(
    'a pasted path plus Enter jumps straight there',
    /path=%2Fhome%2Fme%2Fdu-an$/.test(env.browseCalls[1] || ''),
    env.browseCalls.join(' '),
  );
}

async function rejectedChoiceKeepsModalOpen() {
  const { env, modal } = await openPicker(currentServer, {
    batDau: '/home/me/du-an',
    demMd: false,
    chon: async () => 'Thư mục này không đọc được',
  });
  await modal.querySelector('[data-dung]').onclick();
  await settle(1);
  const hint = modal.querySelector('.fm-hint');
  check('a rejected choice does NOT close the modal', env.body.kids.length === 1);
  check(
    'and the error is shown in place',
    hint.textContent === 'Thư mục này không đọc được',
    hint.textContent,
  );
  check('the hint line switches to its error style', hint.classList.contains('fm-hint-loi'));
}

async function badPathIsReported() {
  const { env, modal } = await openPicker(currentServer, { demMd: false, chon: noopChoose });
  await typePathAndEnter(modal, '/khong-co-that');
  const hint = modal.querySelector('.fm-hint');
  check(
    'a bad path shows the server error',
    hint.textContent === 'Không phải thư mục',
    hint.textContent,
  );
  check('the modal stays open so the user can pick again', env.body.kids.length === 1);
}

// demMd=true is the older brain picker path: it counts notes and shows the count.
async function brainPickerCountsNotes() {
  const singleBrain = () => ({
    path: '/x',
    parent: null,
    here_md: 3,
    git: false,
    dirs: [{ name: 'brain', path: '/x/brain', md: 7, git: false }],
  });
  const { env } = await openPicker(singleBrain, { batDau: '/x', demMd: true, chon: noopChoose });
  check('demMd=true calls md=1', /md=1&/.test(env.browseCalls[0]), env.browseCalls[0]);
  check(
    'and prints the .md count like the brain picker',
    env.body.kids[0].querySelector('.fm-list').kids[0].markup.includes('7 .md'),
  );
}

// Static rules on the source: reuse the existing endpoints and stylesheet, translate all text.
function sourceStaysWithinConventions() {
  const source = fs.readFileSync(PICKER_FILE, 'utf8');
  // Strip block comments, whole-line comments and trailing comments too: Vietnamese comments
  // are the house style here, only text that reaches the screen has to go through the dictionary.
  const code = source
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/^\s*\/\/.*$/gm, '')
    .replace(/(^|[^:])\/\/.*$/gm, '$1');
  check(
    'only the two existing /browse routes, no third endpoint',
    (code.match(/fetch\(/g) || []).length === 2 &&
      /fetch\(\s*'\/browse\?/.test(code) &&
      /fetch\(\s*'\/browse\/starts\?/.test(code),
  );
  check(
    'reuses the .folder-modal/.fm-* classes from style.css',
    /class="folder-modal"/.test(code) &&
      /class="fm-head"/.test(code) &&
      /class="fm-list"/.test(code) &&
      /class="fm-foot"/.test(code),
  );
  check('no inline styling in the code', !/<style|\.style\.(width|background|border)/.test(code));
  check('visible text goes through the dictionary', !/[ăâđêôơưáàảãạéèẻ]/i.test(code));
}

async function olderServerFallsBackToHome() {
  const { env, modal } = await openPicker(olderServer, { demMd: false, chon: noopChoose }, 3);
  check(
    'with no start points it still browses home, never an empty screen',
    /\/browse\?md=0&path=$/.test(env.browseCalls[1] || ''),
    env.browseCalls.join(' '),
  );
  check('and the list still gets built', modal.querySelector('.fm-list').kids.length === 3);
}

async function homeButtonReturnsToStartPoints() {
  const { env, modal } = await openPicker(currentServer, {
    batDau: '/home/me/du-an',
    demMd: false,
    chon: noopChoose,
  });
  check(
    'opening at a given folder skips the start-point request',
    env.browseCalls.length === 1 && env.browseCalls[0].indexOf('/browse?') === 0,
    env.browseCalls.join(' '),
  );
  modal.querySelector('[data-nha]').onclick();
  await settle(2);
  check(
    'the home button brings back the start-point screen',
    modal.querySelector('.fm-list').kids.length === START_POINTS.length,
  );
  check(
    'and Use is locked again since no folder is open',
    modal.querySelector('[data-dung]').disabled === true,
  );
}

(async function main() {
  await walkFromStartPointsToChoice();
  await pastePathAndPressEnter();
  await rejectedChoiceKeepsModalOpen();
  await badPathIsReported();
  await brainPickerCountsNotes();
  sourceStaysWithinConventions();
  await olderServerFallsBackToHome();
  await homeButtonReturnsToStartPoints();

  console.log();
  if (failed.length) {
    console.log('FAIL ' + failed.length + ' test: ' + failed.join(', '));
    process.exit(1);
  }
  console.log('TẤT CẢ PASS');
})();
