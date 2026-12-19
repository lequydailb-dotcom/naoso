/* Layout memory of the brain graph (graph.js, 2026-11-12): each opening starts from where the
   dots last came to rest.

       node tests/js/test_graph_layout_memory.js

   The owner asked for fast loading and start-up without stutter ("tối ưu tốc độ tải và tốc độ
   khởi động ... để không gặp tình trạng giựt lag đơ"). On a simulated phone with 2,600 notes,
   every opening of the home screen, and every note Naota wrote, cost 3.3 s of blocked page: 1.1 s
   in one block for the library's 24 warm-up steps, then five seconds of stuttering physics.
   The resting positions are now stored in the browser as plain numbers (a hash of the note id
   plus x and y), and the next opening draws from them: no warm-up, a short settle when notes are
   new, and no physics at all once the layout has settled or the machine proved too slow to
   animate. The same measurement drops to 0.5 s. */
const path = require('path');

const REPO = path.join(__dirname, '..', '..');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

/* ---------- browser stand-ins graph.js needs at load time ---------- */
const saved = {};
const clearSaved = () => {
  for (const key of Object.keys(saved)) delete saved[key];
};
global.localStorage = {
  getItem: (key) => (Object.prototype.hasOwnProperty.call(saved, key) ? saved[key] : null),
  setItem: (key, value) => {
    saved[key] = String(value);
  },
  removeItem: (key) => {
    delete saved[key];
  },
};
// A hand-driven clock: performance.now() only moves when the test says so.
let now = 1000;
global.performance = { now: () => now };
global.window = global;
global.window.addEventListener = () => {};
global.window.dispatchEvent = () => {};
global.document = { createElement: () => ({ getContext: () => null }) };

require(path.join(REPO, 'dashboard', 'graph.js'));
const NaotaGraph = window.NaotaGraph;
const memory = NaotaGraph._layoutMemory;
const BRAIN_RECORD = memory.KEY + 'source=brain';
const brainRecord = () => JSON.parse(saved[BRAIN_RECORD]);

/* ---------- a recording force-graph library ----------
 * Every chainable setter logs [name, value] and returns the api again. The two engine callbacks
 * are kept so the test can fire them; `running` mirrors the library's own frame loop. */
const CHAINABLE_SETTERS = [
  'backgroundColor',
  'autoPauseRedraw',
  'nodeId',
  'nodeRelSize',
  'nodeVal',
  'warmupTicks',
  'cooldownTime',
  'minZoom',
  'maxZoom',
  'linkColor',
  'linkWidth',
  'nodeCanvasObjectMode',
  'nodeCanvasObject',
  'onNodeHover',
  'onNodeClick',
  'onNodeDrag',
  'onNodeDragEnd',
  'onBackgroundClick',
  'onEngineStop',
  'onEngineTick',
  'width',
  'height',
  'zoomToFit',
];
const ENGINE_CALLBACKS = ['onEngineStop', 'onEngineTick'];

function createRecorder() {
  const recorder = {
    calls: [],
    data: { nodes: [], links: [] },
    handlers: {},
    running: true,
    api: {},
  };
  const { api, calls } = recorder;

  for (const name of CHAINABLE_SETTERS) {
    api[name] = function (value) {
      calls.push([name, value]);
      if (ENGINE_CALLBACKS.includes(name)) recorder.handlers[name] = value;
      return api;
    };
  }
  api.pauseAnimation = function () {
    recorder.running = false;
    calls.push(['pauseAnimation']);
    return api;
  };
  api.resumeAnimation = function () {
    recorder.running = true;
    calls.push(['resumeAnimation']);
    return api;
  };
  api.graphData = function (data) {
    if (data === undefined) return recorder.data;
    recorder.data = data;
    calls.push(['graphData', data.nodes.length]);
    return api;
  };
  api.zoom = () => 1;
  api.d3Force = () => ({
    strength() {
      return this;
    },
    distance() {
      return this;
    },
  });

  // The value passed in the most recent call of a setter, or undefined if never called.
  recorder.last = (name) => {
    const matching = calls.filter(([called]) => called === name);
    return matching.length ? matching[matching.length - 1][1] : undefined;
  };
  recorder.countCalls = (name, value) =>
    calls.filter(([called, arg]) => called === name && (value === undefined || arg === value))
      .length;
  return recorder;
}

/* ---------- graph data ---------- */
// `count` wiki notes numbered from `firstIndex`, each linked once.
function makeNotes(count, firstIndex = 0) {
  const result = [];
  for (let index = firstIndex; index < firstIndex + count; index++) {
    result.push({ id: 'wiki/note-' + index + '.md', label: 'note ' + index, links: 1 });
  }
  return result;
}
// A simple chain: each note links to the one before it.
const chainLinks = (noteList) =>
  noteList.slice(1).map((note, index) => ({ source: noteList[index].id, target: note.id }));

// Open the home-screen graph over `noteList`, with `recorder` standing in for the library.
async function openGraph(noteList, recorder) {
  global.window.ForceGraph = () => () => recorder.api;
  global.fetch = async () => ({
    ok: true,
    json: async () => ({
      nodes: noteList.map((note) => ({ ...note })),
      edges: chainLinks(noteList),
    }),
  });
  const container = { clientWidth: 800, clientHeight: 600, style: {}, addEventListener() {} };
  const graph = new NaotaGraph(container);
  await graph.load('source=brain');
  return graph;
}

// Pretend the physics ran: give unplaced dots a position, fire `ticks` engine steps, let
// `elapsedMs` pass, then report the stop.
function simulatePhysics(recorder, ticks, elapsedMs) {
  recorder.data.nodes.forEach((node, index) => {
    if (typeof node.x === 'number') return;
    node.x = index * 10;
    node.y = -index * 5;
  });
  for (let step = 0; step < ticks; step++) recorder.handlers.onEngineTick();
  now += elapsedMs;
  recorder.handlers.onEngineStop();
}

const within20 = (a, b) => Math.abs(a.x - b.x) <= 20 && Math.abs(a.y - b.y) <= 20;
const physicsBudget = (recorder) => [recorder.last('warmupTicks'), recorder.last('cooldownTime')];
const budgetIs = (recorder, warmup, cooldown) => {
  const [actualWarmup, actualCooldown] = physicsBudget(recorder);
  return actualWarmup === warmup && actualCooldown === cooldown;
};

/* ---------- fake timers, for the frame-loop section ---------- */
function installFakeTimers() {
  const pending = [];
  const original = { setTimeout: global.setTimeout, clearTimeout: global.clearTimeout };
  global.setTimeout = (callback, delay) => {
    const timer = { callback, dueAt: now + (delay || 0), cancelled: false };
    pending.push(timer);
    return timer;
  };
  global.clearTimeout = (timer) => {
    if (timer) timer.cancelled = true;
  };
  return {
    // Move the clock forward and fire everything that falls due, including timers those set.
    advance(ms) {
      now += ms;
      let due = pending.filter((timer) => !timer.cancelled && timer.dueAt <= now);
      while (due.length > 0) {
        for (const timer of due) {
          timer.cancelled = true;
          timer.callback();
        }
        due = pending.filter((timer) => !timer.cancelled && timer.dueAt <= now);
      }
    },
    restore() {
      global.setTimeout = original.setTimeout;
      global.clearTimeout = original.clearTimeout;
    },
  };
}

(async () => {
  const fortyNotes = makeNotes(40);
  let recorder;
  let graph;

  /* First opening: nothing in memory yet. */
  recorder = createRecorder();
  graph = await openGraph(fortyNotes, recorder);
  check(
    'empty memory: a small graph still gets 24 warm-up steps and five seconds of physics',
    budgetIs(recorder, 24, 5000),
  );
  check(
    'larger graphs get fewer warm-up steps (they all run before the first frame)',
    NaotaGraph.warmupFor(40, '') === 24 &&
      NaotaGraph.warmupFor(900, '') === 12 &&
      NaotaGraph.warmupFor(2600, '') === 6,
  );
  check('nothing is stored while the physics is still running', !saved[BRAIN_RECORD]);
  simulatePhysics(recorder, 191, 5000); // a fast machine, about 38 steps a second
  const firstRecord = JSON.parse(saved[BRAIN_RECORD] || 'null');
  check(
    'the stop stores the layout as three numbers per note, with no names or paths',
    !!firstRecord &&
      firstRecord.p.length === 40 * 3 &&
      firstRecord.p.every((value) => typeof value === 'number') &&
      !/note|wiki/.test(saved[BRAIN_RECORD]),
  );
  check(
    'it also stores the step count so far (warm-up included) and does not flag the machine slow',
    firstRecord.t === 24 + 191 && firstRecord.s === 0,
  );
  check(
    'a drag after the stop reheats for the normal five seconds',
    recorder.last('cooldownTime') === 5000,
  );

  /* Second opening: remembered, but not settled yet. */
  recorder = createRecorder();
  graph = await openGraph(fortyNotes, recorder);
  check(
    'remembered dots start exactly where they were',
    recorder.data.nodes.every((node, index) => node.x === index * 10 && node.y === -index * 5),
  );
  check('no warm-up, only a short settle', budgetIs(recorder, 0, 1500));
  check('the fade-in still plays while it settles', graph._t0 > 0);
  check(
    'the view is framed immediately rather than after the physics',
    recorder.countCalls('zoomToFit', 0) > 0,
  );
  simulatePhysics(recorder, 90, 1500);
  check('step counts accumulate across openings', brainRecord().t === 24 + 191 + 90);

  /* Third opening: settled. */
  recorder = createRecorder();
  graph = await openGraph(fortyNotes, recorder);
  check('an unchanged settled layout runs no physics', budgetIs(recorder, 0, 0));
  // Drawn once, final. A fade-in would need a redraw every frame (and a frame caught halfway
  // would stay dim), and the stop the library reports for physics that never ran must not
  // trigger a second, animated framing.
  check('it draws at full opacity from the first frame (no fade-in)', graph._t0 === 0);
  const framingsBeforeStop = recorder.countCalls('zoomToFit');
  recorder.handlers.onEngineStop();
  check(
    'framed exactly once: the reported stop does not frame it again',
    recorder.countCalls('zoomToFit') === framingsBeforeStop && framingsBeforeStop === 1,
  );

  /* Two notes added since last time. */
  recorder = createRecorder();
  graph = await openGraph(fortyNotes.concat(makeNotes(2, 40)), recorder);
  const addedNotes = recorder.data.nodes.filter((node) => /note-4[01]/.test(node.id));
  const linkedNeighbour = recorder.data.nodes.find((node) => node.id === 'wiki/note-39.md');
  check('new notes mean a short settle, still without warm-up', budgetIs(recorder, 0, 1500));
  check(
    'a new note is placed next to a note it links to, not in the centre',
    typeof addedNotes[0].x === 'number' && within20(addedNotes[0], linkedNeighbour),
  );

  /* A different set of notes: memory covers too little of it. */
  recorder = createRecorder();
  graph = await openGraph(makeNotes(40, 500), recorder);
  check(
    'an unrelated note set is laid out from scratch',
    budgetIs(recorder, 24, 5000) && recorder.data.nodes.every((node) => typeof node.x !== 'number'),
  );

  /* A slow machine. */
  clearSaved();
  recorder = createRecorder();
  graph = await openGraph(fortyNotes, recorder);
  simulatePhysics(recorder, 36, 5000); // a phone at 7 steps a second, each one a visible jerk
  check(
    'a machine too slow to animate the settle is remembered as slow',
    brainRecord().s === 1 && NaotaGraph.slowRun(36, 5000) && !NaotaGraph.slowRun(191, 5000),
  );
  recorder = createRecorder();
  graph = await openGraph(fortyNotes, recorder);
  check(
    'next time it keeps the layout it ended with and runs no physics',
    recorder.last('cooldownTime') === 0,
  );
  recorder = createRecorder();
  graph = await openGraph(fortyNotes, recorder);
  // The tab sat in the background during the physics, so the loop was paused: the long gap
  // proves nothing about speed.
  now += 60000;
  recorder.handlers.onEngineStop();
  check('a paused run leaves the slow verdict as it was', brainRecord().s === 1);

  /* Naota writes a note while the graph is open. */
  recorder = createRecorder();
  graph = await openGraph(fortyNotes, recorder);
  recorder.calls.length = 0;
  graph.addOrUpdate({ id: 'wiki/new.md', label: 'new', links: 1 }, ['wiki/note-3.md'], true);
  const writtenNote = recorder.data.nodes.find((node) => node.id === 'wiki/new.md');
  const itsLink = recorder.data.nodes.find((node) => node.id === 'wiki/note-3.md');
  check('the new note joins without re-running warm-up over all dots', budgetIs(recorder, 0, 1500));
  check('and shows up beside the note it links to', within20(writtenNote, itsLink));

  /* The library's frame loop sleeps whenever nothing could change the picture. */
  {
    const timers = installFakeTimers();
    const awake = () => recorder.running === true;
    const asleep = () => recorder.running === false;

    recorder = createRecorder();
    graph = await openGraph(fortyNotes, recorder);
    check('the loop runs while the physics runs', awake());
    recorder.handlers.onEngineStop();
    check('just after the stop it keeps running while the camera glides in', awake());
    timers.advance(2000);
    check('once nothing moves, the loop pauses', asleep());

    graph.setThinking(true);
    check('the thinking state wakes it', awake());
    graph.setThinking(false);
    timers.advance(NaotaGraph.AN_HAN_MS + 100);
    check('it sleeps again after the grace period', asleep());

    graph.resize();
    check('a resize wakes it to redraw', awake());
    timers.advance(1000);
    check('but only for that one redraw', asleep());

    graph.spotlightCategory('wiki');
    check('highlighting a category redraws right away', awake());
    timers.advance(1000);
    graph.addOrUpdate({ id: 'wiki/later.md', label: 'later', links: 0 }, [], true);
    check('a new note keeps it awake until the physics stops again', awake());
    timers.advance(3000);
    check('(still awake: the library has not reported a stop yet)', awake());
    recorder.handlers.onEngineStop();
    timers.advance(2000);
    check('after the stop: asleep', asleep());

    graph.pause();
    graph.resize();
    check('with another page on top, nothing wakes it', asleep());
    graph.wake();
    check('returning to the home screen gives one redraw', awake());
    timers.advance(1000);
    check('and then it sleeps again', asleep());

    timers.restore();
  }

  /* The storage layer itself. */
  clearSaved();
  const placedNotes = makeNotes(3).map((note, index) => ({ ...note, x: index, y: index }));
  for (const source of ['a', 'b', 'c', 'd'])
    memory.save('source=' + source, placedNotes, 300, false);
  check(
    'one browser keeps at most ' + memory.KEEP + ' graphs and drops the oldest',
    !saved[memory.KEY + 'source=a'] &&
      !!saved[memory.KEY + 'source=d'] &&
      JSON.parse(saved[memory.INDEX]).length === memory.KEEP,
  );
  global.localStorage.setItem = () => {
    throw new Error('quota');
  };
  check(
    'storage that is full or blocked is not treated as an error',
    memory.save('source=z', placedNotes, 1, false) === false,
  );
  saved[memory.KEY + 'source=bad'] = '{not json';
  check('a corrupted record loads as no memory', memory.load('source=bad') === null);

  if (failed.length > 0) {
    console.log('\nFAIL - test_graph_layout_memory: ' + failed.length);
    process.exit(1);
  }
  console.log('\nOK - test_graph_layout_memory: all pass');
})();
