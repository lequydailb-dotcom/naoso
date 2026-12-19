/* After an update, a page that loaded too early heals on its own.

       node tests/js/test_hoi_suc_sau_cap_nhat.js

   The bug: the update button reloaded the tab while the server, or the tunnel in front of it,
   was still starting. The dictionary, /version and /settings all came back as an HTML error
   page, so menus showed bare keys like `nav.group.bo_nao`, the version label stayed on its
   fallback, Safari complained that the string did not match the pattern, and no retry ever
   happened. What this file holds in place:
   - dashboard/i18n/index.js fetches the base dictionary again and, when it finally loads,
     reloads a fresh tab whose chat box is empty, or just repaints the labels if the owner is
     mid-sentence;
   - the update flow in freshness.js reloads only once the server has answered JSON twice;
   - the background loops checked during the same audit stay cheap. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const REPO = path.join(__dirname, '../..');
const KEY = 'nav.group.bo_nao';
const failed = [];

function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function source(relPath) {
  return fs.readFileSync(path.join(REPO, relPath), 'utf8');
}

// A response whose body is not JSON, like the proxy error page the phone received.
function brokenResponse() {
  return {
    ok: true,
    json: () => Promise.reject(new SyntaxError('The string did not match the expected pattern.')),
  };
}

function dictionaryResponse(url) {
  const label = /vi\.json$/.test(url) ? 'Bộ não' : 'Brain';
  return { ok: true, json: () => Promise.resolve({ [KEY]: label }) };
}

/* Boots dashboard/i18n/index.js inside a sandbox. The first `failingRequests` requests for
   vi.json get a broken body; `draft` is whatever sits in the chat box. */
function bootPage({ failingRequests, draft }) {
  let requestCount = 0;
  const probe = { reloads: 0, events: 0, session: {} };

  const sandbox = {
    setTimeout,
    clearTimeout,
    Promise,
    Object,
    JSON,
    Math,
    Date,
    String,
    Number,
    addEventListener() {},
    dispatchEvent() {
      probe.events++;
    },
  };
  sandbox.window = sandbox;
  sandbox.CustomEvent = function (type, init) {
    this.type = type;
    this.detail = init && init.detail;
  };
  sandbox.fetch = (url) => {
    requestCount++;
    const serverStillDown = /\/i18n\/vi\.json$/.test(url) && requestCount <= failingRequests;
    return Promise.resolve(serverStillDown ? brokenResponse() : dictionaryResponse(url));
  };
  sandbox.localStorage = { getItem: () => 'vi', setItem() {} };
  sandbox.sessionStorage = {
    getItem: (name) => probe.session[name] || null,
    setItem: (name, value) => {
      probe.session[name] = value;
    },
  };
  sandbox.navigator = { languages: ['vi-VN'] };
  sandbox.location = {
    reload() {
      probe.reloads++;
    },
  };
  const chatBox = { value: draft || '' };
  sandbox.document = {
    documentElement: { setAttribute() {} },
    cookie: '',
    querySelectorAll: () => [],
    getElementById: (id) => (id === 'chatInput' ? chatBox : null),
  };

  vm.createContext(sandbox);
  vm.runInContext(source('dashboard/i18n/index.js'), sandbox);
  probe.t = (name) => sandbox.t(name);
  probe.calls = () => requestCount;
  return probe;
}

async function checkDictionaryRecovery() {
  // Server comes back after one failed try, chat box empty: exactly one reload.
  let tab = bootPage({ failingRequests: 1 });
  await sleep(50);
  check('server not ready at boot: labels start out as bare keys', tab.t(KEY) === KEY);
  await sleep(1300);
  check('a second dictionary request goes out after about a second', tab.calls() >= 2);
  check('an untouched new tab reloads once the dictionary arrives', tab.reloads === 1);

  // The owner already typed something: keep the page, repaint the labels.
  tab = bootPage({ failingRequests: 1, draft: 'đang gõ dở' });
  await sleep(1400);
  check('owner is typing: no reload pulls the text away', tab.reloads === 0);
  check('owner is typing: labels refresh from the dictionary in place', tab.t(KEY) === 'Bộ não');

  // A reload was just done (marked in sessionStorage): do not loop.
  tab = bootPage({ failingRequests: 1 });
  tab.session['naota.i18n_reload_at'] = String(Date.now());
  await sleep(1400);
  check('no second self-reload inside 30 seconds', tab.reloads === 0 && tab.t(KEY) === 'Bộ não');

  // Server fine from the start: nothing extra happens.
  tab = bootPage({ failingRequests: 0 });
  await sleep(1200);
  check(
    'normal boot: a single request and no reload',
    tab.calls() === 1 && tab.reloads === 0 && tab.t(KEY) === 'Bộ não',
  );
}

function countMatches(text, pattern) {
  return (text.match(pattern) || []).length;
}

function checkUpdateFlow(freshness, consoleJs) {
  check(
    'freshness.js exposes NaotaReloadWhenReady',
    /window\.NaotaReloadWhenReady = reloadWhenServerReady;/.test(freshness),
  );
  check(
    'ready means /app-version and vi.json parse as JSON two times running, give up after 90 s',
    /softJson\('\/app-version'\), softJson\('\/static\/i18n\/vi\.json'\)/.test(freshness) &&
      /const READY_GIVE_UP_MS = 90000;/.test(freshness) &&
      /const giveUp = Date\.now\(\) - waitingSince > READY_GIVE_UP_MS;/.test(freshness) &&
      /if \(goodRounds >= 2 \|\| giveUp\) reloadPage\(\);/.test(freshness),
  );
  check(
    'a new version noticed mid-update is routed through the ready check',
    /if \(window\.__naotaUpdating\) reloadWhenServerReady\(\);\s*else offerNewVersion\(/.test(freshness),
  );
  check(
    'all update success paths in console.js reload through the ready check',
    countMatches(consoleJs, /setTimeout\(_taiLaiKhiSan, 1500\)/g) === 4 &&
      !/setTimeout\(\(\) => location\.reload\(\), 1500\)/.test(consoleJs),
  );
  check(
    'the version label falls back to the naota-fresh block before the built-in constant',
    /JSON\.parse\(document\.getElementById\(['"]naota-fresh['"]\)\.textContent\)\.version \|\| APP_VERSION/.test(
      consoleJs,
    ),
  );
}

function checkIdleLoops(freshness, consoleJs) {
  check(
    'freshness.js hashes each asset group only once on a device',
    /if \(alreadyVerified\(\)\) return;/.test(freshness) &&
      /const matched = stale\.length === 0;\s*rememberVerified\(matched\);/.test(freshness),
  );

  const petJs = source('dashboard/pet.js');
  check(
    'the pet renders at 30 fps when idle and 15 fps when dozing',
    /if \(dozing\) return 66;\s*return state === 'idle' && now - pointerAt > 1600 && nodUntil <= now \? 33 : 0;/.test(
      petJs,
    ),
  );

  const appJs = source('dashboard/app.js');
  // Hidden tab or a management page in front: the starfield requests no frames at all and has
  // no polling timer; it waits until the tab returns or `in-console` leaves <body>. Earlier it
  // asked for every frame just to bail out. Full picture lives in test_idle_and_page_leaks.js.
  check(
    'starfield stays parked behind management pages until something wakes it',
    /const parkedNow = \(\) => document\.hidden \|\| document\.body\.classList\.contains\('in-console'\);/.test(
      appJs,
    ) &&
      /if \(parkWatch\) sleeping = true;\n\s*else setTimeout\(wakeFn, STARS_PARKED_MS\);/.test(
        appJs,
      ) &&
      /else if \(isAway\) wakeFn\(\);/.test(appJs) &&
      /if \(isAway \|\| delayLeft > 0\) return;/.test(appJs),
  );
  check(
    'opening the app on another page pauses the brain graph as soon as it is built',
    /await rebuildGraph\(\);\n[\s\S]{0,300}window\.NaotaRecomputeGraph\(\)/.test(appJs) &&
      /window\.NaotaRecomputeGraph = recomputeGraph;/.test(consoleJs),
  );
}

async function main() {
  await checkDictionaryRecovery();

  const freshness = source('dashboard/freshness.js');
  const consoleJs = source('dashboard/console.js');
  checkUpdateFlow(freshness, consoleJs);
  checkIdleLoops(freshness, consoleJs);

  if (failed.length) {
    console.log('\nFAIL - test_hoi_suc_sau_cap_nhat: ' + failed.length);
    process.exit(1);
  }
  console.log('\nOK - test_hoi_suc_sau_cap_nhat: all pass');
  process.exit(0);
}

main();
