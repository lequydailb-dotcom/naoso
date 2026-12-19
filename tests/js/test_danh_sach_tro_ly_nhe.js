/* Assistant lists ask for the LIGHT payload; the editor fetches the system prompt itself.

       node tests/js/test_danh_sach_tro_ly_nhe.js

   Why (measured, see tests/python/test_agents_danh_sach_nhe.py): GET /agents on a brain with
   14 assistants returned 366 KB, 363 KB of it the per-assistant system prompts that the left
   column never displays. Every list request must therefore send `prompt=0`.

   That opens a silent DATA-LOSS trap. List entries no longer carry `prompt`, so an editor that
   simply copied the entry into the textarea would show it EMPTY, exactly like an assistant
   with no prompt yet. Rename it, press Save, and the real prompt is overwritten with nothing.
   Hence the editor calls /agents/get, and if that call fails the form must NOT open. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const readDashboard = (name) => fs.readFileSync(path.join(repoRoot, 'dashboard', name), 'utf8');
const studioSource = readDashboard('studio.js');
const workspaceSource = readDashboard('workspace.js');
const chatbotsSource = readDashboard('chatbots.js');
const viStrings = JSON.parse(readDashboard('i18n/vi.json'));
const enStrings = JSON.parse(readDashboard('i18n/en.json'));

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// ---- Every place that loads a LIST asks for the light payload
// workspace.js also asks for Naota Core first (system=1).
check(
  'workspace.js (Partners left column) sends prompt=0',
  /getJson\('\/agents\?brain=' \+ brainParam \+ '&prompt=0&system=1'\)/.test(workspaceSource),
);
check(
  'studio.js loadAgents (card grid) sends prompt=0',
  /\/agents\?\$\{brainQuery\(\)\}&prompt=0`\);\s*\n\s*agentView\.agents/.test(studioSource),
);
check(
  'studio.js editWorkflow (per-step agent picker) sends prompt=0',
  /\/agents\?\$\{brainQuery\(\)\}&prompt=0`\);\s*\n\s*const agents = listing\.agents/.test(
    studioSource,
  ),
);
check(
  'chatbots.js (bot agent picker) sends prompt=0',
  /'\/agents\?brain=' \+ encodeURIComponent\(brainPath \|\| 'brain'\) \+ '&prompt=0'/.test(
    chatbotsSource,
  ),
);

// CANARY: any /agents list call that forgets prompt=0 pulls the 366 KB back in. Look at the
// whole call line rather than stopping at the closing quote: workspace and chatbots build the
// URL with +, so "&prompt=0" sits in a later piece and a quote cut would flag them wrongly.
// studio.js builds the brain part with brainQuery(), so `/agents?${` is a list call too.
const LIST_URLS = ['/agents?brain=', '/agents?${'];
function nextListCall(source, from) {
  const hits = LIST_URLS.map((url) => source.indexOf(url, from)).filter((n) => n !== -1);
  return hits.length ? Math.min(...hits) : -1;
}
function callsMissingLightFlag(fileName, source) {
  const offenders = [];
  for (let at = nextListCall(source, 0); at !== -1; at = nextListCall(source, at + 1)) {
    const callLine = source.slice(at, at + 160).split('\n')[0];
    // `/resonance/agents?brain=` is a different endpoint (team chat resonance state) that never
    // includes system prompts.
    const isResonance = source.slice(Math.max(0, at - 10), at) === '/resonance';
    if (!isResonance && callLine.indexOf('prompt=0') === -1) {
      offenders.push(fileName + ': ' + callLine.slice(0, 90));
    }
  }
  return offenders;
}
const missingFlag = [
  ...callsMissingLightFlag('studio.js', studioSource),
  ...callsMissingLightFlag('workspace.js', workspaceSource),
  ...callsMissingLightFlag('chatbots.js', chatbotsSource),
];
check(
  'CANARY: no /agents list call left without prompt=0  [' + missingFlag.join(' | ') + ']',
  missingFlag.length === 0,
);

// ---- The editor loads the prompt itself, and on failure the form stays closed
const fetchStart = studioSource.indexOf('async function fetchFullAgent(');
const fetchSource = studioSource.slice(fetchStart, studioSource.indexOf('\n\t}', fetchStart));
check('fetchFullAgent() exists', fetchStart !== -1);
check(
  'fetchFullAgent calls /agents/get with the slug and the brain',
  /\/agents\/get\?slug=\$\{encodeURIComponent\(agent\.slug\)\}&\$\{brainQuery\(\)\}/.test(fetchSource) &&
    /const brainQuery = \(\) => `brain=\$\{encodeURIComponent\(currentBrain\(\)\)\}`;/.test(studioSource),
);
check(
  'a new assistant (no slug yet) makes no network call',
  /if \(!agent \|\| !agent\.slug\) return null;/.test(fetchSource),
);
check(
  'a caller already holding the full record gets it back without a refetch',
  /if \(typeof agent\.prompt === 'string'\) return agent;/.test(fetchSource),
);
check(
  'CANARY: failure returns false, never an empty string (that is how prompts get lost)',
  /return false;/.test(fetchSource) &&
    fetchSource.indexOf("prompt: ''") === -1 &&
    fetchSource.indexOf("|| ''") === -1 &&
    fetchSource.indexOf('|| ""') === -1,
);

const editStart = studioSource.indexOf('async function editAgent(');
const editSource = studioSource.slice(editStart, studioSource.indexOf('\n\tfunction ', editStart));
// The load-error screen (message and retry button) lives in its own helper just above.
const loadErrorSource = studioSource.slice(studioSource.indexOf('function showLoadError('), editStart);
check(
  'editAgent loads form data and prompt IN PARALLEL (no extra network round trip)',
  /Promise\.all\(\[loadFormSources\(\), fetchFullAgent\(agent\)\]\)/.test(editSource),
);
const failureAt = editSource.indexOf('if (full === false) {');
const useFullAt = editSource.indexOf('if (full) agent = full;');
check(
  'CANARY: a failed fetch stops before the form is built',
  /if \(full === false\) \{\s*showLoadError\(agent, settings, showModal\);\s*return;\s*\}/.test(
    editSource,
  ) &&
    failureAt < useFullAt &&
    useFullAt < editSource.indexOf('agentFormHtml('),
);
check(
  'a retry button keeps the user from getting stuck',
  /#agRetry'\)\.onclick = \(\) => editAgent\(agent, options\)/.test(loadErrorSource),
);
check('the form is built from the full record', /if \(full\) agent = full;/.test(editSource));

// ---- The error text comes from the dictionary in both languages
check(
  'studio.ag_load_err exists in vi.json and en.json',
  !!viStrings['studio.ag_load_err'] && !!enStrings['studio.ag_load_err'],
);
check(
  'editAgent uses that key instead of hard-coded text',
  /t\('studio\.ag_load_err'\)/.test(loadErrorSource),
);

console.log();
if (failed.length) {
  console.log('FAILED ' + failed.length + ': ' + failed.join(', '));
  process.exit(1);
}
console.log('OK - assistant lists use the light payload');
