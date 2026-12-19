/* Helper for tests/python/test_agent_tags.py, not a test on its own. It reads the agent
   list exactly as GET /agents returns it (JSON on stdin), runs the REAL tag code of the
   Cộng sự page (workspace.js) and of the Studio page (studio.js), and prints the result
   as JSON so the Python test can compare it with how the server matches tags.

       node tests/js/agent_tags_ui_probe.js < agents.json

   No browser, no server, no model involved. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const { agents } = JSON.parse(fs.readFileSync(0, 'utf8'));

const sortedSlugs = (agentList) => agentList.map((agent) => agent.slug).sort();
const bucketSummary = (bucket) => ({ ten: bucket.ten, key: bucket.key, n: bucket.n });
// Results are keyed by arbitrary tag names, and "__proto__" is a valid tag, so these
// maps must have no prototype.
const bareMap = () => Object.create(null);

// workspace.js runs as a plain script that only needs a few browser globals.
const noopClassList = { add() {}, remove() {} };
global.window = {
  t: (key) => key,
  ic: () => '',
  matchMedia: () => ({ matches: false }),
  addEventListener() {},
  removeEventListener() {},
};
global.document = {
  body: { classList: noopClassList },
  getElementById: () => null,
  createElement: () => ({ classList: noopClassList, appendChild() {} }),
};
global.localStorage = { getItem: () => null, setItem() {} };
require(path.join(dashboardDir, 'workspace.js'));
const workspace = window.NaotaWorkspace;

// studio.js: cut out the tag section (from TAG_NONE to the end of filterByGroup) and run
// it in a VM context that supplies exactly the helpers it depends on.
function loadStudioTagCode() {
  const studioSource = fs.readFileSync(path.join(dashboardDir, 'studio.js'), 'utf8');
  const sectionStart = studioSource.indexOf("\tconst TAG_NONE = ' none';");
  const sectionEnd = studioSource.indexOf('\t// ---------- Frame wiring ----------');
  const sandbox = vm.createContext({
    DEFAULT_GROUP: 'Chung',
    groupOf: (item) => (item && String(item.group || '').trim()) || 'Chung',
    uiLocale: () => 'vi',
    t: (key) => key,
    escHtml: (text) => String(text),
    foldAccents: (text) => String(text).toLowerCase(),
    countGroups: () => ({}),
  });
  const exportLine = '\nthis.__S = { demTag: countTags, locTheoNhom: filterByGroup, tagCap: tagPairs };';
  vm.runInContext(studioSource.slice(sectionStart, sectionEnd) + exportLine, sandbox);
  return sandbox.__S;
}
const studio = loadStudioTagCode();

function probeWorkspace() {
  const report = {};
  // If demTag throws (older code broke on a "__proto__" tag), record the error, treat
  // the tag list as empty and keep probing the rest.
  let counted;
  try {
    counted = workspace.demTag(agents);
  } catch (err) {
    report.error = err.message;
    counted = { tags: [], khong: 0 };
  }
  report.buckets = counted.tags.map(bucketSummary);
  report.khong = counted.khong;

  report.filter = bareMap();
  for (const bucket of counted.tags) {
    report.filter[bucket.key] = sortedSlugs(workspace.loc(agents, '', bucket.key, true));
  }

  // Filtering by the DISPLAY name (what the older page and tests passed in) must give the
  // same result as filtering by key.
  report.filterByName = bareMap();
  for (const agent of agents) {
    for (const tagName of agent.tags || []) {
      report.filterByName[tagName] = sortedSlugs(workspace.loc(agents, '', tagName, true));
    }
  }

  // Older code had no dongChonTag (the picker was built straight into the DOM): report
  // null so the Python side counts it as broken instead of crashing here.
  const pickerRows = workspace.dongChonTag;
  report.ticks = pickerRows ? bareMap() : null;
  if (pickerRows) {
    for (const agent of agents) {
      const tickedRows = workspace.dongChonTag(agent, agents).filter((row) => row.on);
      report.ticks[agent.slug] = tickedRows.map((row) => row.key).sort();
    }
  }
  return report;
}

function probeStudio() {
  const counted = studio.demTag(agents);
  const report = { buckets: counted.tags.map(bucketSummary), filter: bareMap() };
  for (const bucket of counted.tags) {
    const matches = studio.locTheoNhom(agents, { cat: bucket.key, q: '' }, () => '', true);
    report.filter[bucket.key] = sortedSlugs(matches);
  }
  return report;
}

const result = { workspace: probeWorkspace(), studio: probeStudio() };
result.prototypeClean = {}.n === undefined && Object.prototype.n === undefined;
process.stdout.write(JSON.stringify(result));
