/* RUNTIME test for the icon layer. Run by hand or in CI:
       node tests/js/test_icons.mjs

   The Python test (tests/python/test_icons.py) only reads SOURCE, so it cannot show that ic() really
   returns the right SVG. This file loads the two vendor files plus icons.js into a tiny DOM and calls
   the real functions.

   The part that matters most is near the end: Icons.msg() must escape text coming from the server.
   The icon migration turned textContent into innerHTML in a great many places, so this is the only
   wall against XSS. If that check breaks, fix icons.js, not the test. */
import fs from 'node:fs';
import vm from 'node:vm';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}
const contains = (html, piece) => String(html).indexOf(piece) !== -1;

// ---------- a minimal DOM: enough for icons.js, without pulling in jsdom ----------
const SVG_ONLY = /^\s*(<svg[\s\S]*<\/svg>)\s*$/;
function makeElement(tag) {
  return {
    tagName: String(tag).toUpperCase(),
    id: '',
    parentNode: null,
    children: [],
    _attrs: {},
    _html: '',
    setAttribute(name, value) {
      this._attrs[name] = String(value);
    },
    getAttribute(name) {
      return name in this._attrs ? this._attrs[name] : null;
    },
    get firstElementChild() {
      return this.children[0] || null;
    },
    get innerHTML() {
      return this._html;
    },
    // render() only needs "the first element", so grab the <svg ...> tag if that is all there is.
    set innerHTML(html) {
      this._html = html;
      const svg = SVG_ONLY.exec(html);
      this.children = svg ? [{ tagName: 'SVG', outerHTML: svg[1], id: '' }] : [];
    },
  };
}

let iconPlaceholders = [];
const fakeDocument = {
  readyState: 'complete',
  createElement: makeElement,
  addEventListener: () => {},
  querySelectorAll: (selector) => (selector === '[data-ic]' ? iconPlaceholders : []),
};
const sandbox = vm.createContext({
  window: { document: fakeDocument },
  document: fakeDocument,
  console,
});
for (const file of ['dashboard/vendor/lucide-icons.js', 'dashboard/icons.js']) {
  vm.runInContext(fs.readFileSync(path.join(repoRoot, file), 'utf8'), sandbox, { filename: file });
}
const { ic, Icons } = sandbox.window;

// ---------- 1. the icon set loads ----------
check('vendor set loaded and holds icons', Icons.count() > 100);
check('ic() is exposed globally', typeof ic === 'function');

// ---------- 2. ic() produces the expected SVG shape ----------
const saveSvg = ic('save');
check('ic() returns an svg tag', /^<svg /.test(saveSvg) && saveSvg.endsWith('</svg>'));
check('ic() uses currentColor so it follows the theme', contains(saveSvg, 'stroke="currentColor"'));
check('ic() is not filled by default', contains(saveSvg, 'fill="none"'));
check('ic() carries the .ic class for CSS', contains(saveSvg, 'class="ic"'));
check(
  'ic() is sized 1em so it follows the font size',
  contains(saveSvg, 'width="1em"') && contains(saveSvg, 'height="1em"'),
);
check('ic() is hidden from screen readers when untitled', contains(saveSvg, 'aria-hidden="true"'));
check('ic() has real content (not an empty tag)', saveSvg.length > 60);

// ---------- 3. options ----------
check('opts.cls adds a class', contains(ic('x', { cls: 'ic-err' }), 'class="ic ic-err"'));
check('opts.size sets an explicit size', contains(ic('x', { size: '18px' }), 'width:18px'));
const titledSvg = ic('x', { title: 'Đóng' });
check('opts.title adds a <title> tag', contains(titledSvg, '<title>Đóng</title>'));
check('opts.title switches to role=img', contains(titledSvg, 'role="img"'));
check('with a title there is NO aria-hidden', !contains(titledSvg, 'aria-hidden'));

// ---------- 4. the cache keeps variants apart ----------
check(
  'cache does not mix a cls variant with the plain one',
  ic('save') !== ic('save', { cls: 'ic-lg' }) && ic('save') === ic('save'),
);

// ---------- 5. a missing icon is LOUD, not silent ----------
const warnings = [];
const originalWarn = console.warn;
console.warn = (...parts) => warnings.push(parts.join(' '));
const unknownSvg = ic('khong-he-ton-tai-dau');
console.warn = originalWarn;
check(
  'a missing icon still returns a placeholder svg (not an empty string)',
  /^<svg /.test(unknownSvg),
);
check('a missing icon logs a console warning', warnings.length === 1);
check('the warning says how to fix it', contains(warnings[0] || '', 'gen_icons.py'));
check('Icons.missing() records the bad name', Icons.missing().includes('khong-he-ton-tai-dau'));
check('Icons.has() tells them apart', Icons.has('save') && !Icons.has('khong-he-ton-tai-dau'));

// ---------- 6. XSS WALL: Icons.msg() must escape server text ----------
// The most dangerous place for the whole migration to break.
const hostile = '<img src=x onerror="alert(1)">';
const message = Icons.msg('triangle-alert', hostile);
check('msg(): raw HTML tags do not get through', !contains(message, '<img src=x'));
check('msg(): angle brackets are escaped', contains(message, '&lt;img'));
check('msg(): quotes are escaped', !contains(message, 'onerror="alert(1)"'));
check('msg(): the icon still leads', /^<svg /.test(message));
check('msg(): readable text is kept', contains(Icons.msg('check', 'Đã lưu'), 'Đã lưu'));
check(
  'msg(): an empty/null string does not break it',
  typeof Icons.msg('check', null) === 'string',
);

// The warn/ok shorthands must escape exactly like msg(); about forty call sites go through them.
check('warn(): escapes server text', !contains(Icons.warn(hostile), '<img src=x'));
check('warn(): uses the warning colour', contains(Icons.warn('x'), 'ic-warn'));
check('ok(): escapes server text', !contains(Icons.ok(hostile), '<img src=x'));
check('ok(): uses the success colour', contains(Icons.ok('x'), 'ic-ok'));

// ---------- channel marks ----------
// Meta uses the official logo file, not a hand-drawn stroke, and that file ships with the app.
const metaMark = Icons.kenh('meta');
check(
  'kenh(meta): the official logo file inside the svg box',
  contains(metaMark, 'href="/static/logos/meta.png"') && !contains(metaMark, 'stroke='),
);
check(
  'kenh(meta): the logo file is in the repo',
  fs.existsSync(path.join(repoRoot, 'dashboard/logos/meta.png')),
);
// Zalo is the official mark as well, cut out of its white ground, with no tile.
const zaloMark = Icons.kenh('zalo');
check(
  'kenh(zalo): the official mark on a transparent ground, no white tile',
  contains(zaloMark, 'href="/static/logos/zalo-mark.png"') && !contains(zaloMark, 'fill="#fff"'),
);
// The cut-out is real: a PNG whose header says RGBA (colour type 6 at byte 25), not the white original.
const zaloFile = path.join(repoRoot, 'dashboard/logos/zalo-mark.png');
const zaloPng = fs.existsSync(zaloFile) ? fs.readFileSync(zaloFile) : Buffer.alloc(0);
check(
  'kenh(zalo): the logo file is in the repo, a PNG with an alpha channel',
  zaloPng.length > 33 && zaloPng.toString('latin1', 1, 4) === 'PNG' && zaloPng[25] === 6,
);

// ---------- 7. render() swaps <i data-ic> in static HTML ----------
const placeholder = makeElement('i');
placeholder.setAttribute('data-ic', 'search');
placeholder.setAttribute('class', 'vs-ico');
const parent = {
  replaced: null,
  replaceChild(replacement) {
    this.replaced = replacement;
  },
};
placeholder.parentNode = parent;
iconPlaceholders = [placeholder];
Icons.render(fakeDocument);
const rendered = parent.replaced;
check('render() replaces the <i> with a real svg', rendered && rendered.tagName === 'SVG');
check(
  'render() keeps the existing class so old CSS still applies',
  rendered && contains(rendered.outerHTML, 'vs-ico'),
);
check('render() draws the requested icon', rendered && rendered.outerHTML.length > 60);

if (failed.length) {
  console.log(`\nFAIL - test_icons.mjs: ${failed.length} loi`);
  process.exit(1);
}
console.log('\nOK - test_icons.mjs: tat ca pass');
