/* The mascot while THINKING: its eyes must alternate between a sideways glance and two flat
   dashes.

       node tests/js/test_pet_mat_dang_nghi.js

   Why this test runs the real animation instead of grepping source like test_linh_vat.js: the
   behaviour lives inside the requestAnimationFrame loop, and that loop has three exits that can
   silently stop it (prefers-reduced-motion, a hidden tab, and any state other than "thinking").
   A source grep stays green in all three broken cases. So we build the smallest fake DOM that
   pet.js accepts, drive the clock and every frame by hand, and look at what actually gets drawn.

   The Claude session browser cannot show this either: its viewport is hidden, so
   document.hidden is always true and requestAnimationFrame never fires. This file is the only
   place it can be checked.

   No em dash characters anywhere. */
const path = require('path');

const REPO = path.join(__dirname, '..', '..');

const failures = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failures.push(label);
}

// ---- Fake DOM --------------------------------------------------------------------------
// Just enough for pet.js to build its frame and run the draw loop. Each node keeps its
// innerHTML so that at any moment we can read back which shape the EYES are drawn in.
function makeNode() {
  const node = {
    innerHTML: '',
    hidden: false,
    dataset: {},
    childElementCount: 1,
    style: { setProperty() {}, removeProperty() {} },
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    getAttribute: () => null,
    setAttribute() {},
    addEventListener() {},
    appendChild() {},
    focus() {},
    querySelectorAll: () => [],
    getBoundingClientRect: () => ({ top: 0, left: 0, right: 0, bottom: 0, width: 56, height: 56 }),
  };
  node.querySelector = () => node;
  return node;
}

const partSelectors = [
  '.pet-body',
  '.pet-menu',
  '.pet-rig',
  '.pet-ring',
  '.pet-face',
  '.pet-eyes',
  'svg',
];
const parts = Object.fromEntries(partSelectors.map((selector) => [selector, makeNode()]));
const petRoot = makeNode();
petRoot.querySelector = (selector) => parts[selector] || null;

let clockMs = 1000; // fake clock in milliseconds
let pendingFrame = null; // the rAF callback waiting to run
// ONE media query object that the test flips mid-run. pet.js keeps a reference to it from
// init and reads `.matches` every frame, so replacing window.matchMedia later would change
// nothing: an earlier version of this test did exactly that and only believed motion was off.
const reducedMotion = { matches: false, addEventListener() {}, addListener() {} };

function scheduleFrame(callback) {
  pendingFrame = callback;
  return 1;
}
function cancelFrame() {
  pendingFrame = null;
}

global.window = {
  t: (key, fallback) => fallback || key,
  ic: () => '',
  innerWidth: 1280,
  innerHeight: 900,
  matchMedia: () => reducedMotion,
  addEventListener() {},
  dispatchEvent() {},
  requestAnimationFrame: scheduleFrame,
  cancelAnimationFrame: cancelFrame,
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
global.requestAnimationFrame = scheduleFrame;
global.cancelAnimationFrame = cancelFrame;
global.performance = { now: () => clockMs };
global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
// Never answers, so pet.js keeps its default config.
global.fetch = () => new Promise(() => {});
global.CustomEvent = function () {};
global.FormData = function () {
  this.append = function () {};
};

require(path.join(REPO, 'dashboard', 'pet.js'));
const pet = window.NaotaPet;
check('pet.js loads against the fake DOM', !!pet && typeof pet.setState === 'function');

// The eye shape currently drawn. The shapes must be told apart by their own geometry, because
// a BLINK is also a horizontal line: if the thinking pose drew the same path as a blink, there
// would be no way to tell a squinting thinker from a single blink (see EYES in pet.js).
const EYE_SHAPES = [
  ['ellipse', 'glance'],
  ['M-7 -1 H7', 'dashes'], // two flat dashes while thinking
  ['M-9 0 H9', 'blink'], // mid-blink
];
function eyeShape() {
  const markup = parts['.pet-eyes'].innerHTML;
  const hit = EYE_SHAPES.find(([marker]) => markup.indexOf(marker) >= 0);
  return hit ? hit[1] : 'other';
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// Advance the clock and run frames one by one, recording the eye shape after each step.
// Blink frames are dropped from the result: blinks come at their own regular pace and say
// nothing about whether the eyes alternate.
//
// The event loop MUST get a turn between frames (sleep 0): a blink schedules a real 130ms
// setTimeout to open the eyes again, and a purely synchronous loop never lets it run, so the
// blinking flag sticks, the state painter stops drawing and the eyes freeze shut. The first
// version of this test forgot that and "caught" two bugs that did not exist.
async function runFrames(count, stepMs) {
  const shapes = [];
  for (let frame = 0; frame < count; frame++) {
    clockMs += stepMs;
    const callback = pendingFrame;
    pendingFrame = null;
    if (callback) callback(clockMs);
    await sleep(0);
    // Mid-blink, wait for the REAL blink timer before reading. The fake clock jumps 200ms a
    // frame while the blink uses a real 130ms timeout, so reading straight away would let one
    // blink smear across a dozen fake frames and hide the shape being measured.
    if (eyeShape() === 'blink') await sleep(160);
    shapes.push(eyeShape());
  }
  return shapes.filter((shape) => shape !== 'blink');
}

const countOf = (shapes, wanted) => shapes.filter((shape) => shape === wanted).length;
const distinct = (shapes) => new Set(shapes).size;

function switchCount(shapes) {
  let switches = 0;
  for (let i = 1; i < shapes.length; i++) if (shapes[i] !== shapes[i - 1]) switches++;
  return switches;
}

// Length (in frames) of the shortest run of one shape that ended before the sequence did.
function shortestClosedRun(shapes) {
  let current = 1;
  let shortest = 99;
  for (let i = 1; i < shapes.length; i++) {
    if (shapes[i] === shapes[i - 1]) {
      current++;
    } else {
      shortest = Math.min(shortest, current);
      current = 1;
    }
  }
  return shortest;
}

(async () => {
  // ---- 1. Thinking: BOTH shapes must show up ---------------------------------------------
  pet.setState('thinking');
  const thinking = await runFrames(90, 200);
  check(
    'while thinking the eyes sometimes glance (searching memory)',
    countOf(thinking, 'glance') > 0,
  );
  check(
    'while thinking the eyes sometimes become TWO FLAT DASHES',
    countOf(thinking, 'dashes') > 0,
  );
  // It keeps alternating, not one change and done.
  const switches = switchCount(thinking);
  check('alternates several times over 18 seconds (' + switches + ' switches)', switches >= 4);
  // ...but not like a strobe: each shape holds for more than a second.
  const shortest = shortestClosedRun(thinking);
  check(
    'each shape holds longer than a second, no flicker (' + shortest * 0.2 + 's)',
    shortest * 200 >= 1000,
  );

  // ---- 2. Any OTHER state keeps the eyes still -------------------------------------------
  pet.setState('idle');
  check(
    'idle eyes do NOT alternate (only the idle shape)',
    distinct(await runFrames(40, 200)) === 1,
  );
  pet.setState('speaking');
  check('eyes also hold still while answering', distinct(await runFrames(40, 200)) === 1);

  // ---- 3. Entering thinking again starts on the glance, no instant flip ------------------
  pet.setState('thinking');
  const firstMoments = await runFrames(3, 200); // the first 600ms
  check(
    'right after entering thinking the eyes still glance, no immediate switch',
    firstMoments.every((shape) => shape === 'glance'),
  );

  // ---- 4. Reduced motion (prefers-reduced-motion) means no alternating at all ------------
  // The draw loop returns early on that branch, so the eyes must stay put. This is exactly the
  // case a source grep could never catch.
  reducedMotion.matches = true;
  pet.setState('thinking');
  check('with motion reduced the eyes hold still', distinct(await runFrames(40, 200)) === 1);

  if (failures.length) {
    console.log('\nFAIL:', failures.length, failures);
    process.exit(1);
  }
  console.log('\nOK - mascot eyes while thinking');
})();
