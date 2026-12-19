/*
 * File editors autosave, keep a local copy, and accept dictation.
 *
 * Background: while rewriting an email draft in the note editor, an accidental touchpad swipe sent
 * the browser Back and threw away everything typed since the last press of Save, more than once.
 * The request was Google Docs style autosave, a mic like the one in the chat box, and wrapped lines
 * instead of text running off to the right (scrolling back sideways is the swipe that went Back).
 *
 * Run: node tests/js/test_editor_autosave.js
 */
'use strict';
const fs = require('fs');
const path = require('path');
const ROOT = path.join(__dirname, '..', '..');
const readRepo = (rel) => fs.readFileSync(path.join(ROOT, rel), 'utf8');
const { napTruoc } = require('./_thu_tu_nap.js');

const failed = [];
function check(name, passed, detail) {
  const extra = passed || detail === undefined ? '' : `  [${JSON.stringify(detail)}]`;
  console.log(`${passed ? 'ok   ' : 'FAIL '}${name}${extra}`);
  if (!passed) failed.push(name);
}

// ---------- a minimal browser: localStorage, hand-driven timers, input boxes ----------

const storage = {};
global.localStorage = {
  getItem: (key) => (key in storage ? storage[key] : null),
  setItem: (key, value) => {
    storage[key] = String(value);
  },
  removeItem: (key) => {
    delete storage[key];
  },
};

let fakeNow = 0;
const pendingTimers = [];
global.setTimeout = (fn, ms) => {
  const timer = { fn, at: fakeNow + (ms || 0), id: pendingTimers.length + 1 };
  pendingTimers.push(timer);
  return timer.id;
};
global.clearTimeout = (id) => {
  const timer = pendingTimers.find((entry) => entry.id === id);
  if (timer) timer.fn = null;
};

const nextTurn = () => new Promise((resolve) => setImmediate(resolve));

// Move the fake clock forward and fire due timers in time order, letting promises settle in between.
async function advance(ms) {
  fakeNow += ms;
  for (;;) {
    const due = pendingTimers
      .filter((timer) => timer.fn && timer.at <= fakeNow)
      .sort((left, right) => left.at - right.at);
    if (due.length === 0) break;
    const fn = due[0].fn;
    due[0].fn = null;
    fn();
    await nextTurn();
  }
  for (let round = 0; round < 5; round++) await nextTurn();
}

// A text box that only knows about 'input' listeners; type() replaces the value and fires them.
function makeTextBox(initial) {
  const inputListeners = [];
  return {
    value: initial,
    listeners: inputListeners,
    addEventListener(event, fn) {
      if (event === 'input') inputListeners.push(fn);
    },
    removeEventListener(_event, fn) {
      const index = inputListeners.indexOf(fn);
      if (index >= 0) inputListeners.splice(index, 1);
    },
    type(text) {
      this.value = text;
      [...inputListeners].forEach((fn) => fn());
    },
  };
}

const Autosave = require(path.join(ROOT, 'dashboard/editor-autosave.js'));
const draftKey = (fileKey) => Autosave.DRAFT_PREFIX + fileKey;

// Attach autosave to a box, wiring get/apply to it; extra options override the defaults.
function attachTo(textBox, fileKey, extra) {
  return Autosave.attach({
    key: fileKey,
    original: textBox.value,
    get: () => textBox.value,
    sources: [textBox],
    apply: (text) => {
      textBox.value = text;
    },
    ...extra,
  });
}

function checkPureHelpers() {
  const { hash, pickDraft } = Autosave;
  const now = 1e12;
  const oldDraft = (text, age) => ({ base: hash('old'), text, ts: now - age });
  check('hash: same text, same fingerprint', hash('Dear Team HR') === hash('Dear Team HR'));
  check('hash: one letter apart differs', hash('Dear Team HR') !== hash('Dear Team HQ'));
  check(
    'pickDraft: draft made from the file on disk comes back',
    pickDraft(oldDraft('old + new words', 1000), 'old', now) === 'old + new words',
  );
  check(
    'pickDraft: file changed since (Naota edited it) wins',
    pickDraft(oldDraft('old + new words', 1000), 'edited by Naota', now) === null,
  );
  check(
    'pickDraft: a week-old draft is dropped',
    pickDraft(oldDraft('x', 8 * 24 * 3600 * 1000), 'old', now) === null,
  );
  check(
    'pickDraft: same as the file is nothing to restore',
    pickDraft(oldDraft('old', 0), 'old', now) === null,
  );
  check(
    'pickDraft: junk in storage is ignored',
    pickDraft('nope', 'old', now) === null && pickDraft(null, 'old', now) === null,
  );
}

// Sections 2 to 5 share one editor on mail.md.
async function checkMainEditor() {
  const MAIL = 'b::mail.md';
  const saved = [];
  const statuses = [];
  let serverAccepts = true;
  const lastSave = () => saved[saved.length - 1];
  const mail = makeTextBox('Dear Team HR,');
  const editor = attachTo(mail, MAIL, {
    save: (content, opts) => {
      saved.push({ c: content, keepalive: !!(opts && opts.keepalive) });
      return Promise.resolve(serverAccepts);
    },
    onStatus: (status) => statuses.push(status),
  });

  // A pause in typing writes the file.
  check(
    'opening a file writes nothing',
    saved.length === 0 && statuses[statuses.length - 1] === 'idle',
  );
  mail.type('Dear Team HR, the board approved');
  check('typing marks it unsaved', editor.status() === 'dirty');
  await advance(600);
  check('a local copy is kept while typing', !!storage[draftKey(MAIL)]);
  check('no write while still inside the pause', saved.length === 0);
  await advance(Autosave.DELAY_MS);
  check(
    'the pause writes the file',
    saved.length === 1 && saved[0].c === 'Dear Team HR, the board approved',
    saved,
  );
  check(
    'then it shows Saved and drops the local copy',
    editor.status() === 'saved' && !storage[draftKey(MAIL)],
  );
  await advance(10000);
  check('nothing new, nothing written again', saved.length === 1);

  // A failed write keeps the words and tries again.
  serverAccepts = false;
  mail.type('Dear Team HR, the board approved the plan');
  await advance(Autosave.DELAY_MS + 10);
  check('failed write shows the error', editor.status() === 'error');
  check('failed write keeps the local copy', !!storage[draftKey(MAIL)]);
  serverAccepts = true;
  await advance(6000);
  check(
    'it tries again by itself',
    editor.status() === 'saved' && lastSave().c.endsWith('the plan'),
  );

  // Hiding the page sends the latest words with keepalive.
  mail.type('Dear Team HR, the board approved the plan. Thanks');
  editor.leaving();
  await advance(1);
  check(
    'page hidden: written at once with keepalive',
    lastSave().keepalive === true && lastSave().c.endsWith('Thanks'),
  );

  // Closing flushes whatever is pending.
  mail.type('final words');
  const countBeforeClose = saved.length;
  await editor.close();
  check(
    'closing writes the last words',
    saved.length === countBeforeClose + 1 && lastSave().c === 'final words',
  );
  check('closed editor stops listening', mail.listeners.length === 0);
}

async function checkCloseAfterDelete() {
  const doc = makeTextBox('doc');
  const saved = [];
  const editor = attachTo(doc, 'b::gone.md', {
    save: (content) => {
      saved.push(content);
      return Promise.resolve(true);
    },
  });
  doc.type('doc edited');
  await advance(100);
  await editor.close(true);
  await advance(5000);
  check('a deleted file is not written back', saved.length === 0);
}

// A tab that died before writing: the words return when the file is opened again.
async function checkRestoreAfterCrash() {
  storage[draftKey('b::lost.md')] = JSON.stringify({
    base: Autosave.hash('Dear Team HR,'),
    text: 'Dear Team HR, long rewrite',
    ts: Date.now(),
  });
  const lost = makeTextBox('Dear Team HR,');
  const saved = [];
  let restoredCalled = false;
  attachTo(lost, 'b::lost.md', {
    save: (content) => {
      saved.push(content);
      return Promise.resolve(true);
    },
    onRestored: () => {
      restoredCalled = true;
    },
  });
  check(
    'the lost words are put back',
    lost.value === 'Dear Team HR, long rewrite' && restoredCalled,
  );
  await advance(Autosave.DELAY_MS + 10);
  check('and written to the file', saved[0] === 'Dear Team HR, long rewrite');

  storage[draftKey('b::changed.md')] = JSON.stringify({
    base: Autosave.hash('v1'),
    text: 'v1 + mine',
    ts: Date.now(),
  });
  const changed = makeTextBox('v2 by Naota');
  attachTo(changed, 'b::changed.md', { save: () => Promise.resolve(true) });
  check(
    'a file changed since keeps its new content',
    changed.value === 'v2 by Naota' && !storage[draftKey('b::changed.md')],
  );
}

// The mic drops words at the cursor with sensible spacing.
function checkDictateInsert() {
  const Dictate = require(path.join(ROOT, 'dashboard/editor-dictate.js'));
  const appended = Dictate.insertPlain('Dear Team HR,', 'the board approved', '');
  check(
    'mic: words after the text get one space',
    appended.value === 'Dear Team HR, the board approved' &&
      appended.caret === appended.value.length,
    appended,
  );
  const middle = Dictate.insertPlain('Dear ', 'Team', 'HR');
  check(
    'mic: words in the middle are spaced on both sides',
    middle.value === 'Dear Team HR',
    middle,
  );
  check(
    'mic: a comma after the words needs no space',
    Dictate.insertPlain('A', 'b', ', c').value === 'A b, c',
  );
  check(
    'mic: nothing heard changes nothing',
    Dictate.insertPlain('ab', '  ', 'cd').value === 'abcd',
  );
  check(
    'mic: context is the last lines before the cursor',
    JSON.stringify(Dictate.contextLines('a\n\nb\nc\nd\ne')) ===
      JSON.stringify(['b', 'c', 'd', 'e']),
  );
}

// Both editors use the modules and the page loads them early enough.
function checkWiring() {
  const consoleJs = readRepo('dashboard/console.js');
  const popupJs = readRepo('dashboard/file-editor.js');
  const indexHtml = readRepo('dashboard/index.html');
  const css = readRepo('dashboard/style.css');
  const editors = ['file-editor.js', 'console.js'];
  check('note editor attaches autosave', /NaotaAutosave\.attach\(/.test(consoleJs));
  check('note editor attaches the mic', /NaotaEditorDictate\.attach\(/.test(consoleJs));
  check(
    'note editor writes pending words when it closes',
    /function closeNote\(\)[\s\S]{0,700}_neDropAssist\(\)/.test(consoleJs),
  );
  check('note editor deletes without writing back', /_neDropAssist\(true\)/.test(consoleJs));
  check('popup editor attaches autosave', /AS\.attach\(/.test(popupJs));
  check('popup editor attaches the mic', /ED\.attach\(/.test(popupJs));
  check(
    'popup editor writes pending words when it closes (also a Back swipe)',
    /function close\(\)[\s\S]{0,300}resetFrame\(/.test(popupJs) &&
      /function resetFrame\(\w*\) \{\s*dropAssist\(\);/.test(popupJs),
  );
  check(
    'index.html loads both before the editors',
    napTruoc('editor-autosave.js', editors, indexHtml) &&
      napTruoc('editor-dictate.js', editors, indexHtml),
  );
  check('dictate.js is on the page for the mic', /static\/dictate\.js\?/.test(indexHtml));
  check(
    'no sideways overscroll while editing (no swipe Back)',
    /html\.nt-editing[^{]*\{[^}]*overscroll-behavior-x:\s*none/.test(css),
  );
  check(
    'code blocks in the editor wrap',
    /\.ne-wys \.code-block\s*\{[^}]*white-space:\s*pre-wrap/.test(css),
  );
}

const NEW_KEYS = ['cs.ne_saving', 'cs.ne_save_err', 'cs.ne_save_err_title', 'cs.ne_draft_restored'];
const DASH_FREE_FILES = [
  'dashboard/editor-autosave.js',
  'dashboard/editor-dictate.js',
  'tests/js/test_editor_autosave.js',
];

function checkTexts() {
  const vi = JSON.parse(readRepo('dashboard/i18n/vi.json'));
  const en = JSON.parse(readRepo('dashboard/i18n/en.json'));
  for (const key of NEW_KEYS) check('i18n ' + key, !!vi[key] && !!en[key]);
  for (const rel of DASH_FREE_FILES) {
    check('no em dash in ' + rel, !/[\u2013\u2014]/.test(readRepo(rel)));
  }
}

(async () => {
  checkPureHelpers();
  await checkMainEditor();
  await checkCloseAfterDelete();
  await checkRestoreAfterCrash();
  checkDictateInsert();
  checkWiring();
  checkTexts();

  if (failed.length) {
    console.log(`\n${failed.length} FAIL`);
    process.exit(1);
  }
  console.log('\nall ok');
})();
