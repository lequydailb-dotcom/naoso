/* The Partners page must not go blank because an OLD list request finished late.

       node tests/js/test_cong_su_danh_sach_cu.js

   Seen in the field: "My Second Brain" had assistants, yet the Partners page said there were
   none. Opening the app straight onto that page, the brain list had not arrived yet, so the
   brain picker briefly held the default brain and the page asked for that (empty) list. When
   the real brain arrived the page rebuilt and asked again. The first request was still in
   flight, and if it answered LAST it replaced the good list with an empty one. Separately, an
   {"error"} reply from the server was read as "nobody here" instead of an error with Retry.

   This runs the real taiDanhSach (cut from workspace.js) against a fake network whose replies
   we release in any order we like. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const workspaceSource = fs.readFileSync(
  path.join(__dirname, '..', '..', 'dashboard', 'workspace.js'),
  'utf8',
);
const failed = [];
function check(label, passed, detail) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label + (passed ? '' : '  [' + detail + ']'));
  if (!passed) failed.push(label);
}

// fetchLists plus refreshSideState, the helper it calls to start the side requests.
const loaderStart = workspaceSource.indexOf('\tasync function fetchLists() {');
const loaderSource = workspaceSource.slice(
  loaderStart,
  workspaceSource.indexOf('\n\t}\n', loaderStart) + 4,
);
check(
  'taiDanhSach found in workspace.js',
  loaderStart !== -1 && loaderSource.length > 100,
  loaderSource.slice(0, 80),
);

const notNeeded = () => Promise.resolve(false);

// Builds a page sandbox. Every api() call parks in `pending` until a test answers it.
function createPage() {
  const pending = [];
  const page = {
    view: { agents: [], workflows: [] },
    listLoaded: false,
    mountCount: 1,
    currentBrain: 'brain',
    brainKey() {
      return page.currentBrain;
    },
    sortByRecent: (list) => list,
    getJson: (url) => new Promise((resolve) => pending.push({ url, resolve })),
    pending,
    pageShown: false,
    drawList() {},
    // After the list arrives taiDanhSach also fetches resonance state, job counts and unread
    // counts per partner. None of that affects the ordering this test is about.
    loadResonance: notNeeded,
    loadJobCounts: notNeeded,
    loadUnread: notNeeded,
  };
  vm.createContext(page);
  vm.runInContext(loaderSource + '\nglobalThis.fetchLists = fetchLists;', page);
  return page;
}

// Answers every still-open request whose URL mentions `urlPart`: agents get `agents`,
// workflows get an empty list.
function answer(page, urlPart, agents) {
  for (const call of page.pending) {
    if (call.done || call.url.indexOf(urlPart) === -1) continue;
    call.done = true;
    call.resolve(call.url.indexOf('/agents') === 0 ? { agents } : { workflows: [] });
  }
}

(async () => {
  // The default-brain request answers AFTER the real-brain request.
  const racePage = createPage();
  const staleLoad = racePage.fetchLists(); // first build, default brain
  racePage.mountCount = 2;
  racePage.currentBrain = 'path:D:/brains/My Second Brain';
  const freshLoad = racePage.fetchLists(); // second build, real brain
  answer(racePage, 'Bullet', [{ slug: 'thu-ky', name: 'Thư ký' }]);
  const freshResult = await freshLoad;
  answer(racePage, 'brain=brain', []); // the stale one arrives late and empty
  const staleResult = await staleLoad;
  check('the fresh request stores the real list', freshResult === true, freshResult);
  check(
    'the late stale request is dropped instead of emptying the list',
    staleResult === false && racePage.view.agents.length === 1,
    JSON.stringify(racePage.view.agents),
  );

  // The brain changes with no rebuild: the old brain's result must still be ignored.
  const switchPage = createPage();
  const switchLoad = switchPage.fetchLists();
  switchPage.currentBrain = 'path:D:/brains/Khac';
  answer(switchPage, 'brain=brain', []);
  check(
    'a result for a brain no longer selected is ignored',
    (await switchLoad) === false && switchPage.listLoaded === false,
  );

  // A server error must surface as an error, not pass for an empty list.
  const errorPage = createPage();
  const errorLoad = errorPage.fetchLists();
  for (const call of errorPage.pending) {
    const isAgents = call.url.indexOf('/agents') === 0;
    call.resolve(isAgents ? { error: 'Không đọc được thư mục' } : { workflows: [] });
  }
  let thrown = null;
  try {
    await errorLoad;
  } catch (err) {
    thrown = err;
  }
  check(
    'an {error} reply throws so the page can offer Retry',
    !!thrown && /Không đọc được/.test(String(thrown.message)),
    String(thrown),
  );
  check('an error reply does not mark the list as loaded', errorPage.listLoaded === false);

  // What the callers in workspace.js must do with that result.
  check('every render bumps lanDung', /openTicket\+\+;\s*mountCount\+\+;/.test(workspaceSource));
  check(
    'the render-time caller ignores a stale result',
    /fetchLists\(\)\s*\.then\(function \(fresh\) \{\s*if \(fresh === false \|\| mountNow !== mountCount\) return;/.test(
      workspaceSource,
    ),
  );
  check(
    "a stale request's error does not paint over the new page",
    /\.catch\(function \(\) \{\s*if \(mountNow !== mountCount\) return;/.test(workspaceSource),
  );

  if (failed.length) {
    console.log('\nRED ' + failed.length + ' check(s): ' + failed.join(', '));
    process.exit(1);
  }
  console.log('\nAll checks passed.');
})();
