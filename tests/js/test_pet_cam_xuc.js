/*
 * Mascot emotions. Loads the REAL pet.js, drives its public API and inspects the eyes it draws.
 *
 *   node tests/js/test_pet_cam_xuc.js
 *
 * Two complaints led here:
 *   1. With the mic on and someone talking, the pet never showed that it HAD caught the voice:
 *      "waiting to hear" and "hearing" used the same eye shape.
 *   2. With the mic off the pet had almost no feelings: a click or a finished answer got nothing.
 * Each reaction is pinned below, together with the most important rule: a reaction must never
 * contradict the real state (jumping for joy mid-sentence, smiling during an error).
 *
 * No em dash characters anywhere in this file.
 */
const fs = require('fs');
const path = require('path');
const ROOT = path.resolve(__dirname, '..', '..');

const failedNames = [];
function check(name, passed, detail) {
  const extra = passed || detail === undefined ? '' : `  [${detail}]`;
  console.log(`${passed ? 'ok   ' : 'FAIL '}${name}${extra}`);
  if (!passed) failedNames.push(name);
}

// A do-nothing DOM element that still remembers its innerHTML.
function stubElement() {
  return {
    _html: '',
    dataset: {},
    hidden: false,
    classList: { add() {}, remove() {}, contains: () => false },
    style: { setProperty() {} },
    setAttribute() {},
    addEventListener() {},
    appendChild() {},
    querySelector: () => stubElement(),
    querySelectorAll: () => [],
    getBoundingClientRect: () => ({ width: 72, height: 72, top: 0, left: 0 }),
    get innerHTML() {
      return this._html;
    },
    set innerHTML(value) {
      this._html = String(value);
    },
  };
}

// ---------- fake time ----------
// Timeouts fire only once tick() moves the clock past their due time (a blink lasts 130 ms, an
// animation is cleared after 900 ms), as in a browser, rather than at once or never.
let now = 1000;
const frameQueue = [];
let timeoutQueue = [];

function scheduleTimeout(callback, ms) {
  timeoutQueue.push({ due: now + (ms || 0), callback });
  return timeoutQueue.length;
}

function fireTimeoutsUntil(time) {
  const due = timeoutQueue.filter((entry) => entry.due <= time);
  timeoutQueue = timeoutQueue.filter((entry) => entry.due > time);
  due.forEach((entry) => entry.callback());
}

// Run ONE pass of the draw loop at time `time`; every pass asks for the next one itself.
function tick(time) {
  now = time;
  fireTimeoutsUntil(time);
  frameQueue.splice(0).forEach((callback) => callback(time));
}

// The pet blinks at RANDOM (every 2.8 to 6 seconds, 130 ms each, reopened by a setTimeout). A
// draw pass can land just as the eyes shut, and then the eyes are two flat lines instead of the
// shape under test. In a browser the blink is over 130 ms later, so here the fake clock moves past
// that span firing ONLY the timeouts (no draw pass) before the eyes are read. Without this the
// test failed at random about once in 400 CI runs.
function waitOutBlink() {
  now += 140;
  fireTimeoutsUntil(now);
}

// ---------- load pet.js into a fake page ----------
const createdElements = [];
const fakeWindow = {
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  addEventListener() {},
  dispatchEvent() {},
  innerWidth: 1280,
  innerHeight: 800,
  naotaTheme: { isLight: () => true, on() {} },
};
const fakeDocument = {
  readyState: 'complete',
  addEventListener() {},
  querySelectorAll: () => [],
  querySelector: () => stubElement(),
  getElementById: () => null,
  body: stubElement(),
  activeElement: null,
  createElement() {
    const element = stubElement();
    // One object per child selector, as in a real DOM, so the test can look at it again later.
    const children = {};
    element.querySelector = (selector) => {
      if (!children[selector]) children[selector] = stubElement();
      return children[selector];
    };
    createdElements.push(element);
    return element;
  },
};
const PAGE_GLOBALS = [
  'window',
  'document',
  'localStorage',
  'fetch',
  'requestAnimationFrame',
  'cancelAnimationFrame',
  'performance',
  'CustomEvent',
  'FormData',
  'setTimeout',
  'clearTimeout',
];
const petSource = fs.readFileSync(path.join(ROOT, 'dashboard', 'pet.js'), 'utf8');
new Function(...PAGE_GLOBALS, petSource)(
  fakeWindow,
  fakeDocument,
  { getItem: () => null, setItem() {} },
  () => Promise.reject(new Error('offline')),
  (callback) => {
    frameQueue.push(callback);
    return frameQueue.length;
  },
  () => {},
  { now: () => now },
  function () {},
  function () {
    this.append = () => {};
  },
  scheduleTimeout,
  () => {},
);

const Pet = fakeWindow.NaotaPet;
const petRoot = createdElements[0];
const eyes = () => petRoot.querySelector('.pet-eyes').innerHTML;
const rigTransform = () => petRoot.querySelector('.pet-rig').style.transform;
const RESTING_EYES = /<ellipse rx="7\.2" ry="17\.5"\/>/;

// 1. The mic catches a voice.
Pet.setState('listening');
const waitingEyes = eyes();
Pet.setState('hearing');
check(
  'once a voice is caught the eyes DIFFER from waiting to hear',
  eyes() !== waitingEyes && /rx="9\.6"/.test(eyes()),
);
check('the ring follows the hearing state', petRoot.dataset.state === 'hearing');
Pet.react('nghe');
tick(now + 100);
check(
  'more words caught make the whole face nod a little (scale)',
  /scale\(/.test(rigTransform() || ''),
  rigTransform(),
);

// 2. Thinking turns into writing when the answer starts flowing.
Pet.setState('thinking');
Pet.react('viet');
check(
  'the answer flowing in switches to writing',
  petRoot.dataset.state === 'writing' && /cy="7"/.test(eyes()),
);
Pet.setState('idle');
Pet.react('viet');
check("'viet' changes nothing when the pet is not thinking", petRoot.dataset.state === 'idle');

// 2b. A long think eventually shows the straining >< eyes.
Pet.setState('idle');
Pet.setState('thinking');
const isStraining = () => /M-8 -9 L6 0 L-8 9/.test(eyes()) && /M8 -9 L-6 0 L8 9/.test(eyes());
let strained = false;
for (let pass = 0; pass < 40 && !strained; pass++) {
  tick(now + 200);
  strained = isStraining();
}
check('a long enough think reaches the straining >< eyes', strained);
check(
  'and sets data-mat=gang so CSS can shake the body',
  petRoot.dataset.mat === 'gang',
  petRoot.dataset.mat,
);

// 3. The answer is done.
Pet.setState('speaking');
const speakingEyes = eyes();
Pet.react('xong');
check(
  'no jump while READING aloud (never cut into a sentence being spoken)',
  eyes() === speakingEyes && !petRoot.dataset.anim,
);
Pet.setState('idle');
tick(now + 16);
check(
  'happy only after reading ends: smiling eyes',
  /pet-line/.test(eyes()) && /Q0 -7/.test(eyes()),
  eyes(),
);
check('and one little hop', petRoot.dataset.anim === 'hop', petRoot.dataset.anim);
tick(now + 2000);
waitOutBlink();
check(
  'when the reaction ends it goes back to the true resting state',
  RESTING_EYES.test(eyes()),
  eyes(),
);
Pet.setState('thinking');
Pet.react('xong');
Pet.setState('error');
Pet.setState('idle');
tick(now + 16);
check('an ERROR turn is not happy even after a done signal', !/Q0 -7/.test(eyes()), eyes());

// 4. Reactions to the hand.
Pet.react('click');
const drewFace = eyes() !== '';
if (drewFace) tick(now + 16);
check('a click shows a face and a squish', drewFace && petRoot.dataset.anim === 'squish');
Pet.react('choang');
waitOutBlink();
check('rapid clicks make it dizzy', /M-8 -8 L8 8/.test(eyes()));

// 5. Dozing off when nothing happens.
tick(now + 5000);
Pet.setState('idle');
tick(now + 100000);
check(
  'a long idle stretch puts it to sleep',
  petRoot.dataset.ngu === '1' && /M-9 6 H9/.test(eyes()),
  eyes(),
);
Pet.setState('thinking');
check('work wakes it at once', petRoot.dataset.ngu === undefined);

// 6. The TWO EYES NEVER TOUCH.
// Seen before: tucked against the screen edge, closed eyes became two flat strokes that met as
// one line. Measured on the REAL markup the eye drawer produces, for every shape, tucked in or
// not, at every eye size.

const ALL_STATES = [
  'idle',
  'listening',
  'hearing',
  'thinking',
  'writing',
  'speaking',
  'paused',
  'reconnecting',
  'error',
];
const HAND_REACTIONS = ['click', 'choang', 'thuc', 'xong'];
const EYE_GROUP =
  /<g transform="translate\((-?[\d.]+) -?[\d.]+\)(?: scale\(([\d.]+)\))?">(.*?)<\/g>/g;

// Half width of one eye's drawing, read from its ellipse and its path.
function eyeHalfWidth(inner) {
  let half = 0;
  const ellipse = /<ellipse([^>]*)>/.exec(inner);
  if (ellipse) {
    const cx = +(/cx="(-?[\d.]+)"/.exec(ellipse[1]) || [0, 0])[1];
    const rx = +(/rx="([\d.]+)"/.exec(ellipse[1]) || [0, 0])[1];
    half = Math.abs(cx) + rx;
  }
  const pathData = /d="([^"]+)"/.exec(inner);
  if (pathData) {
    for (const command of pathData[1].match(/[A-Za-z][^A-Za-z]*/g)) {
      const numbers = (command.slice(1).match(/-?[\d.]+/g) || []).map(Number);
      numbers.forEach((value, index) => {
        // x coordinates sit at even positions, and every H argument is an x.
        if (command[0] === 'H' || index % 2 === 0) half = Math.max(half, Math.abs(value));
      });
    }
    if (/pet-line/.test(inner)) half += 3.5;
  }
  return half;
}

// Space between the right edge of the left eye and the left edge of the right eye, or null.
function eyeGap(html) {
  const groups = [...html.matchAll(EYE_GROUP)];
  if (groups.length !== 2) return null;
  const [left, right] = groups;
  const leftScale = +(left[2] || 1);
  const rightScale = +(right[2] || 1);
  return (
    +right[1] - +left[1] - eyeHalfWidth(left[3]) * leftScale - eyeHalfWidth(right[3]) * rightScale
  );
}

let narrowestGap = Infinity;
let narrowestAt = '';
for (const tucked of ['0', '1']) {
  for (const size of [0.8, 1, 1.25, 1.5]) {
    petRoot.dataset.out = tucked;
    Pet.setCfg({ eyeSize: size }, true);
    const measure = (label) => {
      const gap = eyeGap(eyes());
      if (gap === null || gap >= narrowestGap) return;
      narrowestGap = gap;
      narrowestAt = `${label} ra=${tucked} co=${size}`;
    };
    for (const state of ALL_STATES) {
      Pet.setState(state);
      measure(state);
      for (let pass = 0; pass < 6; pass++) {
        tick(now + 700);
        measure(state + '+nhip');
      }
    }
    Pet.setState('idle');
    for (const reaction of HAND_REACTIONS) {
      for (let round = 0; round < 12; round++) {
        Pet.react(reaction);
        measure(reaction);
        tick(now + 1800);
      }
    }
  }
}
check(
  'the eyes stay at least 5 units apart in every shape and size, tucked in or not',
  narrowestGap >= 5,
  narrowestGap.toFixed(1) + ' tại ' + narrowestAt,
);

console.log(failedNames.length ? '\nFAIL: ' + failedNames.join(', ') : '\nTat ca OK');
process.exit(failedNames.length ? 1 : 0);
