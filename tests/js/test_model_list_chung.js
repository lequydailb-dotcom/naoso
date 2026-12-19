/* The SHARED model picker body (dashboard/model-list.js).

       node tests/js/test_model_list_chung.js

   There used to be two versions: the model bar under the chat box (model-picker.js) drew the full
   search box and lock icons, while the assistant's Model field (studio.js) was a bare <select> with no
   search, and it FILTERED OUT providers without a key, so the user never learned they existed. A real
   bug.

   The two were merged into one body rather than copying the markup across, because a copy drifts on
   the very next edit. This test RUNS the render function with a fake fetch instead of grepping the file. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const repoRoot = path.join(__dirname, '..', '..');
const failed = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failed.push(label);
}

// ---------- fake stage: window + t() + ic() + fetch ----------
const requestedUrls = []; // every URL asked for, to check lazy loading and the cache
const catalogue = {
  'anthropic-cli': ['opus', 'sonnet', 'haiku'],
  'openai-oauth': ['gpt-5.6-codex', 'gpt-5.5-codex'],
};
const sandbox = vm.createContext({
  console,
  window: { t: (key) => 'T:' + key, ic: (name) => `<i data-ic="${name}"></i>` },
  fetch: async (url) => {
    requestedUrls.push(url);
    const providerId = decodeURIComponent((url.match(/provider=([^&]+)/) || [])[1] || '');
    if (providerId === 'no-net') throw new Error('mang hong');
    return { json: async () => ({ models: catalogue[providerId] || [] }) };
  },
});
sandbox.globalThis = sandbox;
vm.runInContext(
  fs.readFileSync(path.join(repoRoot, 'dashboard', 'model-list.js'), 'utf8'),
  sandbox,
);
const modelList = sandbox.window.NaotaModelList;
check(
  'the module attaches itself to window.NaotaModelList',
  !!(modelList && modelList.render && modelList.models),
);

const PROVIDERS = [
  { id: 'anthropic-cli', label: 'ANTHROPIC OAUTH (CLAUDE CODE)', configured: true },
  { id: 'openai-oauth', label: 'OPENAI OAUTH (CHATGPT)', configured: true },
  { id: 'anthropic-api', label: 'ANTHROPIC (API)', configured: false },
  { id: 'no-net', label: 'NHA HONG MANG', configured: true },
];
const renderWith = (options) => modelList.render({ providers: PROVIDERS, ...options });
const cliRequests = () => requestedUrls.filter((url) => url.includes('anthropic-cli')).length;

(async () => {
  // ---------- 1. the search box is always there (the old <select> had none) ----------
  let html = await renderWith({ expanded: 'anthropic-cli', searchId: 'xSearch' });
  check(
    'a search box with the id the caller chose',
    html.includes('class="mb-search"') && html.includes('id="xSearch"'),
    html.slice(0, 120),
  );
  check('the search box uses the main picker i18n key', html.includes('T:mpick.search_ph'));

  // ---------- 2. a provider WITHOUT a key: shown, locked, cannot be expanded ----------
  check('a provider without a key is still listed', html.includes('ANTHROPIC (API)'));
  check('it carries the .off class', /class="mb-prov off" data-prov=""/.test(html));
  check('it draws a lock', html.includes('data-ic="lock"'));
  check(
    'it offers a way to unlock it',
    html.includes('data-goto="models"') && html.includes('T:mpick.add_key'),
  );
  check(
    'it has NO data-prov (clicking does not expand it)',
    html.indexOf('data-prov="anthropic-api"') === -1,
  );

  // ---------- 3. only the expanded provider lists its models ----------
  check('the expanded provider lists its models', html.includes('data-model="sonnet"'));
  check(
    'a collapsed provider loads NO models (lazy, not everything up front like before)',
    html.indexOf('data-model="gpt-5.6-codex"') === -1 &&
      !requestedUrls.some((url) => url.includes('openai-oauth')),
    requestedUrls.join(' | '),
  );

  // ---------- 4. the selected model is marked ----------
  html = await renderWith({
    expanded: 'anthropic-cli',
    selected: { provider: 'anthropic-cli', model: 'opus' },
  });
  check(
    'the selected model gets .cur and a tick',
    /class="mb-item cur" data-prov="anthropic-cli" data-model="opus"/.test(html) &&
      html.includes('data-ic="check"'),
  );
  check(
    'OTHER models are not marked by mistake',
    /class="mb-item " data-prov="anthropic-cli" data-model="sonnet"/.test(html),
  );

  // ---------- 5. text filter ----------
  html = await renderWith({ expanded: 'anthropic-cli', filter: 'hai' });
  check('the filter keeps a matching model', html.includes('data-model="haiku"'));
  check('the filter drops a model that does not match', html.indexOf('data-model="sonnet"') === -1);
  // Search spans EVERY connected provider. The first draw still has providers loading (o.cho); the
  // caller waits and redraws, and only then can "no match" be concluded.
  const pendingDraw = { providers: PROVIDERS, expanded: 'anthropic-cli', filter: 'zzz' };
  await modelList.render(pendingDraw);
  await Promise.all(pendingDraw.cho);
  html = await renderWith({ expanded: 'anthropic-cli', filter: 'zzz' });
  check("no hits says 'no match' instead of a puzzling blank", html.includes('T:mpick.no_match'));

  // ---------- 6. one provider with a broken network does not take the picker down ----------
  html = await renderWith({ expanded: 'no-net' });
  check(
    'network failure: the picker still renders, only that provider is empty',
    html.includes('T:mpick.no_list') && html.includes('ANTHROPIC OAUTH (CLAUDE CODE)'),
  );

  // ---------- 7. cache: asking the same provider again does not hit the network ----------
  const countBefore = cliRequests();
  await renderWith({ expanded: 'anthropic-cli' });
  const countAfter = cliRequests();
  check(
    'cached: a redraw makes no extra /provider/models call',
    countBefore === countAfter,
    countBefore + ' -> ' + countAfter,
  );
  modelList.clearCache();
  await renderWith({ expanded: 'anthropic-cli' });
  check('clearCache() really asks again', cliRequests() === countAfter + 1);

  // ---------- 8. extraTop lets the caller add its own row (Studio adds "Default") ----------
  html = await renderWith({ expanded: 'anthropic-cli', extraTop: '<b>HANG-RIENG</b>' });
  const extraAt = html.indexOf('HANG-RIENG');
  check(
    'extraTop sits RIGHT BELOW the search box, above the provider list',
    extraAt > html.indexOf('class="mb-search"') && extraAt < html.indexOf('class="mb-prov'),
  );

  // ---------- 9. model names are HTML-escaped (an odd name must not become a tag) ----------
  catalogue['anthropic-cli'] = ['a"><script>x</script>'];
  modelList.clearCache();
  html = await renderWith({ expanded: 'anthropic-cli' });
  check(
    'model names are HTML-escaped',
    html.indexOf('<script>') === -1,
    html.slice(html.indexOf('mb-item'), 200),
  );

  console.log();
  if (failed.length) {
    console.log('THAT BAI ' + failed.length + ': ' + failed.join(', '));
    process.exit(1);
  }
  console.log('OK - test_model_list_chung: tat ca pass');
})();
