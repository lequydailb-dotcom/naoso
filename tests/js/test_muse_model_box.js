/*
 * The Muse card has a box for model names the gateway does not list.
 *
 *   node tests/js/test_muse_model_box.js
 *
 * A gateway can serve a model that /v1/models leaves out (muse-wonder-1.0). The gateway sheet of
 * the card accepts such names, prefilled with the saved ones, sends them along with the address
 * and key, and then asks for the model list again.
 */
const fs = require('fs');
const path = require('path');
const assert = require('assert');

const DASHBOARD = path.join(__dirname, '..', '..', 'dashboard');
const consoleSource = fs.readFileSync(path.join(DASHBOARD, 'console.js'), 'utf8');
const dictionaries = ['vi', 'en'].map((lang) =>
  JSON.parse(fs.readFileSync(path.join(DASHBOARD, 'i18n', `${lang}.json`), 'utf8')),
);

let failureCount = 0;
function runCase(label, body) {
  try {
    body();
    console.log(`ok   ${label}`);
  } catch (err) {
    failureCount++;
    console.log(`FAIL ${label}  [${err.message}]`);
  }
}

const gatewaySheet = consoleSource.slice(
  consoleSource.indexOf('const museGwSheet'),
  consoleSource.indexOf('const museCookieSheet'),
);

runCase('the gateway sheet has a model box and sends its value', () => {
  assert.ok(/f: ['"]models['"]/.test(gatewaySheet), 'no models field in museGwSheet');
  assert.ok(
    /cardOf\(['"]muse['"]\)\.muse_models/.test(gatewaySheet),
    'box not filled from the saved names',
  );
  assert.ok(/models: read\(['"]models['"]\)/.test(gatewaySheet), 'gateway save does not send models');
});

runCase('saving asks for the model list again so the names appear at once', () => {
  assert.ok(
    gatewaySheet.includes('forgetModelLists()') &&
      gatewaySheet.includes('/provider/models?provider=muse&refresh=1'),
  );
});

runCase('the placeholder exists in both languages, without long dashes', () => {
  for (const words of dictionaries) {
    const placeholder = words['models.muse_models_ph'];
    assert.ok(
      placeholder && placeholder.includes('muse-wonder-1.0'),
      'missing or without an example',
    );
    assert.ok(!/[\u2013\u2014]/.test(placeholder), 'long dash in placeholder');
  }
});

if (failureCount) {
  console.log(`FAIL - ${failureCount} check(s) failed`);
  process.exit(1);
}
console.log('all ok');
