/* The brain graph on a phone: it shows up, can be dragged freely, and drifts back to centre a few
   seconds after the finger lifts.

       node tests/js/test_do_thi_dien_thoai.js

   The bug: on a phone the brain panel showed no graph, only the cluster names. console.js treated a
   narrow screen as "lite" and paused the graph, and that pause ran right after the graph was built,
   BEFORE its first frame, so the canvas stayed blank (Playwright measured 0 painted pixels). The same
   report asked for free dragging with an automatic return to centre a few seconds later.

   The first part pins the contract by reading the source. The second part really runs the NaotaGraph
   class on a fake clock: drag, release, wait. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const repoRoot = path.join(__dirname, '..', '..');
const readRepo = (rel) => fs.readFileSync(path.join(repoRoot, rel), 'utf8');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// ---------- 1. a narrow screen no longer switches the graph off ----------
const consoleJs = readRepo('dashboard/console.js');
check(
  'CANARY: liteMode follows only the Graph switch, not the screen width',
  /const liteMode = \(\) => !graphEnabled;/.test(consoleJs) &&
    !/const liteMode = \(\) => !graphEnabled \|\| isNarrow\(\)/.test(consoleJs),
);
check(
  'CANARY: the early pause for narrow screens is gone',
  !/if \(isNarrow\(\) && window\.__naotaGraph\) \{ try \{ window\.__naotaGraph\.pause\(\)/.test(
    consoleJs,
  ),
);
check(
  "the Graph card in Settings no longer says 'narrow screen forces lite-mode'",
  !/cs\.ov_lite/.test(consoleJs),
);
for (const lang of ['vi', 'en']) {
  const dictionary = JSON.parse(readRepo(`dashboard/i18n/${lang}.json`));
  check(`key cs.ov_lite removed from ${lang}.json`, !('cs.ov_lite' in dictionary));
}

// ---------- 2. free drag and auto return, on a fake clock ----------
// Timers are kept in a list and fired in due order as the test moves time forward by hand.
const clock = {
  now: 0,
  timers: [],
  nextId: 1,
  setTimeout(fn, ms) {
    const timer = { fn, due: clock.now + ms, id: clock.nextId++ };
    clock.timers.push(timer);
    return timer.id;
  },
  clearTimeout(id) {
    clock.timers = clock.timers.filter((timer) => timer.id !== id);
  },
  advance(ms) {
    const until = clock.now + ms;
    while (clock.timers.length) {
      clock.timers.sort((a, b) => a.due - b.due);
      if (clock.timers[0].due > until) break;
      const timer = clock.timers.shift();
      clock.now = timer.due;
      timer.fn();
    }
    clock.now = until;
  },
};

// A bare element that records listeners and can fire events at them.
function fakeElement() {
  const listeners = {};
  return {
    nghe: listeners,
    style: {},
    parentElement: null,
    clientWidth: 390,
    clientHeight: 210,
    addEventListener(type, handler) {
      if (!listeners[type]) listeners[type] = [];
      listeners[type].push(handler);
    },
    phat(type, event) {
      for (const handler of listeners[type] || []) handler(event || {});
    },
  };
}

const fakeWindow = fakeElement();
fakeWindow.dispatchEvent = () => {};
const sandbox = vm.createContext({
  window: fakeWindow,
  document: { createElement: () => ({ getContext: () => ({}) }) },
  performance: { now: () => clock.now },
  setTimeout: clock.setTimeout,
  clearTimeout: clock.clearTimeout,
  Event: function () {},
  Math,
  Set,
  Date,
  console,
});
vm.runInContext(readRepo('dashboard/graph.js') + '\n;window.__JG = NaotaGraph;', sandbox);
const NaotaGraph = fakeWindow.__JG;

const sphere = fakeElement();
const view = new NaotaGraph(sphere);
let recentres = 0;
const chainable = function () {
  return this;
};
view.graph = {
  autoPauseRedraw: chainable,
  minZoom: chainable,
  width: chainable,
  height: chainable,
  zoom: () => 1,
  zoomToFit: () => {
    recentres++;
  },
};
view._ngheChuot();

const touch = (type, x, y) => sphere.phat(type, { pointerType: 'touch', clientX: x, clientY: y });
const mouse = (type, x, y) => sphere.phat(type, { pointerType: 'mouse', clientX: x, clientY: y });
const release = () => fakeWindow.phat('pointerup', {});

check('the wait before recentring is 3 seconds', NaotaGraph.VE_GIUA_MS === 3000);

// A finger drags 60px and lifts.
touch('pointerdown', 100, 100);
touch('pointermove', 160, 120);
release();
clock.advance(2900);
check('under 3 seconds after release: the camera stays where the user left it', recentres === 0);
clock.advance(200);
check('CANARY: 3 seconds after release: it recentres by itself', recentres === 1);

// Drag, then touch again before time is up: the pending return is cancelled and only the LAST
// release counts.
recentres = 0;
touch('pointerdown', 100, 100);
touch('pointermove', 200, 100);
release();
clock.advance(2000);
touch('pointerdown', 200, 100);
clock.advance(2000);
check('while the finger is still down the camera is not yanked back', recentres === 0);
release();
clock.advance(3100);
check('3 seconds after the final release: one recentre', recentres === 1);

// A tap (no real movement) does not move the camera.
recentres = 0;
touch('pointerdown', 50, 50);
touch('pointermove', 52, 51);
release();
clock.advance(5000);
check('CANARY: tapping a dot to open a note does not trigger a recentre', recentres === 0);

// Untouched, it never recentres on its own.
clock.advance(60000);
check('left alone, the camera stays still', recentres === 0);

// Desktop: after a mouse drag, wait while the pointer is still over the sphere.
recentres = 0;
sphere.phat('pointerenter', { pointerType: 'mouse' });
mouse('pointerdown', 100, 100);
mouse('pointermove', 180, 140);
release();
clock.advance(5000);
check('mouse still over the sphere (inspecting an area): no recentre yet', recentres === 0);
sphere.phat('pointerleave', { pointerType: 'mouse' });
clock.advance(3100);
check('3 seconds after the mouse leaves the sphere: recentre', recentres === 1);

// Zooming with the wheel counts as a drag as well.
recentres = 0;
sphere.phat('wheel', {});
clock.advance(3100);
check('wheel zoom then 3 idle seconds: recentre', recentres === 1);

console.log('');
if (failed.length) {
  console.log('THẤT BẠI ' + failed.length + ': ' + failed.join(', '));
  process.exit(1);
}
console.log('OK - test_do_thi_dien_thoai: tất cả pass');
