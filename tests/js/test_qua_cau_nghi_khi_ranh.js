/* The brain sphere must sit FROZEN while nothing moves, and wake up the moment something does.
 *
 *     node tests/js/test_qua_cau_nghi_khi_ranh.js
 *
 * Background: on a weak machine the new build felt badly stuck. Profiling a brain of 844 notes
 * (Chromium, CDP Performance.TaskDuration) showed the main screen using 34% of one core while
 * nobody touched anything. JavaScript was only about 5% of that; the rest was the browser
 * painting pixels, because the graph was set to autoPauseRedraw(false) and repainted every
 * frame forever, even after the physics had settled and each frame matched the last one.
 * Dropping those useless repaints took it from 34% to 19%.
 *
 * Lighter but broken is no win, so this file guards both directions:
 *   - idle means frozen (otherwise the slowdown creeps back without anyone noticing);
 *   - voice, the THINKING pulse or a pointer over the graph area must restart drawing at once.
 *
 * The second direction is subtler than it looks. The graph library works out which node is
 * under the pointer inside its own draw loop, so once drawing stops it stops looking. Waking it
 * through onNodeHover alone is chicken and egg and the hover highlight dies for good. Hence
 * the pointer listeners on the container itself. Verified in real Chromium: 0 draws per second
 * at rest, 44 per second with the pointer over the graph, back to 0 after it leaves. */
const fs = require('fs');
const path = require('path');

global.window = global;
global.document = { createElement: () => ({ getContext: () => null }) };
global.window.dispatchEvent = () => {};

// One fake clock for the whole file that only ever moves forward. An early version of this test
// wound the clock ahead and then back, so time ran backwards, which performance.now() never
// does, and the test went red over a situation that cannot happen for real.
let fakeNow = 1e6;
global.performance = { now: () => fakeNow };
const advanceClock = (ms) => {
  fakeNow += ms;
};

require('../../dashboard/graph.js');
const NaotaGraph = window.NaotaGraph;

let failCount = 0;
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failCount++;
}

// Fake container: it only remembers which pointer listeners were added and can fire them.
function makeContainer() {
  const listeners = {};
  return {
    listeners,
    addEventListener(type, handler) {
      if (!listeners[type]) listeners[type] = [];
      listeners[type].push(handler);
    },
    fire(type) {
      for (const handler of listeners[type] || []) handler({});
    },
    contains: () => true,
  };
}
// Fake graph library: records every autoPauseRedraw call.
function makeLibraryGraph(calls) {
  return {
    autoPauseRedraw(value) {
      calls.push(value);
      return this;
    },
  };
}

const pauseCalls = [];
const lastPauseCall = () => pauseCalls[pauseCalls.length - 1];
const container = makeContainer();
const sphere = new NaotaGraph(container, {});
sphere.graph = makeLibraryGraph(pauseCalls);
sphere.container = container;
sphere._ngheChuot();

const isDrawing = () => sphere._veLienTuc;
const silentFrames = (count) => {
  for (let i = 0; i < count; i++) sphere.setLevel(0);
};
// Let the level decay fully, wait out the grace period, then take one more silent frame.
function coolDown() {
  silentFrames(200);
  advanceClock(NaotaGraph.AN_HAN_MS + 50);
  sphere.setLevel(0);
}

// --- 1. resting is the default -------------------------------------------------------------
check('a freshly built sphere is not drawing continuously', isDrawing() === false);
const graphSource = fs.readFileSync(
  path.join(__dirname, '..', '..', 'dashboard', 'graph.js'),
  'utf8',
);
check(
  'the source declares autoPauseRedraw(true) and no longer (false)',
  /\.autoPauseRedraw\(true\)/.test(graphSource) && !/\.autoPauseRedraw\(false\)/.test(graphSource),
);

// --- 2. silence never turns drawing on -----------------------------------------------------
silentFrames(5);
check('silence: still frozen', isDrawing() === false);
check('and the library was never called', pauseCalls.length === 0);

// --- 3. a voice turns it on at once --------------------------------------------------------
sphere.setLevel(0.9);
check('voice: continuous drawing straight away', isDrawing() === true);
check('the library was told to stop skipping frames', lastPauseCall() === false);

// --- 4. right after the voice ends the grace period keeps it drawing -----------------------
// The level falls slowly on purpose (6% per frame, see setLevel), so it has to reach zero
// before the grace period can even be measured. The first version of this test missed that.
silentFrames(5);
check('voice just ended: the level is still high, so it keeps drawing', isDrawing() === true);
silentFrames(200);
check('level back at 0 but still in grace: keeps drawing', isDrawing() === true);

// --- 5. once grace runs out it freezes -----------------------------------------------------
advanceClock(NaotaGraph.AN_HAN_MS + 50);
sphere.setLevel(0);
check('grace over: frozen again', isDrawing() === false);
check('and the library was told to skip frames itself', lastPauseCall() === true);

// --- 6. the THINKING pulse wakes it too ----------------------------------------------------
sphere.setThinking(true);
check('thinking: continuous drawing', isDrawing() === true);
sphere.setThinking(false);
coolDown();
check('done thinking and grace over: frozen', isDrawing() === false);

// --- 7. the key guard: a pointer over the graph brings it back -----------------------------
// Without this half, hover would die while the test stayed green: "lighter" by deleting a feature.
check(
  'the graph container listens to the pointer',
  !!container.listeners.pointerenter &&
    !!container.listeners.pointermove &&
    !!container.listeners.pointerleave,
);
container.fire('pointerenter');
check('pointer enters the graph area: drawing at once', isDrawing() === true);
container.fire('pointermove');
check('moving on keeps it drawing', isDrawing() === true);
container.fire('pointerleave');
coolDown();
check('pointer left and grace over: frozen again', isDrawing() === false);

// --- 7b. freezing happens ON ITS OWN when grace ends (2026-11-12) --------------------------
// The steps above call setLevel(0) after waiting, which the voice pump used to do every frame.
// The pump no longer does that in silence, so nothing re-checked after the last event and the
// graph kept drawing forever once the pointer had passed over it (measured: 88% of a slow main
// thread while idle). Here timers are faked so the grace timer itself must do the freezing.
{
  const pendingTimers = [];
  const originalSetTimeout = global.setTimeout;
  const originalClearTimeout = global.clearTimeout;
  global.setTimeout = (callback, delay) => {
    const timer = { callback, dueAt: fakeNow + delay, cancelled: false };
    pendingTimers.push(timer);
    return timer;
  };
  global.clearTimeout = (timer) => {
    if (timer) timer.cancelled = true;
  };
  function fireDueTimers() {
    const due = pendingTimers.filter((timer) => !timer.cancelled && timer.dueAt <= fakeNow);
    for (const timer of due) {
      timer.cancelled = true;
      timer.callback();
    }
  }

  container.fire('pointerenter');
  check('pointer over the graph: drawing', isDrawing() === true);
  container.fire('pointerleave');
  check('just left: still drawing (grace)', isDrawing() === true);
  advanceClock(NaotaGraph.AN_HAN_MS - 100);
  fireDueTimers();
  check('grace not over yet: still drawing', isDrawing() === true);
  advanceClock(200);
  fireDueTimers();
  check(
    'grace over and NOBODY called setLevel: it froze by itself',
    isDrawing() === false && lastPauseCall() === true,
  );
  check(
    'no timer is left running while frozen',
    pendingTimers.every((timer) => timer.cancelled),
  );
  sphere.setThinking(true);
  sphere.setThinking(false);
  advanceClock(NaotaGraph.AN_HAN_MS + 50);
  fireDueTimers();
  check('the end of a thought freezes by itself too', isDrawing() === false);

  global.setTimeout = originalSetTimeout;
  global.clearTimeout = originalClearTimeout;
}

// --- 8. no needless library calls ----------------------------------------------------------
const callsBefore = pauseCalls.length;
silentFrames(50);
check(
  'frozen and poked 50 times: no state change means no further library call',
  pauseCalls.length === callsBefore,
);

console.log('');
if (failCount) {
  console.log('FAIL ' + failCount + ' mục');
  process.exit(1);
}
console.log('TẤT CẢ PASS');
