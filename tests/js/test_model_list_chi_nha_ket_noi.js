/*
 * The model picker under the chat box lists connected providers only.
 *
 *   node tests/js/test_model_list_chi_nha_ket_noi.js
 *
 * model-routing-spec 2.6: every provider that still needs a sign-in or a key is hidden there.
 * The assistant's model list (studio.js) keeps the locked rows, which is why this is an option
 * the caller turns on.
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const DASHBOARD = path.resolve(__dirname, '..', '..', 'dashboard');

let failureCount = 0;
function check(label, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}`);
  if (!passed) failureCount++;
}

// Run model-list.js in a sandbox whose fetch answers every provider with two models.
function loadModelList() {
  const sandbox = {
    window: {
      t: (key) => 'T:' + key,
      ic: (name) => `<i data-ic="${name}"></i>`,
    },
    fetch: async () => ({ json: async () => ({ models: ['m1', 'm2'] }) }),
    console,
    Date,
    Promise,
    setTimeout,
  };
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(path.join(DASHBOARD, 'model-list.js'), 'utf8'), sandbox);
  return sandbox.window.NaotaModelList;
}

const providers = [
  { id: 'a', label: 'Connected A', configured: true },
  { id: 'b', label: 'Locked B', configured: false },
];

async function main() {
  const modelList = loadModelList();
  const render = (options) => modelList.render({ providers, ...options });

  const connectedOnly = await render({ expanded: 'a', connectedOnly: true });
  check(
    'connectedOnly: the locked provider is left out',
    !connectedOnly.includes('Locked B') && !connectedOnly.includes('data-goto="models"'),
  );
  check(
    'connectedOnly: the connected provider is listed with its models',
    connectedOnly.includes('Connected A') && connectedOnly.includes('data-model="m1"'),
  );

  const searched = await render({ expanded: '', filter: 'locked', connectedOnly: true });
  check(
    "connectedOnly: searching for a locked provider's name finds nothing",
    !searched.includes('Locked B'),
  );

  const assistantList = await render({ expanded: 'a' });
  check(
    'by default (the assistant list) the locked provider stays, with its way to connect',
    assistantList.includes('Locked B') && assistantList.includes('data-goto="models"'),
  );

  const pickerSource = fs.readFileSync(path.join(DASHBOARD, 'model-picker.js'), 'utf8');
  check(
    'the chat picker asks for connected providers only',
    /connectedOnly:\s*true/.test(pickerSource),
  );

  if (failureCount) {
    console.log(`\nTHAT BAI ${failureCount}`);
    process.exit(1);
  }
  console.log('\nOK - test_model_list_chi_nha_ket_noi');
}

main();
