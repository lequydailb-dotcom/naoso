// Partners page, two fixes pinned here:
//   1. Hovering the avatar strip shows a name card. That card used to clone the avatar along
//      with its unread pill, so a stray number peeked out under its corner. It must not.
//   2. The right column's History and Jobs tabs get the same red dot the partner row has:
//      History lights up when another chat with the selected partner has unread replies, Jobs
//      when one of that partner's jobs is waiting on you or has failed.
//
//     node tests/js/test_ws_rtab_dots_1128.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const repoRoot = path.join(__dirname, '../..');
const readRepoFile = (rel) => fs.readFileSync(path.join(repoRoot, rel), 'utf8');
const loadJson = (rel) => JSON.parse(readRepoFile(rel));

const workspaceJs = readRepoFile('dashboard/workspace.js');
const consoleCss = readRepoFile('dashboard/console.css');
const viStrings = loadJson('dashboard/i18n/vi.json');
const enStrings = loadJson('dashboard/i18n/en.json');

let failureCount = 0;
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failureCount++;
}

// Source of one function, taken as a fixed-size window starting at its declaration.
function windowFrom(marker, length) {
  const at = workspaceJs.indexOf(marker);
  return workspaceJs.slice(at, at + length);
}

// --- Fix 1: the hover card hides whatever unread pill it cloned ---
check(
  'name card on hover hides the cloned unread pill',
  /\.ws-mini-tip \.notification-badge, \.ws-mini-tip \.ws-av-unread[^{]*\{ display: none !important; \}/.test(
    consoleCss,
  ),
);

// --- Fix 2, wiring: each tab has a dot, refreshed with the list and on tab change ---
// The right column's tabs come from one tab(name, icon, label, withDot) helper.
const tabHelperAddsDot = /withDot \? rightTabDotMarkup\(name\) : ''/.test(workspaceJs);
check(
  'History tab renders a dot',
  tabHelperAddsDot && /tab\('lichsu', '[^']+', '[^']+', true\)/.test(workspaceJs),
);
check(
  'Jobs tab renders a dot',
  tabHelperAddsDot && /tab\('viec', '[^']+', '[^']+', true\)/.test(workspaceJs),
);
const listRenderer = windowFrom('function drawList()', 400);
check(
  'list redraw also redraws the dots (unread and job counts trigger it)',
  listRenderer.includes('paintRightTabDots(root);'),
);
const tabSwitcher = windowFrom('function pickRightTab(tab)', 1200);
check('switching tabs redraws the dots', tabSwitcher.includes('paintRightTabDots(root);'));
check(
  'Jobs dot has a label in vi and en',
  !!viStrings['ws.rtab_jobs_need'] && !!enStrings['ws.rtab_jobs_need'],
);

// --- Fix 2, behaviour: run the two helpers from workspace.js inside a small sandbox ---
const helpersFrom = workspaceJs.indexOf('\tfunction rightTabDotMarkup(tab)');
const helpersTo = workspaceJs.indexOf('\tfunction unreadFilteredOut()');
const helperSource = workspaceJs.slice(helpersFrom, helpersTo);

const makeDot = (tab) => ({ hidden: true, getAttribute: () => tab });
const historyDot = makeDot('lichsu');
const jobsDot = makeDot('viec');
const tabStrip = { querySelectorAll: () => [historyDot, jobsDot] };

// The names below are the globals the helper code reads, so they keep workspace.js spelling.
const sandbox = {
  view: { loai: 'agent', jc: {}, un: {} },
  chon: { slug: 'a' },
  escapeHtml: (text) => String(text),
  t: (key) => key,
  unreadCount: (slug) => (sandbox.view.un[slug] ? sandbox.view.un[slug].n : 0),
  window: {
    NaotaAgentJobs: {
      statusOf: (job) => {
        if (!job) return '';
        if (job.needs_you || job.failed) return 'need';
        return job.running ? 'run' : '';
      },
    },
  },
};
sandbox.selectedItem = () => sandbox.chon;
vm.createContext(sandbox);
vm.runInContext(helperSource, sandbox);

const redraw = () => sandbox.paintRightTabDots(tabStrip);
const state = sandbox.view;

redraw();
check('nothing pending: both dots stay hidden', historyDot.hidden && jobsDot.hidden);

state.un.a = { n: 2 };
redraw();
check('unread replies elsewhere: History dot appears', !historyDot.hidden && jobsDot.hidden);

state.jc.a = { needs_you: 1 };
redraw();
check('a job waits on you: Jobs dot appears', !jobsDot.hidden);

state.jc.a = { running: 1 };
redraw();
check('a job that is just running gets no red dot', jobsDot.hidden);

state.jc.a = { failed: 1 };
state.loai = 'workflow';
redraw();
check('workflows never show a Jobs dot', jobsDot.hidden);

state.loai = 'agent';
sandbox.chon = null;
redraw();
check('no partner selected: both dots hidden', historyDot.hidden && jobsDot.hidden);

const jobsDotMarkup = sandbox.rightTabDotMarkup('viec');
check(
  'dot markup is hidden at first and carries its label',
  /hidden><\/span>/.test(jobsDotMarkup) && jobsDotMarkup.includes('ws.rtab_jobs_need'),
);

if (failureCount) {
  console.log('FAIL - ' + failureCount + ' check(s)');
  process.exit(1);
}
console.log('OK - ws rtab dots');
