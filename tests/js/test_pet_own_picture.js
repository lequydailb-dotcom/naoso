/* The mascot can wear a picture the owner uploads, trimmed to the mascot's outline, and that
   picture can also be the favicon so several Naota tabs are easy to tell apart.

       node tests/js/test_pet_own_picture.js

   The real dashboard/pet.js runs against a stub DOM; the checks read the markup it returns
   and the icon links it adds to <head>:
   - a portrait with a picture is an <image> under a clip path, with no painted eyes; an unsafe
     file name falls back to the painted face;
   - the mascot editor (opts.image set) offers the upload control and, when a picture exists,
     the favicon toggle;
   - the partner avatar editor (no opts.image) is untouched: no extra upload row;
   - faviconHref tracks the picture and the toggle, and unsafe names are never stored. */
const fs = require('fs');
const path = require('path');

const REPO = path.resolve(__dirname, '..', '..');
const failed = [];

function check(label, passed, detail) {
  const suffix = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failed.push(label);
}

// A do-nothing element that remembers attributes and innerHTML.
function stubElement() {
  const element = {
    _html: '',
    disabled: false,
    textContent: '',
    dataset: {},
    attrs: {},
    classList: { add() {}, remove() {}, contains: () => false, toggle() {} },
    style: { setProperty() {} },
    setAttribute(name, value) {
      this.attrs[name] = String(value);
    },
    getAttribute(name) {
      return this.attrs[name] || null;
    },
    addEventListener() {},
    appendChild() {},
    querySelector: () => stubElement(),
    querySelectorAll: () => [],
    get innerHTML() {
      return this._html;
    },
    set innerHTML(markup) {
      this._html = String(markup);
    },
  };
  return element;
}

// <link rel="icon"> elements pet.js puts into <head>, in insertion order.
const headIcons = [];
const fakeHead = {
  querySelector: (selector) => (selector.indexOf('icon') >= 0 ? headIcons[0] || null : null),
  querySelectorAll: () => headIcons.slice(),
  appendChild: (link) => {
    link.parentNode = { removeChild: (gone) => headIcons.splice(headIcons.indexOf(gone), 1) };
    headIcons.push(link);
  },
};

const fakeWindow = {
  NaotaPet: null,
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  addEventListener() {},
  dispatchEvent() {},
  innerWidth: 1280,
  innerHeight: 800,
};

const fakeDocument = {
  documentElement: {
    dataset: { naotaTheme: 'dark' },
    getAttribute: () => 'dark',
    classList: { contains: () => false },
  },
  head: fakeHead,
  body: stubElement(),
  addEventListener() {},
  querySelectorAll: () => [],
  querySelector: () => stubElement(),
  getElementById: () => stubElement(),
  createElement: () => stubElement(),
  createElementNS: () => stubElement(),
};

function loadPet() {
  global.CustomEvent = function () {};
  const globals = {
    window: fakeWindow,
    document: fakeDocument,
    localStorage: { getItem: () => null, setItem() {} },
    navigator: { userAgent: 'node' },
    matchMedia: fakeWindow.matchMedia,
    requestAnimationFrame: () => 0,
    cancelAnimationFrame: () => {},
    getComputedStyle: () => ({ getPropertyValue: () => '' }),
    fetch: () => new Promise(() => {}),
  };
  const code = fs.readFileSync(path.join(REPO, 'dashboard', 'pet.js'), 'utf8');
  new Function(...Object.keys(globals), code)(...Object.values(globals));
  return fakeWindow.NaotaPet;
}

const pet = loadPet();
check('pet.js loads', !!pet);

const PICTURE = '0123456789abcdef0123.webp';
const ICON_URL = '/pet-icon?v=0123456789abcdef0123';
const iconAttrs = () => JSON.stringify(headIcons.map((link) => link.attrs));

function clipIdOf(svg) {
  return svg.match(/petClip\d+/)[0];
}

// ---- still portrait ----
const portrait = pet.previewSvg('star', 'cam', { anh: PICTURE });
check(
  'portrait draws the picture',
  portrait.indexOf('<image href="/avatars/' + PICTURE + '"') >= 0,
  portrait.slice(0, 200),
);
const clipDef = /clipPath id="(petClip\d+)"/;
check(
  'picture is clipped to the shape',
  clipDef.test(portrait) &&
    portrait.indexOf('clip-path="url(#' + portrait.match(clipDef)[1] + ')"') >= 0,
);
check('no drawn eyes over the picture', portrait.indexOf('<ellipse') < 0);
const secondPortrait = pet.previewSvg('circle', 'cam', { anh: PICTURE });
check('each portrait gets its own clip id', clipIdOf(portrait) !== clipIdOf(secondPortrait));
const unsafePortrait = pet.previewSvg('star', 'cam', { anh: '../x"><script>' });
check(
  'bad picture name falls back to the drawn face',
  unsafePortrait.indexOf('<image') < 0 && unsafePortrait.indexOf('<ellipse') >= 0,
);

// ---- mascot editor ----
const withPicture = (extra) => Object.assign(pet.get(), { image: PICTURE }, extra);
const mascotOptions = { size: true, vanh: true, image: true };

const emptyEditor = pet.editorHtml(pet.get(), mascotOptions);
check(
  'mascot editor has the upload button',
  emptyEditor.indexOf('data-pet-upload') >= 0 && emptyEditor.indexOf('data-pet-file') >= 0,
);
check('no tab icon switch before a picture exists', emptyEditor.indexOf('data-pet-favicon') < 0);

const pictureEditor = pet.editorHtml(withPicture(), mascotOptions);
check(
  'tab icon switch shows with a picture, on by default',
  /data-pet-favicon checked/.test(pictureEditor),
);
check(
  'button back to the Naota face shows with a picture',
  pictureEditor.indexOf('data-pet-unimg') >= 0,
);
check(
  'shape picker previews the picture',
  (pictureEditor.match(/<image href="\/avatars\//g) || []).length >= 6,
);

const toggleOffEditor = pet.editorHtml(withPicture({ favicon: false }), { image: true });
check(
  'switch reflects favicon:false',
  toggleOffEditor.indexOf('data-pet-favicon>') >= 0 &&
    !/data-pet-favicon checked/.test(toggleOffEditor),
);

// ---- partner avatar editor stays as it was ----
const partnerEditor = pet.editorHtml(withPicture(), {});
check(
  'partner editor has no mascot upload row',
  partnerEditor.indexOf('data-pet-upload') < 0 && partnerEditor.indexOf('data-pet-favicon') < 0,
);
check('partner editor shape picker keeps the drawn faces', partnerEditor.indexOf('<image') < 0);

// ---- stored config and favicon ----
check('no picture: no tab icon request', pet.faviconHref() === '');

pet.setCfg({ image: PICTURE });
check('picture kept in config', pet.get().image === PICTURE && pet.get().favicon === true);
check('tab icon follows the picture', pet.faviconHref() === ICON_URL, pet.faviconHref());
check(
  'the page icon link was swapped',
  headIcons.length === 2 && headIcons[0].attrs.href === ICON_URL,
  iconAttrs(),
);

pet.setCfg({ favicon: false });
check('switch off: no tab icon', pet.faviconHref() === '');
check(
  'switch off: the tab goes back to the logo',
  headIcons.length === 2 && headIcons[0].attrs.href.indexOf('/brand-logo') === 0,
  iconAttrs(),
);

pet.setCfg({ image: '../../settings.json', favicon: true });
check('junk picture name never reaches the config', pet.get().image === '', pet.get().image);

if (failed.length) {
  console.log('\n' + failed.length + ' FAILED');
  process.exit(1);
}
console.log('\nOK - mascot own picture');
