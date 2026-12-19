/* While the pet is not following the pointer, its idle glance must point INTO the screen.

       node tests/js/test_pet_huong_liec.js

   Docked on the RIGHT edge it looks LEFT; docked on the LEFT edge it looks RIGHT. The glance used
   to be a constant that was always positive (NGHI_X), so a pet on the right edge stared off past
   the border, as if it had turned its back on the page.

   Why this runs pet.js for real instead of grepping it: the direction only appears after the
   requestAnimationFrame loop has eased toward its target, and that loop has three silent exits
   (prefers-reduced-motion, hidden tab, pointer moved in the last 1.6 seconds). A source grep
   stays green through all three. The fake DOM follows test_pet_mat_dang_nghi.js. */
const path = require('path');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

const noop = () => {};
const returnsNull = () => null;
const returnsEmpty = () => [];

// A do-nothing element with just the surface pet.js touches.
function makeStubElement() {
  const element = {
    innerHTML: '',
    hidden: false,
    dataset: {},
    childElementCount: 1,
    style: { setProperty: noop, removeProperty: noop },
    classList: { add: noop, remove: noop, toggle: noop, contains: () => false },
    setAttribute: noop,
    getAttribute: returnsNull,
    addEventListener: noop,
    appendChild: noop,
    focus: noop,
    querySelectorAll: returnsEmpty,
    getBoundingClientRect: () => ({ width: 56, height: 56, top: 0, left: 0, right: 0, bottom: 0 }),
  };
  element.querySelector = () => element;
  return element;
}

const partSelectors = ['.pet-body', '.pet-menu', '.pet-rig', '.pet-ring', '.pet-face', '.pet-eyes'];
const parts = Object.fromEntries(partSelectors.map((selector) => [selector, makeStubElement()]));
parts.svg = makeStubElement();
const petRoot = makeStubElement();
petRoot.querySelector = (selector) => parts[selector] || null;

// Manual clock and a single pending animation frame that the test fires itself.
const clock = { now: 1000, pendingFrame: null };
const reducedMotion = { matches: false, addEventListener: noop, addListener: noop };
function scheduleFrame(callback) {
  clock.pendingFrame = callback;
  return 1;
}
function dropFrame() {
  clock.pendingFrame = null;
}

Object.assign(globalThis, {
  window: {
    t: (key, fallback) => fallback || key,
    ic: () => '',
    innerWidth: 1280,
    innerHeight: 900,
    matchMedia: () => reducedMotion,
    addEventListener: noop,
    dispatchEvent: noop,
    requestAnimationFrame: scheduleFrame,
    cancelAnimationFrame: dropFrame,
  },
  document: {
    readyState: 'complete',
    hidden: false,
    createElement: () => petRoot,
    getElementById: returnsNull,
    addEventListener: noop,
    body: { appendChild: noop },
    querySelectorAll: returnsEmpty,
  },
  localStorage: { getItem: returnsNull, setItem: noop, removeItem: noop },
  performance: { now: () => clock.now },
  requestAnimationFrame: scheduleFrame,
  cancelAnimationFrame: dropFrame,
  // Never answers, so the config the pet already holds stays in place.
  fetch: () => new Promise(noop),
  CustomEvent: function () {},
  FormData: function () {
    this.append = noop;
  },
});

// Pin Math.random before pet.js loads. The glance target is nghiX() + (Math.random() * 2 - 1) *
// 0.17, so with real randomness each phase below ends somewhere else and the "flip right away"
// measurement in step 3 sometimes crossed its mark and sometimes stopped just short: about 3 red
// runs in 150. Exactly 0.5 zeroes the noise term, the target equals the resting pose and the two
// edges become mirror images, which is what lets the flip distance be measured. The size of the
// wandering noise is not what this file guards, so nothing is lost.
Math.random = () => 0.5;

require(path.join(__dirname, '..', '..', 'dashboard', 'pet.js'));
const Pet = window.NaotaPet;
check('pet.js nạp được với DOM giả', !!Pet && typeof Pet.setCfg === 'function');

// Current horizontal eye offset in viewBox px, read from the drawn transform. Negative = left.
function eyeOffsetX() {
  const transform = parts['.pet-eyes'].style.transform || '';
  const found = /translate\(([-\d.]+)px/.exec(transform);
  return found ? Number(found[1]) : null;
}

// Advance the clock 200ms per frame and fire that frame. pet.js caps dt at 0.05s, so the idle
// ease (time constant 1/1.2 s) needs plenty of frames to settle.
async function runFrames(frameCount) {
  for (let frame = 0; frame < frameCount; frame++) {
    clock.now += 200;
    const callback = clock.pendingFrame;
    clock.pendingFrame = null;
    if (callback) callback(clock.now);
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
  return eyeOffsetX();
}

// Fraction of the way from `start` to `target` that `reached` has covered.
function shareTravelled(start, reached, target) {
  return reached === null ? 0 : (start - reached) / (start - target);
}

(async () => {
  // ---- 1. Right edge (the default) glances left ----
  check('mặc định pet nép mép phải', Pet.get().side === 'right');
  const onRight = await runFrames(140);
  check(
    'nép mép phải thì nhìn sang TRÁI, vào trong màn hình (x=' + onRight + ')',
    onRight !== null && onRight < -1,
  );

  // ---- 2. Left edge glances right ----
  Pet.setCfg({ side: 'left' });
  const onLeft = await runFrames(140);
  check(
    'nép mép trái thì nhìn sang PHẢI, vào trong màn hình (x=' + onLeft + ')',
    onLeft !== null && onLeft > 1,
  );

  // ---- 3. Switching edge turns the eyes at once ----
  // An idle wander lasts 3.6 to 6.8 seconds. Without picking a new target on the switch, a pet
  // just dropped on the other edge keeps staring outward for seconds and looks stuck.
  // Progress is measured as the share of the distance from where the eyes are (onLeft) to the
  // mirrored pose of the other edge, not as a bare "went below zero". The readings are mid-ease
  // values and 3 clock seconds only integrate 0.75 s (dt capped at 0.05s), so zero sits right at
  // the point the eyes reach. "More than half the distance" is just as strict as the old mark.
  const mirroredTarget = -onLeft; // the two edges mirror each other, see nghiX()
  Pet.setCfg({ side: 'right' });
  const afterOneFrame = await runFrames(1);
  const firstFrameShare = shareTravelled(onLeft, afterOneFrame, mirroredTarget);
  check(
    'đổi mép thì ngay khung hình đầu mắt đã xê dịch về mép kia (' +
      (firstFrameShare * 100).toFixed(2) +
      '% quãng)',
    firstFrameShare > 0.02,
  );
  const afterThreeSeconds = await runFrames(14); // 3 s in total, shorter than one wander
  const threeSecondShare = shareTravelled(onLeft, afterThreeSeconds, mirroredTarget);
  check(
    'trong 3 giây mắt đi được quá nửa quãng sang mép kia (x=' +
      afterThreeSeconds +
      ', ' +
      (threeSecondShare * 100).toFixed(1) +
      '% quãng)',
    threeSecondShare > 0.5,
  );

  // ---- 4. Reduced motion freezes the eyes ----
  // One of the three early exits of the draw loop, and one a source grep can never catch.
  reducedMotion.matches = true;
  const frozenAt = eyeOffsetX();
  await runFrames(10);
  check('tắt hiệu ứng (prefers-reduced-motion) thì mắt đứng yên', eyeOffsetX() === frozenAt);

  if (failed.length) {
    console.log('\nFAIL:', failed.length, failed);
    process.exit(1);
  }
  console.log('\nOK - hướng liếc của linh vật');
})();
