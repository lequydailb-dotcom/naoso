/* Drives the real lightbox touch handlers from chat-render.js on a bare-bones fake DOM,
   so pinch, pan and the actual-size mode can be checked without a browser. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

function fakeClassList() {
  const active = new Set();
  return {
    add: (name) => active.add(name),
    remove: (name) => active.delete(name),
    contains: (name) => active.has(name),
    toggle: (name, force) => {
      const turnOn = force === undefined ? !active.has(name) : force;
      if (turnOn) active.add(name);
      else active.delete(name);
    },
  };
}

// A node that records the last listener per event name, plus any extra fields given.
function fakeNode(fields = {}) {
  const listeners = {};
  const base = {
    listeners,
    style: {},
    classList: fakeClassList(),
    addEventListener(eventName, handler) {
      listeners[eventName] = handler;
    },
    closest() {
      return null;
    },
  };
  return Object.assign(base, fields);
}

const picture = fakeNode({ offsetWidth: 200, offsetHeight: 200 });
const viewport = fakeNode({
  clientWidth: 300,
  clientHeight: 300,
  scrollLeft: 0,
  scrollTop: 0,
  getBoundingClientRect() {
    return { left: 0, top: 0 };
  },
});
const caption = fakeNode();
const partsBySelector = { '.nt-lb-img': picture, '.nt-lb-khung': viewport, '.nt-lb-ten': caption };
const overlay = fakeNode({
  querySelector(selector) {
    return partsBySelector[selector];
  },
  contains(node) {
    return node === picture || node === viewport || node === caption;
  },
  remove() {},
});

let clock = 1000;
const fakeWindow = { t: (key) => key, ic: () => '', addEventListener() {} };
const zeroPadding = {
  paddingLeft: '0px',
  paddingRight: '0px',
  paddingTop: '0px',
  paddingBottom: '0px',
};
const context = {
  window: fakeWindow,
  document: {
    body: fakeNode({ appendChild() {} }),
    createElement() {
      return overlay;
    },
    addEventListener() {},
  },
  history: { pushState() {}, back() {} },
  getComputedStyle: () => zeroPadding,
  Date: { now: () => clock },
  console,
};
const rendererPath = path.join(__dirname, '../../dashboard/chat-render.js');
vm.runInNewContext(fs.readFileSync(rendererPath, 'utf8'), context);
fakeWindow.NaotaLightbox.open('data:image/png;base64,AA==', 'ảnh thử');

let defaultsBlocked = 0;
// Fires a touch event on the viewport; each finger is an [x, y] pair.
function fireTouch(eventName, fingers) {
  viewport.listeners[eventName]({
    touches: fingers.map(([x, y]) => ({ clientX: x, clientY: y })),
    preventDefault() {
      defaultsBlocked++;
    },
  });
}
function clickPicture() {
  picture.listeners.click({ stopPropagation() {}, preventDefault() {} });
}
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) process.exitCode = 1;
}

// Two fingers spreading from 100px apart to 200px apart doubles the zoom.
const pinchStart = [
  [100, 150],
  [200, 150],
];
fireTouch('touchstart', pinchStart);
fireTouch('touchmove', [
  [50, 150],
  [250, 150],
]);
check(
  'spreading fingers zooms the picture 2x instead of the page',
  picture.style.transform.includes('scale(2)') &&
    overlay.classList.contains('pinch') &&
    defaultsBlocked >= 2,
);
// The browser fires a click after the pinch; it must not switch on actual-size mode.
clickPicture();
check(
  'click left over from the pinch does not enter actual size',
  !overlay.classList.contains('that'),
);

// Lifting one finger leaves a one-finger drag that pans the zoomed picture.
fireTouch('touchend', [[150, 150]]);
fireTouch('touchmove', [[190, 150]]);
check(
  'one finger pans the zoomed picture',
  picture.style.transform.includes('translate(40px, 0px)'),
);

// Pinching back in to half the distance returns to fit-to-screen.
fireTouch('touchend', []);
fireTouch('touchstart', pinchStart);
fireTouch('touchmove', [
  [125, 150],
  [175, 150],
]);
check(
  'pinching in returns to fit-to-screen',
  picture.style.transform === '' && !overlay.classList.contains('pinch'),
);

// A real click later turns on actual size, where a drag scrolls the viewport instead.
clock += 500;
clickPicture();
fireTouch('touchstart', [[150, 150]]);
fireTouch('touchmove', [[100, 150]]);
check(
  'actual-size mode still scrolls with a finger',
  overlay.classList.contains('that') && viewport.scrollLeft === 50,
);

if (!process.exitCode) console.log('\nOK - test_lightbox_gesture_dom: all passed');
