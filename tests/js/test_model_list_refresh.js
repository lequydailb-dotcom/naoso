/* NaotaModelList.refresh must go back to the server even if a cached list exists.

       node tests/js/test_model_list_refresh.js

   What went wrong: the Models page offered just 3 GPT models. Its picker opened from `peek` and
   only fetched when the cache was empty, so a list saved earlier from an account that was since
   turned off (3 models) kept showing while the active account had 10. Now the picker paints the
   cached list first and then repaints from `refresh`.

   model-list.js runs for real here, against a stubbed fetch and a controllable clock. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const repoRoot = path.join(__dirname, '..', '..');
const failed = [];
function check(label, passed, detail) {
  const extra = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + extra);
  if (!passed) failed.push(label);
}

const PROVIDER = 'openai-oauth';
const OLD_THREE = ['gpt-6-luna', 'gpt-5.6-terra', 'gpt-5.6-luna'];
const CURRENT_TEN = [
  'gpt-6.2-sol',
  'gpt-6.2-astra',
  'gpt-6.1-terra',
  'gpt-6.1-sol',
  'gpt-6-astra',
  'gpt-6-sol',
  'gpt-6-luna',
  'gpt-5.6-sol',
  'gpt-5.6-terra',
  'gpt-5.6-luna',
];

// Stand-in for the backend. The reply is picked when the request arrives; if a gate is set, the
// response is held back until the test opens it.
const server = {
  now: 1000000,
  requests: [],
  reply: { models: OLD_THREE, live: true },
  gate: null,
  openGate: null,
  closeGate() {
    this.gate = new Promise((resolve) => (this.openGate = resolve));
  },
};

function loadModelList() {
  const sandbox = {
    window: { t: (key) => 'T:' + key, ic: () => '' },
    Date: { now: () => server.now },
    fetch: async (url) => {
      server.requests.push(url);
      const body = server.reply;
      if (server.gate) await server.gate;
      return { json: async () => body };
    },
    console,
  };
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  const source = fs.readFileSync(path.join(repoRoot, 'dashboard', 'model-list.js'), 'utf8');
  vm.runInContext(source, sandbox);
  return sandbox.window.NaotaModelList;
}

const modelList = loadModelList();
const cachedCount = () => (modelList.peek(PROVIDER) || []).length;

// A cached list well inside the 5-minute freshness window must not stop refresh from asking.
async function refreshIgnoresFreshCache() {
  await modelList.models(PROVIDER);
  check('the first load caches the old 3-model list', cachedCount() === 3);

  server.now += 10 * 1000;
  server.reply = { models: CURRENT_TEN, live: true };
  const sentBefore = server.requests.length;

  const fromModels = await modelList.models(PROVIDER);
  check(
    'CANARY: models() within the window returns the cache and sends nothing',
    fromModels.length === 3 && server.requests.length === sentBefore,
  );

  const refreshed = await modelList.refresh(PROVIDER);
  check('refresh sends a request despite a fresh cache', server.requests.length === sentBefore + 1);
  check(
    'refresh resolves with what the server has now (10)',
    refreshed.length === 10,
    refreshed.length,
  );
  check('the new list replaces the cache for later readers', cachedCount() === 10);
  check(
    'the request carries refresh=1 so the server bypasses its cache as well',
    /refresh=1/.test(server.requests[server.requests.length - 1]),
  );
}

// Two pickers opening together should share a single request.
async function concurrentRefreshesShareRequest() {
  server.closeGate();
  const sentBefore = server.requests.length;
  const first = modelList.refresh(PROVIDER);
  const second = modelList.refresh(PROVIDER);
  check(
    'two simultaneous refreshes send one request',
    server.requests.length === sentBefore + 1,
    server.requests.length - sentBefore,
  );
  server.openGate();
  server.gate = null;
  const [firstList, secondList] = await Promise.all([first, second]);
  check('both callers receive the answer', firstList.length === 10 && secondList.length === 10);
}

// Switching account on the Models page calls clearCache; a reply requested before that is stale.
async function clearCacheDropsInFlightReply() {
  server.openGate = null;
  server.closeGate();
  server.reply = { models: ['old-account-model'], live: true };
  const inFlight = modelList.refresh(PROVIDER);
  modelList.clearCache();
  server.gate = null;
  server.reply = { models: ['new-account-model'], live: true };
  server.openGate();
  await inFlight;
  check(
    'a reply requested before clearCache is thrown away',
    modelList.peek(PROVIDER) === null,
    String(modelList.peek(PROVIDER)),
  );
  const next = await modelList.refresh(PROVIDER);
  check('the following refresh fetches the new account list', next[0] === 'new-account-model');
}

async function main() {
  check('refresh is exported', typeof modelList.refresh === 'function');
  await refreshIgnoresFreshCache();
  await concurrentRefreshesShareRequest();
  await clearCacheDropsInFlightReply();

  console.log();
  if (failed.length) {
    console.log(failed.length + ' FAIL');
    process.exit(1);
  }
  console.log('All model-list refresh tests passed.');
}

main();
