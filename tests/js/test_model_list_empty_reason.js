/* The shared model list (dashboard/model-list.js) for a provider that has NO list to offer.

       node tests/js/test_model_list_empty_reason.js

   On 13/11/2026 a user's picker showed "Could not load the model list" under OpenAI Compatible and no
   more. The server knew why all along (the `error` field of /provider/models: a wrong address, a rejected
   key, a seller with an empty catalogue) but the picker dropped it. Worse, that empty answer was cached
   for five minutes and served again, so the picker stayed empty well after the card was fixed on the
   Models page.

   This drives the real render with a fake fetch and a fake clock. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const repoRoot = path.join(__dirname, '..', '..');
const readDashboard = (...parts) =>
  fs.readFileSync(path.join(repoRoot, 'dashboard', ...parts), 'utf8');

const failed = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failed.push(label);
}

// ---------- fake server and clock ----------
let now = 1000000;
const requestLog = [];
const serverReply = {}; // provider id -> what /provider/models returns right now ('down' = network error)
const sandbox = vm.createContext({
  console,
  Date: { now: () => now },
  window: { t: (key) => 'T:' + key, ic: (name) => `<i data-ic="${name}"></i>` },
  fetch: async (url) => {
    const providerMatch = url.match(/provider=([^&]+)/);
    const providerId = decodeURIComponent((providerMatch || [])[1] || '');
    requestLog.push(providerId);
    const reply = serverReply[providerId];
    if (reply === 'down') throw new Error('network down');
    return { json: async () => reply };
  },
});
sandbox.globalThis = sandbox;
vm.runInContext(readDashboard('model-list.js'), sandbox);
const modelList = sandbox.window.NaotaModelList;

const PROVIDERS = [
  { id: 'openai-compat', label: 'OPENAI COMPATIBLE', configured: true },
  { id: 'anthropic-compat', label: 'CLAUDE COMPATIBLE', configured: true },
];
const requestsFor = (providerId) => requestLog.filter((id) => id === providerId).length;
const renderOpen = (providerId, extra) =>
  modelList.render({ providers: PROVIDERS, expanded: providerId, ...extra });
const nextTick = () => new Promise((resolve) => setTimeout(resolve, 0));

const REASON =
  'api.example.com did not return a model list (HTTP 404). <b>Open</b> the Models page.';

async function checkProvider(id) {
  // 1. An empty list shows the server's reason and points to the Models page.
  serverReply[id] = { models: [], live: false, error: REASON };
  let html = await renderOpen(id);
  check(id + ': the empty list still says there is no list', html.includes('T:mpick.no_list'));
  check(
    id + ": ...then the server's reason, escaped",
    html.includes(
      'api.example.com did not return a model list (HTTP 404). &lt;b&gt;Open&lt;/b&gt;',
    ),
    html,
  );
  check(
    id + ': ...and a link to the Models page',
    /class="mb-link" data-goto="models">T:mpick\.fix_on_models</.test(html),
    html,
  );
  check(
    id + ': why() hands the reason to a caller',
    modelList.why(id) === REASON,
    modelList.why(id),
  );

  // 2. Redrawing straight away does not ask again (one popup draws several times).
  const requestsBefore = requestsFor(id);
  await renderOpen(id);
  check(
    id + ': a redraw seconds later reuses the answer',
    requestsFor(id) === requestsBefore,
    requestsFor(id) - requestsBefore,
  );

  // 3. Opening it later asks AGAIN instead of replaying the stale empty list.
  now += 10 * 1000;
  serverReply[id] = { models: ['fixed-model'], live: true };
  check(id + ': a stale empty answer counts as not loaded', modelList.peek(id) === null);
  html = await renderOpen(id);
  check(
    id + ': opened again later, the picker shows the list as it is now',
    html.includes('data-model="fixed-model"') && !html.includes('T:mpick.no_list'),
    html,
  );
  check(id + ': ...and the reason is cleared', modelList.why(id) === '');

  // noWait (the chat composer): a stale empty answer draws "loading" and waits, never the old empty line.
  serverReply[id] = { models: [], live: false, error: REASON };
  modelList.clearCache();
  await modelList.models(id);
  now += 10 * 1000;
  serverReply[id] = { models: ['late-model'], live: true };
  const composerOptions = { providers: PROVIDERS, expanded: id, noWait: true };
  html = await modelList.render(composerOptions);
  check(
    id + ": noWait draws 'loading' for a stale empty answer",
    html.includes('T:mpick.loading') && composerOptions.cho.length === 1,
    html,
  );
  await Promise.all(composerOptions.cho);
  html = await renderOpen(id, { noWait: true });
  check(id + ': ...and then the list', html.includes('data-model="late-model"'), html);

  // 4. A list already in hand survives a network failure.
  now += 6 * 60 * 1000; // beyond the five-minute refresh
  serverReply[id] = 'down';
  await modelList.models(id); // hands back the old list and refreshes in the background
  await nextTick();
  await nextTick();
  check(
    id + ': a failed refresh keeps the list in hand',
    JSON.stringify(await modelList.models(id)) === JSON.stringify(['late-model']),
    JSON.stringify(modelList.peek(id)),
  );

  // 5. A first load that fails outright: empty, no invented reason, link still present.
  modelList.clearCache();
  html = await renderOpen(id);
  check(
    id + ': a failed first load shows the plain line and the link',
    html.includes('T:mpick.no_list') &&
      html.includes('data-goto="models"') &&
      modelList.why(id) === '',
    html,
  );
  modelList.clearCache();
}

(async () => {
  for (const provider of PROVIDERS) await checkProvider(provider.id);

  // 6. Search works on what is in hand, so a dead gateway is not asked on every keystroke.
  serverReply['openai-compat'] = { models: [], live: false, error: 'x' };
  serverReply['anthropic-compat'] = { models: ['claude-x'], live: true };
  await modelList.models('openai-compat');
  await modelList.models('anthropic-compat');
  now += 60 * 1000;
  const requestsBefore = requestsFor('openai-compat');
  const searchOptions = { providers: PROVIDERS, filter: 'claude' };
  const searchHtml = await modelList.render(searchOptions);
  check(
    'search does not ask the empty provider again',
    requestsFor('openai-compat') === requestsBefore && searchOptions.cho.length === 0,
    searchOptions.cho.length,
  );
  check(
    "search still finds the other provider's model",
    searchHtml.includes('data-model="claude-x"'),
    searchHtml,
  );

  // 7. The Models page drops the cached lists after a key or gateway changes.
  const consoleJs = readDashboard('console.js');
  check(
    'console.js has forgetModelLists() calling clearCache',
    /function forgetModelLists\(\)[\s\S]{0,160}NaotaModelList\.clearCache\(\)/.test(consoleJs),
  );
  check(
    'saving the model section forgets the lists',
    /if \(section === 'model'\) \{\s*forgetModelLists\(\);/.test(consoleJs),
  );
  const forgetCalls = consoleJs.split('forgetModelLists();').length - 1;
  check(
    'every gateway connect (old card forms and the key sheet) forgets them as well',
    forgetCalls >= 4,
    forgetCalls,
  );
  for (const lang of ['vi', 'en']) {
    const dictionary = JSON.parse(readDashboard('i18n', lang + '.json'));
    check(lang + '.json has mpick.fix_on_models', !!dictionary['mpick.fix_on_models']);
  }

  if (failed.length) {
    console.log('\n' + failed.length + ' FAILED:\n  - ' + failed.join('\n  - '));
    process.exit(1);
  }
  console.log('\nAll green.');
})();
