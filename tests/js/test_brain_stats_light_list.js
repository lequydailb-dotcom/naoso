// Home screen counters (agents, skills, workflows) need nothing but how long each list is.
// So the agents request must skip the system prompts: in the speed review (item A4) the full
// payload weighed 75 KB gzipped, the light one 4 KB.
// Run: node tests/js/test_brain_stats_light_list.js
'use strict';
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const readDashboard = (name) => fs.readFileSync(path.join(repoRoot, 'dashboard', name), 'utf8');

let failureCount = 0;
function check(label, passed, detail) {
  const note = !passed && detail ? '  [' + detail + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failureCount++;
}

const appSource = readDashboard('app.js');
const fnStart = appSource.indexOf('async function loadBrainStats()');
const fnEnd = appSource.indexOf('window.loadBrainStats = loadBrainStats', fnStart);
check('app.js still defines loadBrainStats', fnStart !== -1 && fnEnd > fnStart);
const fnBody = appSource.slice(fnStart, fnEnd);

const BRAIN = '/brains/My Brain';
const LIGHT_QUERY = /[?&]prompt=0(&|$)/;

// Canned server replies, keyed by the first path segment of the request.
const replies = {
  skills: { skills: [{ slug: 's1' }, { slug: 's2' }] },
  workflows: { workflows: [{ slug: 'w1' }] },
  agents: { agents: [{ slug: 'a' }, { slug: 'b' }, { slug: 'c' }] },
};
const requestedUrls = [];
const statValues = {};

function fakeServer(url) {
  requestedUrls.push(url);
  const listName = url.split('?')[0].slice(1);
  const payload = replies[listName] || {};
  return Promise.resolve({ json: () => Promise.resolve(payload) });
}

function recordStat(id, value) {
  statValues[id] = value;
}

// Compile the real function body with our stand-ins for its three globals.
function buildLoader(fetchImpl, brainPathImpl) {
  const factory = new Function(
    'fetch',
    'currentBrainPath',
    'setStatValue',
    fnBody + '\nreturn loadBrainStats;',
  );
  return factory(fetchImpl, brainPathImpl, recordStat);
}

(async () => {
  await buildLoader(fakeServer, () => BRAIN)();

  const agentsUrl = requestedUrls.find((u) => u.startsWith('/agents')) || '';
  check('exactly one request per list', requestedUrls.length === 3, requestedUrls.join(' '));
  check('agents are requested in the light form', LIGHT_QUERY.test(agentsUrl), agentsUrl);
  check(
    'no heavy agents request remains',
    !requestedUrls.some((u) => u.startsWith('/agents') && !LIGHT_QUERY.test(u)),
  );
  check(
    'brain path is still passed and URL-encoded',
    agentsUrl.indexOf('brain=' + encodeURIComponent(BRAIN)) !== -1,
    agentsUrl,
  );
  check(
    'each counter equals its list length',
    statValues.statAgents === 3 && statValues.statSkills === 2 && statValues.statWorkflows === 1,
    JSON.stringify(statValues),
  );

  // At start-up the "/" menu and the + menu want this same list. When the address matches,
  // fetch-gop.js folds them all into one network request instead of firing another.
  global.window = { location: { origin: 'http://x' } };
  const coalescer = require(path.join(repoRoot, 'dashboard', 'fetch-gop.js'));
  const slashMenuUrl = '/agents' + '?prompt=0&brain=' + encodeURIComponent(BRAIN);
  const groupKey = (url) => coalescer.khoaGop(url, undefined, 'http://x');
  check(
    'chat-slash.js still builds the URL this test mirrors',
    readDashboard('chat-slash.js').indexOf("'?prompt=0&brain='") !== -1,
  );
  check('fetch-gop.js can coalesce this URL', groupKey(agentsUrl) !== '');
  check(
    'it rides the same request as the "/" menu',
    groupKey(agentsUrl) === groupKey(slashMenuUrl),
    agentsUrl + ' vs ' + slashMenuUrl,
  );

  // One list failing must leave a zero behind, not throw and block the remaining counters.
  requestedUrls.length = 0;
  const offlineAgents = (url) =>
    url.startsWith('/agents') ? Promise.reject(new Error('offline')) : fakeServer(url);
  await buildLoader(offlineAgents, () => 'brain')();
  check(
    'agents failing shows 0 while other counters stay',
    statValues.statAgents === 0 && statValues.statSkills === 2,
  );

  console.log(failureCount ? '\n' + failureCount + ' failed' : '\nall passed');
  process.exit(failureCount ? 1 : 0);
})();
