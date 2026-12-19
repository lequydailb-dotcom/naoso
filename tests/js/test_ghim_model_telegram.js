/*
 * The "Model Telegram" box is gone from the Models page: Telegram follows the MAIN model, and
 * /model typed in a chat pins that chat only.
 *
 *   node tests/js/test_ghim_model_telegram.js
 *
 * Its partner is tests/python/test_ghim_model_telegram.py, which covers the server. This file
 * covers the page. When the box still existed it had to say whether it followed or pinned, and
 * clearing a pin had to write an EMPTY provider, since writing a default one would quietly turn
 * "follow the main model" into a hidden pin.
 */
const fs = require('fs');
const path = require('path');

const DASHBOARD = path.join(__dirname, '..', '..', 'dashboard');
const dashboardFile = (...parts) => fs.readFileSync(path.join(DASHBOARD, ...parts), 'utf8');
const consoleSource = dashboardFile('console.js');
const vietnamese = JSON.parse(dashboardFile('i18n', 'vi.json'));
const english = JSON.parse(dashboardFile('i18n', 'en.json'));

const failures = [];
function check(label, passed, detail) {
  const note = !passed && detail ? `  [${detail}]` : '';
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}${note}`);
  if (!passed) failures.push(label);
}

// The Cloud tab body: from its async function to the next one (or the end of the file).
const cloudStart = consoleSource.indexOf('async function renderModelsCloudTab(el)');
check('the Cloud tab was found', cloudStart > 0);
const nextFunction = consoleSource.indexOf('\n  async function', cloudStart + 10);
const cloudTab = consoleSource.slice(
  cloudStart,
  nextFunction > 0 ? nextFunction : consoleSource.length,
);

// model-routing-spec 2.5, the owner's decision: no Telegram box on the Models page.
check(
  'the Model Telegram box is gone',
  !/id="tgCard"/.test(cloudTab) && !/tgPinned/.test(cloudTab),
);
check('the page writes no telegram setting any more', !/telegram: \{ provider:/.test(cloudTab));

const removedKeys = ['h_tg', 'tg_pin', 'tg_reset', 'tg_warn'].map((suffix) => `models.${suffix}`);
for (const key of removedKeys) {
  check(`old key removed from vi and en: ${key}`, !(key in vietnamese) && !(key in english));
}

console.log();
if (failures.length) {
  console.log(`ĐỎ ${failures.length} mục`);
  process.exit(1);
}
console.log('Tất cả xanh.');
