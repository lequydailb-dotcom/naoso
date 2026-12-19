// Model picker (model-list.js). Three agreed rules:
//  1. Connected providers come first, locked ones sink to the bottom.
//  2. An empty `expanded` collapses everything (clicking the open provider again closes it).
//  3. A search term looks across EVERY connected provider; matching a provider's name shows
//     that whole provider.
// Run: node tests/js/test_model_list_nha_ket_noi.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const pickerSource = fs.readFileSync(
  path.join(__dirname, '..', '..', 'dashboard', 'model-list.js'),
  'utf8',
);

// Models each provider "returns" from the fake server. Locked providers have none.
const MODELS_BY_PROVIDER = {
  'anthropic': ['opus-5', 'sonnet-5', 'haiku-4-5'],
  'openrouter': ['openai/gpt-5', 'anthropic/sonnet-5', 'meta/llama-4'],
  'a-khoa': [],
  'b-khoa': [],
};
const PROVIDERS = [
  { id: 'a-khoa', label: 'A Khoa', configured: false },
  { id: 'anthropic', label: 'Anthropic', configured: true },
  { id: 'b-khoa', label: 'B Khoa', configured: false },
  { id: 'openrouter', label: 'OpenRouter', configured: true },
];

// model-list.js runs as a browser script, so the sandbox doubles as `window`.
const sandbox = {
  t: (key) => ({ 'mpick.more': 'con {n}' })[key] || key,
  fetch: (url) => {
    const providerId = decodeURIComponent(/provider=([^&]+)/.exec(url)[1]);
    const models = MODELS_BY_PROVIDER[providerId] || [];
    return Promise.resolve({ json: () => Promise.resolve({ models }) });
  },
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(pickerSource, sandbox);
const modelList = sandbox.NaotaModelList;

let failureCount = 0;
function check(label, passed) {
  console.log((passed ? 'PASS ' : 'FAIL ') + label);
  if (!passed) failureCount++;
}

// Pull the visible provider headings and model ids out of the rendered markup.
const providerHeadings = (html) =>
  [...html.matchAll(/class="mb-prov[^"]*" data-prov="([^"]*)"><span>([^<]*)/g)].map((m) => m[2]);
const modelIds = (html) => [...html.matchAll(/data-model="([^"]*)"/g)].map((m) => m[1]);
const sameList = (actual, expected) => JSON.stringify(actual) === JSON.stringify(expected);
const renderWith = (extra) => modelList.render({ providers: PROVIDERS, ...extra });

(async () => {
  // Rule 1: connected first, each group keeping its original order.
  let html = await renderWith({ expanded: 'anthropic' });
  check(
    'connected providers on top, locked ones below',
    sameList(providerHeadings(html), ['Anthropic', 'OpenRouter', 'A Khoa', 'B Khoa']),
  );
  check(
    'the open provider lists its models',
    sameList(modelIds(html), MODELS_BY_PROVIDER.anthropic),
  );

  // Rule 2: nothing expanded means no provider is open.
  html = await renderWith({ expanded: '' });
  check(
    'empty expanded shows no models at all',
    modelIds(html).length === 0 && providerHeadings(html).length === 4,
  );

  // Rule 3: search across providers. On the first pass openrouter is not loaded yet, so the
  // list shows "loading" and hands back the pending Promise in options.cho instead of blocking.
  let options = { providers: PROVIDERS, expanded: 'anthropic', filter: 'sonnet' };
  html = await modelList.render(options);
  check(
    'search does not block on an unloaded provider (options.cho holds a Promise)',
    options.cho.length === 1 && html.includes('mpick.loading'),
  );
  await Promise.all(options.cho);
  options = { providers: PROVIDERS, expanded: 'anthropic', filter: 'sonnet' };
  html = await modelList.render(options);
  check(
    "searching 'sonnet' finds hits under BOTH providers",
    sameList(modelIds(html), ['sonnet-5', 'anthropic/sonnet-5']) && options.cho.length === 0,
  );
  check('a provider with no hits shows no heading', !providerHeadings(html).includes('A Khoa'));

  html = await renderWith({ expanded: '', filter: 'openrouter' });
  check(
    "a term matching a provider's name shows that provider's whole list",
    sameList(modelIds(html), MODELS_BY_PROVIDER.openrouter),
  );

  html = await renderWith({ expanded: '', filter: 'b khoa' });
  check(
    'matching a locked provider shows it along with the way to unlock it',
    providerHeadings(html).includes('B Khoa') && html.includes('data-goto="models"'),
  );

  html = await renderWith({ expanded: '', filter: 'zzz' });
  check('no match at all says nothing was found', html.includes('mpick.no_match'));

  // A list longer than the cap says how many remain instead of cutting off silently.
  html = await renderWith({ expanded: 'anthropic', limit: 2 });
  check(
    'over the cap it reports how many models are left',
    modelIds(html).length === 2 && html.includes('con 1'),
  );

  if (failureCount) {
    console.log('\nFAILED ' + failureCount);
    process.exit(1);
  }
  console.log('\nOK - test_model_list_nha_ket_noi: everything holds');
})();
