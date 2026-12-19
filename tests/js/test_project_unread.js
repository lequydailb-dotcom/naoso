/* The project picker's unread dots, exercised on the real sessions-ui.js logic. Network calls,
   timers, storage and the page are all stubs owned by the test, so every step is deterministic. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const repoRoot = path.join(__dirname, '../..');
const sessionsUiJs = fs.readFileSync(path.join(repoRoot, 'dashboard/sessions-ui.js'), 'utf8');

// Code spliced in just before the module's closing `})();`, so the test can reach the private
// functions and replace the pieces that would otherwise touch a real page.
const EXPOSE_INTERNALS = `
    window.test = {
      projectNeedsAttention: projectHasNews,
      renderProjBar: drawProjectBar,
      openProjMenu: showProjectPicker,
      loadProjects: fetchProjects,
      refreshProjects: queueProjectsReload,
      refresh: scheduleRefresh,
      select: storePickedProject,
      state: () => projectList,
      seed: function(items) {
        projectList = items; projectBar = window.bar; columnEl = {}; listedBrain = activeBrain();
        popoverEl = window.menu;
        paintProjectTags = function() {}; drawChatChips = function() {}; reloadHistory = function() {};
        showPopover = function(anchor, rows) { window.menuRows = rows; };
      }
    };
  `;

const UNREAD_DOT_HIDDEN = /cs-proj-unread[^>]*hidden/;

// Project list with the given unread counts, keyed by project id.
function projectList(counts) {
  return Object.entries(counts).map(([id, unread]) => ({
    id,
    name: id.toUpperCase(),
    unread_count: unread,
  }));
}

function buildPage() {
  const listeners = {};
  const scheduled = new Map();
  const requestedUrls = [];
  const waitingReplies = [];
  const saved = new Map();
  let timerSeq = 0;

  const selectorDot = { hidden: true };
  // The open picker holds one row per project plus the "none" (ungrouped) row.
  const pickerRows = ['a', 'b', 'none'].map((projectId) => ({
    getAttribute: () => projectId,
    dot: { hidden: true },
    querySelector() {
      return this.dot;
    },
  }));
  const selectorBar = {
    draws: 0,
    html: '',
    get innerHTML() {
      return this.html;
    },
    set innerHTML(markup) {
      this.html = markup;
      this.draws++;
    },
    querySelector: (selector) => (selector === '.cs-proj-unread' ? selectorDot : {}),
  };

  const page = {
    activeBrain: '/b',
    t: (key) => key,
    addEventListener: (name, handler) => {
      if (!listeners[name]) listeners[name] = [];
      listeners[name].push(handler);
    },
  };
  page.NaotaSessions = { brain: () => page.activeBrain, current: () => '' };

  const sandbox = vm.createContext({
    window: page,
    document: { readyState: 'loading', addEventListener() {}, getElementById: () => null },
    localStorage: {
      getItem: (key) => saved.get(key),
      setItem: (key, value) => saved.set(key, value),
      removeItem: (key) => saved.delete(key),
    },
    setTimeout: (handler) => {
      timerSeq += 1;
      scheduled.set(timerSeq, handler);
      return timerSeq;
    },
    clearTimeout: (id) => scheduled.delete(id),
    fetch: (url) => {
      requestedUrls.push(url);
      return new Promise((resolve) => waitingReplies.push(resolve));
    },
    ic: () => '<svg></svg>',
  });
  vm.runInContext(sessionsUiJs.replace(/\}\)\(\);\s*$/, EXPOSE_INTERNALS + '\n})();'), sandbox);

  page.bar = selectorBar;
  page.menu = { querySelectorAll: () => pickerRows };
  page.test.seed([
    { id: 'a', name: 'A', unread_count: 1 },
    { id: 'b', name: 'B', unread_count: 0 },
  ]);

  return {
    api: page.test,
    page,
    selectorBar,
    selectorDot,
    pickerRows,
    requestedUrls,
    lastUrl: () => requestedUrls[requestedUrls.length - 1],
    menuRow: (projectId) => page.menuRows.find((row) => row.projectId === projectId),
    dispatch(name, detail) {
      for (const handler of listeners[name] || []) handler({ detail });
    },
    // Runs every timer that is queued right now (timers queued meanwhile wait for the next call).
    runTimers() {
      const due = [...scheduled.values()];
      scheduled.clear();
      for (const handler of due) handler();
    },
    reply(projects, which = 0, ungroupedUnread = 0) {
      const resolve = waitingReplies.splice(which, 1)[0];
      resolve({ json: async () => ({ projects, ungrouped_unread: ungroupedUnread }) });
    },
  };
}

const nextTurn = () => new Promise(setImmediate);

async function selectedProjectStaysQuiet(ui) {
  ui.api.select('a');
  assert.equal(
    ui.api.projectNeedsAttention(ui.api.state()[0]),
    false,
    'The selected project does not duplicate row dots',
  );
  ui.api.renderProjBar();
  assert.match(
    ui.selectorBar.innerHTML,
    UNREAD_DOT_HIDDEN,
    'Only the selected project is unread: no folder alert',
  );
  ui.api.select('b');
  ui.api.renderProjBar();
  assert.doesNotMatch(
    ui.selectorBar.innerHTML,
    UNREAD_DOT_HIDDEN,
    'Another project lights the selector',
  );
  ui.api.openProjMenu({});
  const projectRows = ui.page.menuRows.filter((row) => row.projectId);
  assert.equal(projectRows.find((row) => row.projectId === 'a').unread, true);
  assert.equal(projectRows.find((row) => row.projectId === 'b').unread, false);
  ui.api.select('a');
  ui.api.openProjMenu({});
  assert.equal(ui.menuRow('a').unread, false);
}

async function repliesAndCrossTabReads(ui) {
  ui.api.select('b');
  const drawsBefore = ui.selectorBar.draws;
  // Two reply events in a burst, and the timer queue run twice, still mean one request.
  ui.dispatch('naota:sessions-changed', { reason: 'reply' });
  ui.dispatch('naota:sessions-changed', { reason: 'reply' });
  ui.runTimers();
  ui.runTimers();
  assert.equal(ui.requestedUrls.length, 1, 'Reply bursts fetch all project counts once');
  assert.match(ui.requestedUrls[0], /^\/projects\?brain=/);
  ui.reply(projectList({ a: 2, b: 1 }));
  await nextTurn();
  assert.equal(
    ui.selectorBar.draws,
    drawsBefore,
    'Unread updates preserve the focused project selector',
  );
  assert.equal(
    ui.pickerRows[0].dot.hidden,
    false,
    'An open picker updates when another project receives a reply',
  );
  assert.equal(ui.pickerRows[1].dot.hidden, true, "The selected project's menu row stays quiet");

  ui.dispatch('naota:session-read', { session_id: 'outside-the-current-list' });
  ui.runTimers();
  assert.equal(
    ui.requestedUrls.length,
    2,
    'Reading in another tab refreshes projects even for an unloaded chat',
  );
  ui.reply(projectList({ a: 0, b: 1 }));
  await nextTurn();
  assert.equal(
    ui.pickerRows[0].dot.hidden,
    true,
    'Reading the final reply clears the open picker dot',
  );
  assert.equal(ui.selectorDot.hidden, true);
}

// Owner request (2026-11-20): unread chats outside every project light the "Chưa xếp nhóm" row
// and the selector, the same way a project does.
async function ungroupedChatsLightUp(ui) {
  const allRead = projectList({ a: 0, b: 0 });
  ui.api.select('b');
  ui.api.refreshProjects();
  ui.runTimers();
  ui.reply(allRead, 0, 2);
  await nextTurn();
  assert.equal(ui.pickerRows[2].dot.hidden, false, 'An open picker lights the ungrouped row');
  assert.equal(ui.selectorDot.hidden, false, 'Ungrouped unread chats light the selector');
  ui.api.openProjMenu({});
  const ungroupedRow = ui.menuRow('none');
  assert.ok(ungroupedRow && ungroupedRow.unread, 'The ungrouped row carries the unread dot');
  ui.api.select('none');
  ui.api.openProjMenu({});
  assert.equal(
    ui.menuRow('none').unread,
    false,
    'Viewing the ungrouped chats: their own rows already have dots',
  );
  ui.api.renderProjBar();
  assert.match(
    ui.selectorBar.innerHTML,
    UNREAD_DOT_HIDDEN,
    'No folder alert for the list on screen',
  );
  ui.api.select('b');
  ui.api.refreshProjects();
  ui.runTimers();
  ui.reply(allRead, 0, 0);
  await nextTurn();
  assert.equal(ui.pickerRows[2].dot.hidden, true, 'Reading the last ungrouped chat clears its dot');
  assert.equal(ui.selectorDot.hidden, true);
}

// Owner request (2026-11-20): the folder counts ignore chats that are still running, as well as
// the chat open on screen.
async function runningChatsAreSkipped(ui) {
  const allRead = projectList({ a: 0, b: 0 });
  ui.page.NaotaRunning = new Set(['run1', 'run2']);
  ui.api.refreshProjects();
  ui.runTimers();
  assert.match(ui.lastUrl(), /&skip=run1%2Crun2$/, 'Running chats are left out of folder counts');
  ui.reply(allRead, 0, 0);
  await nextTurn();

  ui.page.NaotaRunning = new Set();
  ui.api.refreshProjects();
  ui.runTimers();
  assert.doesNotMatch(ui.lastUrl(), /skip=/, 'Nothing running: no skip list');
  ui.reply(allRead, 0, 0);
  await nextTurn();
}

async function lateRepliesAreIgnored(ui) {
  const older = ui.api.loadProjects();
  const newer = ui.api.loadProjects();
  ui.reply([{ id: 'b', name: 'Latest', unread_count: 0 }], 1);
  await newer;
  ui.reply([{ id: 'a', name: 'Stale', unread_count: 4 }]);
  await older;
  assert.equal(
    ui.api.state()[0].name,
    'Latest',
    'Late responses cannot restore stale unread badges',
  );

  const forOldBrain = ui.api.loadProjects();
  ui.page.activeBrain = '/other';
  ui.reply([{ id: 'a', name: 'Wrong brain', unread_count: 4 }]);
  await forOldBrain;
  assert.equal(ui.api.state()[0].name, 'Latest', 'Previous brain responses are ignored');
}

async function main() {
  // One page for the whole run: each step starts from the state the previous one left.
  const ui = buildPage();
  await selectedProjectStaysQuiet(ui);
  await repliesAndCrossTabReads(ui);
  await ungroupedChatsLightUp(ui);
  await runningChatsAreSkipped(ui);
  await lateRepliesAreIgnored(ui);
  console.log('OK - project unread picker, reply events, cross-tab reads and stale requests');
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
