/*
 * Shared helper for tests that pin "file A runs before file B" in dashboard/index.html.
 *
 * Since nap-cham.js the big page modules are no longer <script> tags. They are listed inside
 * <script id="naota-lazy"> and run after every eager file (in the background once the page is
 * idle, or when their page opens), in list order. So A runs before B when A is eager and B lazy,
 * when both are eager in that order, or when both are lazy in that order.
 *
 * Not a test itself: without the `test_` prefix the CI loop skips it.
 */
const fs = require('fs');
const path = require('path');

// Lazy files sort after every eager tag by starting their positions here.
const LAZY_BASE = 1e9;
// Each lazy entry is a "/static/..." URL; this many leading characters are dropped.
const STATIC_PREFIX_LENGTH = '/static/'.length;

const pageHtml = (html) =>
  html || fs.readFileSync(path.join(__dirname, '../../dashboard/index.html'), 'utf8');

// "static/x.js", "/static/x.js" and "/x.js" all name dashboard file "x.js".
const bareName = (file) =>
  String(file)
    .replace(/^\/?static\//, '')
    .replace(/^\//, '');

// Where an eager <script>/<link> tag loads `name`, or -1.
function eagerPosition(name, html) {
  const escaped = name.replace(/[.]/g, '\\.');
  const tagPattern = new RegExp(
    '<(?:script src|link rel="stylesheet" href)="/static/' + escaped + '\\?',
  );
  const found = tagPattern.exec(html);
  return found ? found.index : -1;
}

// The order of the lazy files, as bare names, or null when the page has no lazy block.
function lazyOrder(html) {
  const block = /<script id="naota-lazy" type="application\/json">([\s\S]*?)<\/script>/.exec(html);
  if (!block) return null;
  const groups = Object.values(JSON.parse(block[1]));
  return groups.flat().map((url) => url.slice(STATIC_PREFIX_LENGTH).split('?')[0]);
}

// Run-order position of a file: eager tags by their offset in index.html, lazy files after all
// of them in list order, -1 when the page does not load it.
function viTri(file, html) {
  const page = pageHtml(html);
  const name = bareName(file);
  const eager = eagerPosition(name, page);
  if (eager >= 0) return eager;
  const lazy = lazyOrder(page);
  if (!lazy) return -1;
  const slot = lazy.indexOf(name);
  return slot < 0 ? -1 : LAZY_BASE + slot;
}

// Whether the page loads the file at all.
function coNap(file, html) {
  return viTri(file, html) >= 0;
}

// Whether the file is one of the lazy modules.
function napCham(file, html) {
  return viTri(file, html) >= LAZY_BASE;
}

// Whether `first` runs before each of `later` (one file or a list); all must be loaded.
function napTruoc(first, later, html) {
  const firstAt = viTri(first, html);
  if (firstAt < 0) return false;
  return [].concat(later).every((other) => {
    const otherAt = viTri(other, html);
    return otherAt >= 0 && firstAt < otherAt;
  });
}

module.exports = { viTri, coNap, napCham, napTruoc };
