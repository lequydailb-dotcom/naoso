/* Performance phase 3: what the service worker serves when the server is out of reach.

       node tests/js/test_hieu_nang_gd3.js

   Normally sw.js caches nothing at all (its header explains why: a caching worker keeps serving
   old code after each update). There is one small exception. The "/" page and the i18n
   dictionaries always go to the server first and use its reply; only when the server cannot be
   reached (network error, 502, 503, 504, 520-530) is the last good copy served, so the owner sees
   Naota with the "Reconnecting" pill rather than an error page. freshness.js then checks the
   version straight away and reloads an outdated shell once the server is back. The pet's CSS rest
   is covered elsewhere (test_pet_nghi_yen.js). */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const repoRoot = path.join(__dirname, '../..');
const readRepoFile = (relative) => fs.readFileSync(path.join(repoRoot, relative), 'utf8');

const failures = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failures.push(label);
}

const ORIGIN = 'https://naota.example';
const NOT_HANDLED = 'untouched';

const workerSource = readRepoFile('dashboard/sw.js');
check(
  'push and notification click handlers are still registered',
  /addEventListener\(["']push["']/.test(workerSource) &&
    /addEventListener\(["']notificationclick["']/.test(workerSource),
);

// Load sw.js into a sandbox with an in-memory cache and a network function the test drives.
function bootWorker(network) {
  const cached = {};
  const listeners = {};
  const fakeSelf = {
    location: { origin: ORIGIN },
    addEventListener: (type, handler) => {
      listeners[type] = handler;
    },
    skipWaiting() {},
    clients: { claim: async () => {} },
    registration: {},
  };
  const fakeCaches = {
    open: async () => ({
      put: async (key, response) => {
        cached[key] = response;
      },
    }),
    match: async (key) => cached[key],
    keys: async () => [],
    delete: async () => true,
  };
  const sandbox = vm.createContext({
    self: fakeSelf,
    caches: fakeCaches,
    fetch: network,
    URL,
    Promise,
    console,
  });
  vm.runInContext(workerSource, sandbox);

  // Fire one fetch event; returns NOT_HANDLED when the worker leaves it to the browser.
  async function request(url, mode) {
    let answer = NOT_HANDLED;
    listeners.fetch({
      request: { url, method: 'GET', mode: mode || 'cors' },
      respondWith: (pending) => {
        answer = pending;
      },
    });
    return answer === NOT_HANDLED ? answer : await answer;
  }
  return { request, cached };
}

function fakeResponse(status, body) {
  const response = { ok: status === 200, status, redirected: false };
  if (status === 200) response.body = body;
  response.clone = function () {
    return this;
  };
  return response;
}

(async () => {
  const server = { reachable: true, status: 200 };
  const network = async (req) => {
    if (!server.reachable) throw new TypeError('Failed to fetch');
    return fakeResponse(server.status, 'fresh ' + req.url);
  };
  const worker = bootWorker(network);
  const homeUrl = ORIGIN + '/';
  const dictionaryUrl = ORIGIN + '/static/i18n/vi.json';

  const passThroughCases = [
    ['an API call is left to the browser', ORIGIN + '/settings'],
    ['a static script is left alone too', ORIGIN + '/static/app.js?v=1'],
    ['a request to another site is left alone', 'https://cdn.example/x.js'],
  ];
  for (const [label, url] of passThroughCases) {
    check(label, (await worker.request(url)) === NOT_HANDLED);
  }

  const firstHome = await worker.request(homeUrl, 'navigate');
  check(
    'opening / while the server is up: server page served, and a copy is stored',
    firstHome.body === 'fresh ' + homeUrl && !!worker.cached[homeUrl],
  );
  await worker.request(dictionaryUrl);
  check('the dictionary gets stored as well', !!worker.cached[dictionaryUrl]);

  server.reachable = false;
  const offlineHome = await worker.request(homeUrl, 'navigate');
  check(
    'server unreachable (network error): stored page is served',
    offlineHome.body === 'fresh ' + homeUrl,
  );

  server.reachable = true;
  server.status = 502;
  const gatewayDictionary = await worker.request(dictionaryUrl);
  check(
    'server replies 502: stored dictionary is served',
    gatewayDictionary && gatewayDictionary.body === 'fresh ' + dictionaryUrl,
  );

  server.status = 500;
  const serverErrorHome = await worker.request(homeUrl, 'navigate');
  check(
    'a 500 is a genuine reply and goes through, not masked by an old copy',
    serverErrorHome.status === 500,
  );

  server.status = 200;
  const recoveredHome = await worker.request(ORIGIN + '/?x=1', 'navigate');
  check('server back up: fresh content again', recoveredHome.body === 'fresh ' + ORIGIN + '/?x=1');

  const freshnessSource = readRepoFile('dashboard/freshness.js');
  check(
    'freshness.js checks the version shortly after load, retrying until the server replies',
    /function earlyVersionCheck\(attempt\)/.test(freshnessSource) &&
      /const EARLY_CHECK_DELAY_MS = 2500;/.test(freshnessSource) &&
      /later\(\(\) => earlyVersionCheck\(0\), EARLY_CHECK_DELAY_MS\);/.test(freshnessSource) &&
      /const EARLY_MAX_TRIES = 24;/.test(freshnessSource) &&
      /if \(attempt < EARLY_MAX_TRIES\) later\(\(\) => earlyVersionCheck\(attempt \+ 1\)/.test(
        freshnessSource,
      ),
  );
  check(
    'an outdated shell reloads on its own only on a fresh page with an empty chat box, at most every 30 s',
    /const YOUNG_PAGE_MS = 120000;/.test(freshnessSource) &&
      /const AUTO_RELOAD_GAP_MS = 30000;/.test(freshnessSource) &&
      /const typing = !!\(chatBox && chatBox\.value\.trim\(\)\);/.test(freshnessSource) &&
      /now - openedAt < YOUNG_PAGE_MS && !typing && now - lastAuto > AUTO_RELOAD_GAP_MS/.test(
        freshnessSource,
      ),
  );
  check(
    'the worker registers for every user in a secure context (it used to need push turned on)',
    /'serviceWorker' in navigator && window\.isSecureContext/.test(freshnessSource) &&
      /register\('\/sw\.js', \{ scope: '\/' \}\)/.test(freshnessSource),
  );

  if (failures.length) {
    console.log('\nFAIL - test_hieu_nang_gd3: ' + failures.length);
    process.exit(1);
  }
  console.log('\nOK - test_hieu_nang_gd3: all pass');
})();
