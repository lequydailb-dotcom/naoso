// Store search box: typing must flow letter after letter, not stall after every keystroke.
//
//     node tests/js/test_kho_o_tim.js
//
// Background
// ----------
// The reported bug: "the store search only takes one letter at a time". Each `oninput` redraws
// the grid, and the redraw replaces `host.innerHTML` wholesale, so the box being typed into is
// thrown away and a fresh one takes its place. Focusing the old element did nothing because it
// was already detached, the caret fell back to <body>, and the user had to click again before
// the second letter.
//
// So this file really types: a fake DOM just large enough for `veKho` to finish, then two
// `oninput` events back to back as if the user typed "cl". If the caret is not handed to the new
// box, the second event finds nothing focused, which is exactly the regression to catch.
const fs = require('fs');
const path = require('path');

const REPO = path.resolve(__dirname, '..', '..');
const failures = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failures.push(label);
}

// ---- Fake DOM ----
// Only what the store layer touches: `innerHTML` (assigning it kills the old #pkQ and creates
// a new one, like a browser does), `getElementById`, and `activeElement` that follows `focus()`.
const elementsById = {};
const fakeDocument = {
  activeElement: null,
  getElementById: (id) => elementsById[id] || null,
  querySelector: () => null,
  querySelectorAll: () => [],
  body: { appendChild() {} },
  createElement: () => ({
    style: {},
    appendChild() {},
    querySelectorAll: () => [],
    classList: { add() {}, remove() {} },
  }),
};

// A search input whose focus() counts calls and moves document.activeElement to itself.
function makeSearchInput(value, caret) {
  return {
    id: 'pkQ',
    value,
    selectionStart: caret,
    selectionEnd: caret,
    focusCount: 0,
    focus() {
      this.focusCount++;
      fakeDocument.activeElement = this;
    },
    setSelectionRange(start, end) {
      this.selectionStart = start;
      this.selectionEnd = end;
    },
  };
}

// Rebuild the input from the markup the store just rendered, the way a browser parses it.
function inputFromMarkup(markup) {
  const found = markup.match(/id="pkQ"[^>]*value="([^"]*)"/);
  if (!found) return null;
  const decoded = found[1].replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>');
  return makeSearchInput(decoded, null);
}

let renderedMarkup = '';
const host = {
  get innerHTML() {
    return renderedMarkup;
  },
  set innerHTML(markup) {
    renderedMarkup = markup;
    // The old box is gone and a new one replaces it, just like a real innerHTML assignment.
    elementsById.pkQ = inputFromMarkup(markup);
    elementsById.pkLamMoi = { onclick: null };
    elementsById.pkChon2 = { onclick: null };
  },
  querySelector: (selector) => (selector === '#pkQ' ? elementsById.pkQ : null),
  querySelectorAll: () => [],
};

function catalogPack([id, title, blurb]) {
  return {
    id,
    kind: 'connector',
    name: { vi: title },
    description: { vi: blurb },
    author: { name: 'Naota' },
    version: '1.0.0',
    tier: 'data',
    nhom: 'Ban hang',
    nguon: 'kho',
    verified: true,
    installed: false,
    download: { url: 'https://x/y.zip', sha256: 'a' },
  };
}
const catalog = {
  ok: true,
  fetched_at: Math.floor(Date.now() / 1000),
  packs: [
    ['naota.pancake-pos', 'Pancake POS', 'Don hang, doanh thu'],
    ['naota.shopify', 'Shopify', 'Tra cuu san pham'],
    ['naota.webcake', 'Webcake', 'Dung trang ban hang'],
  ].map(catalogPack),
};

const fakeWindow = { ic: () => '<svg></svg>', Alpine: { store: () => ({ go() {} }) } };
const previousAlpine = globalThis.Alpine;
globalThis.Alpine = fakeWindow.Alpine;
const packsSource = fs.readFileSync(path.join(REPO, 'dashboard', 'packs.js'), 'utf8');
const fakeFetch = () => Promise.resolve({ json: () => Promise.resolve(catalog) });
new Function('window', 'document', 'fetch', packsSource)(fakeWindow, fakeDocument, fakeFetch);
const packs = fakeWindow.NaotaPacks || {};

check(
  'packs.js exposes veKho, ghiConTro and traConTro',
  ['veKho', 'ghiConTro', 'traConTro'].every((name) => typeof packs[name] === 'function'),
);

// ---- 1. Saving and restoring the caret on their own ----
elementsById.pkQ = null;
check('with no search box, ghiConTro returns null', packs.ghiConTro(host) === null);

const firstBox = makeSearchInput('c', 1);
elementsById.pkQ = firstBox;
fakeDocument.activeElement = null;
check('a box that is present but not focused saves nothing', packs.ghiConTro(host) === null);

fakeDocument.activeElement = firstBox;
const savedCaret = packs.ghiConTro(host);
check(
  'while typing, the caret position is saved exactly',
  !!savedCaret && savedCaret.dau === 1 && savedCaret.cuoi === 1 && savedCaret.cu === firstBox,
);

// A redraw: the first box dies, a second one takes over.
const secondBox = makeSearchInput('c', null);
elementsById.pkQ = secondBox;
packs.traConTro(host, savedCaret);
check(
  'the caret goes to the NEW box, not the detached one',
  secondBox.focusCount === 1 && firstBox.focusCount === 0,
);
check(
  'the caret lands where it was, not at the end',
  secondBox.selectionStart === 1 && secondBox.selectionEnd === 1,
);

// Typing in the middle of the text keeps the caret in the middle.
fakeDocument.activeElement = secondBox;
secondBox.value = 'cake';
secondBox.setSelectionRange(2, 2);
const midCaret = packs.ghiConTro(host);
const thirdBox = makeSearchInput('cake', null);
elementsById.pkQ = thirdBox;
packs.traConTro(host, midCaret);
check(
  'a caret in the middle of the text stays in the middle',
  thirdBox.selectionStart === 2 && thirdBox.selectionEnd === 2,
);

// One keystroke: put the text and caret on the box, then fire its input handler. While an
// input method is composing, only selectionStart moves, as in the original scenario.
function typeInto(box, text, composing) {
  box.value = text;
  box.selectionStart = text.length;
  if (!composing) box.selectionEnd = text.length;
  box.oninput({ isComposing: composing });
}

// ---- 2. Two real keystrokes through the redraw path ----
(async () => {
  const emptyScope = { querySelector: () => null, querySelectorAll: () => [] };
  await packs.veKho(emptyScope, host, false, 'connector');

  const initialBox = elementsById.pkQ;
  check(
    'after drawing the store there is an empty search box',
    !!initialBox && initialBox.value === '',
  );
  const packRows = host.innerHTML.match(/data-kho-act/g) || [];
  check('before typing the grid still lists all 3 packs', packRows.length >= 3);

  // Keystroke one: the user clicks into the box and types "c".
  fakeDocument.activeElement = initialBox;
  typeInto(initialBox, 'c', false);

  const afterFirst = elementsById.pkQ;
  check('the first letter redraws the grid with a new box', afterFirst !== initialBox);
  check('the new box keeps the letter just typed', afterFirst && afterFirst.value === 'c');
  // This is the "one letter at a time" bug: without the caret following, no box gets the next
  // key and the user has to click again.
  check(
    'focus MOVES to the new box instead of falling back to body',
    fakeDocument.activeElement === afterFirst,
  );
  check('the caret sits after the typed letter', afterFirst && afterFirst.selectionStart === 1);

  // Keystroke two, right away, with no extra click.
  typeInto(afterFirst, 'cl', false);

  const afterSecond = elementsById.pkQ;
  check(
    'the second letter goes in without a break',
    afterSecond && afterSecond.value === 'cl' && afterSecond !== afterFirst,
  );
  check(
    'focus is still in the box after the second letter',
    fakeDocument.activeElement === afterSecond,
  );
  const grid = host.innerHTML;
  check(
    "filtering really ran: 'cl' matches no pack",
    grid.indexOf('Khong co muc nao khop') !== -1 || grid.indexOf('Không có mục nào khớp') !== -1,
  );

  // ---- 3. Vietnamese input methods: no redraw while a syllable is being composed ----
  // Telex keyboards build one letter across several `input` events flagged `isComposing`;
  // redrawing in between would throw the box away along with the pending tone mark.
  typeInto(afterSecond, 'cla', true);
  check('while composing (IME) the grid is NOT redrawn', elementsById.pkQ === afterSecond);
  afterSecond.oncompositionend();
  check(
    'filtering waits until the input method commits',
    elementsById.pkQ !== afterSecond && elementsById.pkQ.value === 'cla',
  );

  if (previousAlpine === undefined) delete globalThis.Alpine;
  else globalThis.Alpine = previousAlpine;
  console.log(failures.length ? '\nFAIL: ' + failures.join(' | ') : '\nAll checks passed.');
  process.exit(failures.length ? 1 : 0);
})();
