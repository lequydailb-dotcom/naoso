/* The pet's still portrait must always show BOTH eyes, inside the frame.

       node tests/js/test_pet_chan_dung_hai_mat.js

   chanDung() draws every face of Naota that does not move: the shape and eye-size pickers on the
   Pet page, the mark that replaces the logo in the sidebar, and the assistant avatar. One bug
   there breaks all four.

   Why this renders for real instead of grepping: an older version rounded the eye spacing with
   toFixed() while computing it, which made it a STRING. The left eye used subtraction, so
   JavaScript turned it back into a number and it came out right. The right eye used addition,
   and adding a string concatenates: cx jumped from 191 to 17615, far outside the frame. Every
   portrait was left with one eye and looked lopsided rather than broken. The source still read
   fine (two ellipse calls were there); only measuring the drawn coordinates caught it. */
const path = require('path');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// ---- Fake DOM, built the same way as in test_pet_huong_liec.js ----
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

// No animation loop is needed for still portraits, so frames are never scheduled.
const fakeWindow = {
  t: (key, fallback) => fallback || key,
  ic: () => '',
  innerWidth: 1280,
  innerHeight: 900,
  matchMedia: () => ({ matches: false, addEventListener: noop, addListener: noop }),
  addEventListener: noop,
  dispatchEvent: noop,
  requestAnimationFrame: () => 1,
  cancelAnimationFrame: noop,
};
Object.assign(globalThis, {
  window: fakeWindow,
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
  performance: { now: () => 1000 },
  requestAnimationFrame: fakeWindow.requestAnimationFrame,
  cancelAnimationFrame: fakeWindow.cancelAnimationFrame,
  // Never resolves, so pet.js keeps the config it starts with.
  fetch: () => new Promise(noop),
  CustomEvent: function () {},
  FormData: function () {
    this.append = noop;
  },
});

require(path.join(__dirname, '..', '..', 'dashboard', 'pet.js'));
const Pet = window.NaotaPet;
check('pet.js nạp được với DOM giả', !!Pet && typeof Pet.previewSvg === 'function');

// Every eye drawn in a portrait as {cx, cy, rx, ry}.
function eyesIn(svg) {
  const ellipse = /<ellipse cx="([-\d.]+)" cy="([-\d.]+)" rx="([-\d.]+)" ry="([-\d.]+)"/g;
  return Array.from(svg.matchAll(ellipse), (found) => {
    const [cx, cy, rx, ry] = found.slice(1, 5).map(Number);
    return { cx, cy, rx, ry };
  });
}

// The portrait frame from its viewBox. Read rather than hard-coded: framed and unframed portraits
// use different boxes, and either may change later.
function frameOf(svg) {
  const found = /viewBox="([-\d.]+) ([-\d.]+) ([-\d.]+) ([-\d.]+)"/.exec(svg);
  if (!found) return null;
  const [left, top, width, height] = found.slice(1, 5).map(Number);
  return { left, top, right: left + width, bottom: top + height };
}

// What is wrong with one eye inside a frame, or null when it fits.
function eyeProblem(eye, frame) {
  // The whole eye, not just its centre, has to fit; an eye pushed out disappears without error.
  if (!Number.isFinite(eye.cx) || !Number.isFinite(eye.cy)) return 'toạ độ không phải số';
  if (eye.cx - eye.rx < frame.left || eye.cx + eye.rx > frame.right) {
    return 'ra ngoài khung (cx=' + eye.cx + ')';
  }
  if (eye.cy - eye.ry < frame.top || eye.cy + eye.ry > frame.bottom) {
    return 'tràn trên/dưới (cy=' + eye.cy + ')';
  }
  return null;
}

const shapes = Object.keys(Pet.shapes());
const eyeSizes = Object.keys(Pet.eyeSizes());
check('có đủ hình dáng để soi (' + shapes.length + ')', shapes.length >= 6);
check('có đủ cỡ mắt để soi (' + eyeSizes.length + ')', eyeSizes.length >= 3);

// ---- 1. Every shape, eye size and frame style: exactly two eyes, apart, inside the frame ----
const problems = [];
for (const shape of shapes) {
  for (const eyeSize of eyeSizes) {
    for (const framed of [false, true]) {
      const label = shape + '/' + eyeSize + (framed ? '/có vành' : '');
      const svg = Pet.previewSvg(shape, 'amber', { mat: 'den', coMat: eyeSize, vanh: framed });
      const eyes = eyesIn(svg);
      const frame = frameOf(svg);
      if (eyes.length !== 2) {
        problems.push(label + ': có ' + eyes.length + ' mắt');
        continue;
      }
      if (!frame) {
        problems.push(label + ': không đọc được viewBox');
        continue;
      }
      eyes.forEach((eye, index) => {
        const problem = eyeProblem(eye, frame);
        if (problem) problems.push(label + ': mắt ' + index + ' ' + problem);
      });
      // The two eyes must stay apart instead of merging into one smear.
      const [first, second] = eyes;
      if (Math.abs(first.cx - second.cx) <= first.rx + second.rx) {
        problems.push(label + ': hai mắt chồng lên nhau');
      }
    }
  }
}
check(
  'mọi chân dung đều đủ hai mắt, rời nhau, nằm trong khung' +
    (problems.length ? ' -> ' + problems.slice(0, 6).join('; ') : ''),
  problems.length === 0,
);

// ---- 2. The eyes match each other: same size, same height ----
{
  const eyes = eyesIn(Pet.previewSvg('circle', 'amber', { mat: 'den' }));
  check(
    'hai mắt cùng cỡ và cùng độ cao',
    eyes.length === 2 &&
      eyes[0].rx === eyes[1].rx &&
      eyes[0].ry === eyes[1].ry &&
      eyes[0].cy === eyes[1].cy,
  );
}

// ---- 3. A bigger eye size really grows the eyes and widens the gap ----
{
  const measure = (eyeSize) => {
    const [left, right] = eyesIn(Pet.previewSvg('star', 'amber', { mat: 'den', coMat: eyeSize }));
    return { radius: left.rx, halfGap: Math.abs(right.cx - left.cx) / 2 };
  };
  const normal = measure('thuong');
  const big = measure('to');
  const huge = measure('rat_to');
  check('mắt to dần theo cỡ đã chọn', normal.radius < big.radius && big.radius < huge.radius);
  check('khoảng cách hai mắt nới theo', normal.halfGap < big.halfGap && big.halfGap < huge.halfGap);
  // The gap grows less than the eyes do; at the same rate the eyes drift out to the temples.
  check('nới ít hơn mức mắt phình', huge.halfGap / normal.halfGap < huge.radius / normal.radius);
}

// ---- 4. The assistant avatar keeps NORMAL eyes whatever the pet uses ----
{
  Pet.setCfg({ eyeSize: 'rat_to' });
  const avatarEyes = eyesIn(Pet.previewSvg('circle', 'blue', {})); // no coMat passed
  const sidebarEyes = eyesIn(Pet.markSvg());
  check('avatar trợ lý vẫn cỡ mắt thường', avatarEyes.length === 2 && avatarEyes[0].rx === 7.2);
  check(
    'dấu ấn thanh bên theo đúng cỡ mắt của pet',
    sidebarEyes.length === 2 && sidebarEyes[0].rx > 7.2,
  );
}

if (failed.length) {
  console.log('\nFAIL:', failed.length, failed);
  process.exit(1);
}
console.log('\nOK - chân dung tĩnh của linh vật');
