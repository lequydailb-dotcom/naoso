/* Changing the logo must update the BROWSER TAB ICON right away.

       node tests/js/test_favicon_theo_logo.js

   The bug: after uploading a custom logo, the pictures inside the page changed at once but the icon
   on the browser tab kept showing the old image.

   Two things got in the way, both in the browser rather than on the server:

     1. The server's `/favicon.ico` and `/brand-logo` ALREADY return the current logo. But index.html
        points at `/brand-logo?v=<app version>`, and that `v` only changes with a new app release.
        Uploading another image leaves the URL unchanged, so the browser has no reason to refetch.
     2. After an upload, the logo refresh only walked the <img> tags and never touched <link rel=icon>.

   This test CUTS the real refresh function out of branding.js and runs it against a fake <head>, rather
   than grepping the source: a text check stays green when the function uses the wrong variable or runs
   steps in the wrong order (exactly what left the mascot Settings page blank the same day). */
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');
const readDashboard = (name) => fs.readFileSync(path.join(repoRoot, 'dashboard', name), 'utf8');

const failed = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failed.push(label);
}

// ---------- a fake <head> that is enough to follow link tags coming and going ----------
function makeLink(rel, href) {
  const attributes = { rel: rel || '', href: href || '' };
  const link = {
    tagName: 'LINK',
    parentNode: null,
    _at: attributes,
    setAttribute: (name, value) => {
      attributes[name] = String(value);
    },
    getAttribute: (name) => (name in attributes ? attributes[name] : null),
  };
  for (const name of ['rel', 'href']) {
    Object.defineProperty(link, name, {
      get: () => attributes[name],
      set: (value) => {
        attributes[name] = String(value);
      },
    });
  }
  return link;
}

function makeHead(initialLinks) {
  const head = { con: [] };
  head.appendChild = (link) => {
    link.parentNode = head;
    head.con.push(link);
    return link;
  };
  head.removeChild = (link) => {
    head.con = head.con.filter((child) => child !== link);
    link.parentNode = null;
    return link;
  };
  // Only selectors of the form link[rel="..."], possibly several joined by commas, are needed.
  head.querySelectorAll = (selector) => {
    const wanted = (selector.match(/rel="([^"]+)"/g) || []).map((part) => part.slice(5, -1));
    return head.con.filter((link) => wanted.includes(link.getAttribute('rel')));
  };
  initialLinks.forEach(head.appendChild);
  return head;
}

// Return the body of the function whose declaration starts with `signature`, by brace matching.
function functionBody(source, signature) {
  const declaredAt = source.indexOf(signature);
  if (declaredAt < 0) return null;
  const open = source.indexOf('{', declaredAt);
  let depth = 0;
  let close = open;
  for (; close < source.length; close++) {
    if (source[close] === '{') depth++;
    else if (source[close] === '}' && --depth === 0) break;
  }
  return source.slice(open + 1, close);
}

const brandingJs = readDashboard('branding.js');
const indexHtml = readDashboard('index.html');

// ---------- 0. index.html still declares both icon tags pointing at the logo ----------
check(
  'index.html declares <link rel=icon> pointing at /brand-logo',
  /<link rel="icon" href="\/brand-logo/.test(indexHtml),
);
check(
  'index.html declares apple-touch-icon pointing at /brand-logo',
  /<link rel="apple-touch-icon" href="\/brand-logo/.test(indexHtml),
);

// ---------- 1. RUN the real refresh ----------
const refreshBody = functionBody(brandingJs, 'function refreshLogos(custom) {');
const swapBody = functionBody(brandingJs, 'function swapFavicon(href) {');
check(
  'refreshLogos and swapFavicon extracted from branding.js',
  refreshBody != null && swapBody != null,
);

const OLD_LOGO = '/brand-logo?v=5';
const MANIFEST = '/static/manifest.json?v=2';
const head = makeHead([
  makeLink('icon', OLD_LOGO),
  makeLink('apple-touch-icon', OLD_LOGO),
  makeLink('manifest', MANIFEST),
]);
const pageImages = [{ src: OLD_LOGO }, { src: OLD_LOGO }];
const fakeDocument = {
  head,
  querySelectorAll: () => pageImages,
  createElement: (tag) => (tag === 'link' ? makeLink('', '') : {}),
};

const script =
  'function swapFavicon(href) {' +
  swapBody +
  '}\n' +
  'function refreshLogos(custom) {' +
  refreshBody +
  '}\n' +
  'refreshLogos(true);';
let thrown = null;
try {
  new Function('document', 'window', script)(fakeDocument, {});
} catch (error) {
  thrown = error;
}
check(
  'the refresh RUNS without throwing',
  thrown === null,
  thrown && thrown.constructor.name + ': ' + thrown.message,
);

// ---------- 2. what the <head> looks like afterwards ----------
const ICON_RELS = ['icon', 'apple-touch-icon'];
const iconLinks = head.con.filter((link) => ICON_RELS.includes(link.getAttribute('rel')));
const iconRels = iconLinks.map((link) => link.getAttribute('rel'));
check(
  'still exactly two icon tags (one icon, one apple-touch-icon)',
  iconLinks.length === 2 && new Set(iconRels).size === 2,
  iconRels.join(', '),
);

const FRESH_LOGO = /^\/brand-logo\?v=\d{10,}$/;
const iconHrefs = iconLinks.map((link) => link.getAttribute('href'));
check(
  'both icon tags now point at a NEW URL, no longer ?v=5',
  iconHrefs.every((href) => FRESH_LOGO.test(href)),
  iconHrefs.join(', '),
);
check(
  'the OLD icon tags are removed, not left behind in the head',
  !head.con.some((link) => link.getAttribute('href') === OLD_LOGO),
  head.con.map((link) => link.getAttribute('rel') + '=' + link.getAttribute('href')).join(' | '),
);
check(
  'the manifest tag is NOT touched',
  head.con.some(
    (link) => link.getAttribute('rel') === 'manifest' && link.getAttribute('href') === MANIFEST,
  ),
);
check(
  'logo images in the page are still refreshed as before',
  pageImages.every((image) => FRESH_LOGO.test(image.src)),
  pageImages.map((image) => image.src).join(', '),
);
check('images and icons share the SAME cache-busting value', pageImages[0].src === iconHrefs[0]);

console.log(failed.length ? '\nFAIL: ' + failed.join(', ') : '\nTat ca OK');
process.exit(failed.length ? 1 : 0);
