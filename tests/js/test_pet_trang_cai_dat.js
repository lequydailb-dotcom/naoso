/* The mascot settings page must actually RENDER, not just look right in the source.

       node tests/js/test_pet_trang_cai_dat.js

   A real bug: Settings > Mascot showed its title and a divider and nothing else below. No
   error box, no red line, nothing.

   Cause: an older version declared `nhanMat` in the scope of renderPetCard but had it read
   `mats`, a variable that only exists inside `ve()`. Every render threw a ReferenceError while
   the template string was being built, so `host.innerHTML = ...` was never reached.

   Why no test noticed: the old check grepped the SOURCE and asked whether console.js had a
   nhanMat line looking things up by key. It did, so it passed while the feature was dead.
   Reading text cannot replace running it; a variable out of reach reads exactly like one in
   reach.

   So this test LOADS the real pet.js, CUTS the real renderPetCard out of console.js, runs it
   against a fake DOM and inspects the HTML it produces. The cut is done by counting braces, so
   it follows the live source; if the function is renamed or removed this test goes red, which
   is the right outcome. */
const fs = require('fs');
const path = require('path');

const dashboardDir = path.resolve(__dirname, '..', '..', 'dashboard');
const readDashboard = (name) => fs.readFileSync(path.join(dashboardDir, name), 'utf8');

const failed = [];
function check(label, passed, detail) {
  const suffix = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failed.push(label);
}

// A DOM node with just enough surface for one render pass.
function makeNode() {
  return {
    _html: '',
    disabled: false,
    textContent: '',
    dataset: {},
    classList: { add() {}, remove() {}, contains: () => false },
    style: { setProperty() {} },
    setAttribute() {},
    addEventListener() {},
    appendChild() {},
    querySelector: () => makeNode(),
    querySelectorAll: () => [],
    get innerHTML() {
      return this._html;
    },
    set innerHTML(value) {
      this._html = String(value);
    },
  };
}

// Run pet.js with stand-in browser globals and hand back the window it filled in.
function loadPetModule() {
  const fakeWindow = {
    NaotaPet: null,
    matchMedia: () => ({ matches: false, addEventListener() {} }),
    addEventListener() {},
    innerWidth: 1280,
    innerHeight: 800,
  };
  const fakeDocument = {
    documentElement: {
      dataset: { naotaTheme: 'dark' },
      getAttribute: () => 'dark',
      classList: { contains: () => false },
    },
    body: makeNode(),
    addEventListener() {},
    querySelectorAll: () => [],
    querySelector: makeNode,
    getElementById: makeNode,
    createElement: makeNode,
    createElementNS: makeNode,
  };
  const globals = {
    window: fakeWindow,
    document: fakeDocument,
    localStorage: { getItem: () => null, setItem() {} },
    navigator: { userAgent: 'node' },
    matchMedia: fakeWindow.matchMedia,
    requestAnimationFrame: () => 0,
    cancelAnimationFrame: () => {},
    getComputedStyle: () => ({ getPropertyValue: () => '' }),
  };
  const names = Object.keys(globals);
  new Function(...names, readDashboard('pet.js'))(...names.map((name) => globals[name]));
  return fakeWindow;
}

// The body of the function declared by `header`, found by matching braces from its first "{".
function functionBody(source, header) {
  const start = source.indexOf(header);
  if (start < 0) return null;
  const open = source.indexOf('{', start);
  let depth = 0;
  let pos = open;
  while (pos < source.length) {
    const ch = source[pos];
    if (ch === '{') depth++;
    else if (ch === '}' && --depth === 0) break;
    pos++;
  }
  return source.slice(open + 1, pos);
}

const renderBody = functionBody(
  readDashboard('console.js'),
  'function renderPetCard(host, fromServer) {',
);
check(
  'renderPetCard can be cut out of console.js',
  !!renderBody && renderBody.length > 2000,
  renderBody ? renderBody.length + ' ký tự' : 'không thấy',
);

const viStrings = JSON.parse(readDashboard(path.join('i18n', 'vi.json')));
// Missing keys show up as a loud marker in the HTML instead of falling back quietly.
const translate = (key) =>
  typeof viStrings[key] === 'string' ? viStrings[key] : '!!THIEU:' + key + '!!';
const petWindow = loadPetModule();
// The appearance controls live in pet.js and translate through window.t. Give them the SAME
// dictionary so a missing label in pet.js is caught just like one in console.js.
petWindow.t = translate;
const Pet = petWindow.NaotaPet;
const HTML_ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' };
const escapeHtml = (text) =>
  String(text == null ? '' : text).replace(/[&<>"]/g, (ch) => HTML_ENTITIES[ch]);

const host = makeNode();
let renderError = null;
try {
  const render = new Function(
    'host',
    'fromServer',
    'window',
    't',
    'esc',
    'SAVE_ICON',
    'Icons',
    renderBody,
  );
  render(host, null, petWindow, translate, escapeHtml, '<svg/>', { warn: () => '' });
} catch (err) {
  renderError = err;
}
check(
  'it RENDERS without throwing halfway',
  renderError === null,
  renderError && renderError.constructor.name + ': ' + renderError.message,
);

const html = host.innerHTML;
check(
  'the page is NOT empty (the exact symptom from the bug report)',
  html.length > 1000,
  html.length + ' ký tự',
);

// --- every picker row is present --------------------------------------------------------------
const PICKER_ROWS = [
  ['hình dáng', 'data-pet-shape='],
  ['thanh trượt cỡ', 'type="range" class="pet-range" data-pet-size '],
  ['màu thân', 'data-pet-palette='],
  ['màu thân tự chọn', 'type="color" data-pet-color '],
  ['ô gõ mã màu thân', 'data-pet-color-hex'],
  ['màu mắt', 'data-pet-eye='],
  ['màu mắt tự chọn', 'type="color" data-pet-eye-color '],
  ['ô gõ mã màu mắt', 'data-pet-eye-color-hex'],
  ['thanh trượt cỡ mắt', 'type="range" class="pet-range" data-pet-eye-size '],
];
for (const [rowName, marker] of PICKER_ROWS)
  check('has the picker row ' + rowName, html.includes(marker));

// --- every colour gets a swatch and every label is translated ---------------------------------
const escapeRegExp = (text) => text.replace(/[-[\]{}()*+?.\\^$|]/g, '\\$&');
const occurrences = (marker) => (html.match(new RegExp(escapeRegExp(marker), 'g')) || []).length;
const bodySwatches = occurrences('data-pet-palette=');
const bodyColours = Object.keys(Pet.palettes()).length;
check(
  'a swatch for EVERY body colour',
  bodySwatches === bodyColours,
  `${bodySwatches} ô / ${bodyColours} màu`,
);
const eyeSwatches = occurrences('data-pet-eye=');
const eyeColours = Object.keys(Pet.eyeColors()).length;
check(
  'a swatch for EVERY eye colour',
  eyeSwatches === eyeColours,
  `${eyeSwatches} ô / ${eyeColours} màu`,
);
check(
  'no label is missing its translation',
  !html.includes('!!THIEU:'),
  (html.match(/!!THIEU:[^!]+!!/g) || []).slice(0, 4).join(', '),
);

// --- each eye colour carries ITS OWN name -----------------------------------------------------
// A bug fixed earlier: the old code hard-wired "white is Trắng, everything else is Đen".
const eyeNames = Object.keys(Pet.eyeColors()).map((key) => viStrings['pet.eye.' + key]);
const unnamed = eyeNames.filter((name) => !html.includes(`title="${name}"`));
check('every eye colour shows its own name', unnamed.length === 0, unnamed.join(', '));
check('and those names really differ', new Set(eyeNames).size === eyeNames.length);

console.log(failed.length ? '\nFAIL: ' + failed.join(', ') : '\nTat ca OK');
process.exit(failed.length ? 1 : 0);
