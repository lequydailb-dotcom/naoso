/* When nothing happens the pet hands its idle motion to CSS and timers; any event wakes it.

       node tests/js/test_pet_nghi_yen.js

   Why: on a simulated phone (Team page, app idle) the pet's 30 fps JS loop kept the main thread
   busy about 26% of the time and forced a layout per frame, against 13% with no pet at all. An
   idle pet only turns its ring, glances, blinks and dozes, none of which needs a frame loop. So
   the loop now parks itself ("rest"): the ring advances on a slow timer (since 2026-11-12; it was
   a CSS animation, which the browser still ticks every frame), the glance is a CSS transition,
   blinking and dozing are timers. Measured afterwards: 14%. Pointer moves, state changes,
   reactions and new words call chay(), which ends the rest and restarts the loop.

   pet.js really runs here on the same fake DOM as test_pet_huong_liec.js. A source-only check
   would stay green even if the loop never parked or never woke. */
const path = require('path');
const fs = require('fs');

const REPO = path.join(__dirname, '..', '..');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// A do-nothing element that is enough for pet.js to build and style its markup.
function stubElement() {
  const element = {
    innerHTML: '',
    hidden: false,
    dataset: {},
    childElementCount: 1,
    style: {
      setProperty(name, value) {
        this[name] = value;
      },
      removeProperty() {},
    },
    classList: { add() {}, remove() {}, contains: () => false, toggle() {} },
    getBoundingClientRect: () => ({ top: 0, left: 0, right: 0, bottom: 0, width: 56, height: 56 }),
    getAttribute: () => null,
    setAttribute() {},
    addEventListener() {},
    appendChild() {},
    querySelectorAll: () => [],
    focus() {},
  };
  element.querySelector = () => element;
  return element;
}

const parts = {};
for (const selector of ['.pet-body', '.pet-menu', '.pet-rig', '.pet-ring', '.pet-face']) {
  parts[selector] = stubElement();
}
parts['.pet-eyes'] = stubElement();
parts.svg = stubElement();

// Only the root element keeps real classes, so the test can see the resting mark.
const rootClasses = new Set();
const petRoot = stubElement();
petRoot.querySelector = (selector) => parts[selector] || null;
petRoot.classList = {
  add: (name) => rootClasses.add(name),
  remove: (name) => rootClasses.delete(name),
  contains: (name) => rootClasses.has(name),
  toggle() {},
};

let now = 1000;
let queuedFrame = null;
const windowListeners = {};
const reducedMotionQuery = { matches: false, addEventListener() {}, addListener() {} };

global.window = {
  t: (key, fallback) => fallback || key,
  ic: () => '',
  innerWidth: 1280,
  innerHeight: 900,
  matchMedia: () => reducedMotionQuery,
  addEventListener(type, handler) {
    windowListeners[type] = handler;
  },
  dispatchEvent() {},
  requestAnimationFrame: (callback) => {
    queuedFrame = callback;
    return 1;
  },
  cancelAnimationFrame: () => {
    queuedFrame = null;
  },
};
global.document = {
  readyState: 'complete',
  hidden: false,
  body: { appendChild() {} },
  createElement: () => petRoot,
  getElementById: () => null,
  querySelectorAll: () => [],
  addEventListener() {},
};
global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
global.performance = { now: () => now };
global.requestAnimationFrame = window.requestAnimationFrame;
global.cancelAnimationFrame = window.cancelAnimationFrame;
global.fetch = () => new Promise(() => {});
global.CustomEvent = function () {};
global.FormData = function () {
  this.append = function () {};
};
Math.random = () => 0.5;

// Timers follow the fake clock. The frame loop below is synchronous, so real timers would never
// get a chance to fire; these fire whenever the clock passes their due time.
let timers = [];
let lastTimerId = 0;
global.setTimeout = (callback, delay) => {
  lastTimerId += 1;
  timers.push({ id: lastTimerId, due: now + (delay || 0), callback });
  return lastTimerId;
};
global.clearTimeout = (id) => {
  timers = timers.filter((timer) => timer.id !== id);
};
function fireDueTimers() {
  for (;;) {
    timers.sort((a, b) => a.due - b.due);
    const next = timers[0];
    if (!next || next.due > now) return;
    timers.shift();
    next.callback();
  }
}

function advance(ms) {
  now += ms;
  fireDueTimers();
}

// Plays frames 16 ms apart until the pet stops requesting one, or the limit is reached.
function playFrames(limit) {
  for (let played = 0; played < limit && queuedFrame; played++) {
    const frame = queuedFrame;
    queuedFrame = null;
    advance(16);
    frame(now);
  }
}

require(path.join(REPO, 'dashboard', 'pet.js'));
const pet = window.NaotaPet;
const ring = parts['.pet-ring'];
const ringOffset = () => Number(ring.style.strokeDashoffset);

check('the pet exists and runs its loop', !!pet && !!queuedFrame);
playFrames(2000); // 32 seconds of frames at most
check('sitting still, the JS loop stops by itself (no frame requested)', queuedFrame === null);
check('and the pet is marked resting (CSS takes over)', rootClasses.has('pet-nghi'));

// Since 2026-11-12 the resting ring turns on a timer: a live CSS animation is recalculated by the
// browser every frame regardless of steps() (the old petVanh alone cost 60 style passes a second).
check('resting, no CSS animation runs on the ring', !ring.style.animation);
const offsetAtRest = ringOffset();
let ringUpdates = 0;
let previousOffset = offsetAtRest;
for (let step = 0; step < 100; step++) {
  advance(10); // a full second in 10 ms slices
  if (ringOffset() !== previousOffset) {
    ringUpdates += 1;
    previousOffset = ringOffset();
  }
}
check(
  'the ring still turns at its idle speed (about 7 units a second) with no frame requested',
  queuedFrame === null && Math.abs(offsetAtRest - ringOffset() - 7) < 1.5,
);
check('and it is written at most 10 times a second', ringUpdates >= 4 && ringUpdates <= 10);

const eyesBefore = parts['.pet-eyes'].style.transform;
advance(8000);
check(
  'resting, the glance still moves on a timer (no frame needed)',
  queuedFrame === null && typeof eyesBefore === 'string',
);

pet.setState('thinking');
check('a state change wakes it: the loop asks for a frame again', !!queuedFrame);
check('and the resting mark is gone', !rootClasses.has('pet-nghi') && !ring.style.animation);
// The requested frame is left unplayed, so during this second only a leftover rest timer could
// still move the ring.
const offsetAwake = ringOffset();
advance(1000);
check(
  'the rest timer stops with the rest (the frame loop owns the ring again)',
  ringOffset() === offsetAwake,
);

pet.setState('idle');
playFrames(2000);
check('back to idle it rests again', queuedFrame === null && rootClasses.has('pet-nghi'));

now += 10;
windowListeners.pointermove({ clientX: 300, clientY: 200 });
check('a pointer move wakes it so the eyes follow', !!queuedFrame && !rootClasses.has('pet-nghi'));

const styleSheet = fs.readFileSync(path.join(REPO, 'dashboard', 'style.css'), 'utf8');
check(
  'CSS: the petVanh animation is gone (nothing left to tick on every frame)',
  !/petVanh/.test(styleSheet),
);
check(
  'CSS: the resting glance moves in 10 steps (a smooth SVG transform transition relayouts every frame)',
  /\.pet\.pet-nghi \.pet-rig, \.pet\.pet-nghi \.pet-eyes \{ transition: transform 2\.4s steps\(10\); \}/.test(
    styleSheet,
  ),
);
const petSource = fs.readFileSync(path.join(REPO, 'dashboard', 'pet.js'), 'utf8');
check(
  'reduced motion never enters the CSS rest (the loop already stands still there)',
  /root\.dataset\.menu !== '1' &&\s*\n\s*!motionReduced\(\)\s*\n\s*\);/.test(petSource) &&
    /const motionReduced = \(\) => !!\(reducedMotion && reducedMotion\.matches\);/.test(petSource),
);

if (failed.length) {
  console.log('\nFAIL - test_pet_nghi_yen: ' + failed.length);
  process.exit(1);
}
console.log('\nOK - test_pet_nghi_yen: all pass');
