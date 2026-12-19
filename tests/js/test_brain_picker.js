// Naota draws its own brain picker and keeps the owner's order (dashboard/brain-picker.js).
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const picker = require('../../dashboard/brain-picker.js');

const DASHBOARD = path.resolve(__dirname, '../../dashboard');
const dashboardFile = (name) => fs.readFileSync(path.join(DASHBOARD, name), 'utf8');

// Every case runs on its own, so one failure still lets the rest report.
function runCase(label, body) {
  try {
    body();
    console.log(`ok   ${label}`);
  } catch (err) {
    console.error(`FAIL ${label}: ${err.message}`);
    process.exitCode = 1;
  }
}

// One assertion that a source file carries a given snippet.
function assertHas(source, snippet, why) {
  assert.ok(source.includes(snippet), why);
}

runCase('moving a brain up or down keeps every other brain', () => {
  assert.deepEqual(picker.moveItem(['a', 'b', 'c', 'd'], 3, 1), ['a', 'd', 'b', 'c']);
  assert.deepEqual(picker.moveItem(['a', 'b', 'c'], 0, 2), ['b', 'c', 'a']);
  // A target past the top is clamped to the first slot.
  assert.deepEqual(picker.moveItem(['a', 'b', 'c'], 1, -5), ['b', 'a', 'c']);
  // An index that does not exist leaves the list alone.
  assert.deepEqual(picker.moveItem(['a', 'b'], 5, 0), ['a', 'b']);
});

runCase('the stored order lists folder names once each', () => {
  const options = ['OPC', 'Brain Default', '', 'OPC'].map((brainName) => ({ brainName }));
  assert.deepEqual(picker.orderFromOptions(options), ['OPC', 'Brain Default']);
});

runCase('the hidden native select still decides the value', () => {
  const pickerSource = dashboardFile('brain-picker.js');
  assertHas(pickerSource, "document.getElementById('graphSource')");
  assertHas(
    pickerSource,
    "select.dispatchEvent(new Event('change', { bubbles: true }))",
    'choosing a brain fires change on the select',
  );
  assertHas(
    pickerSource,
    "fetch('/brains/order'",
    'the order lives on the server, shared by devices',
  );
});

runCase('brains-ui follows the server order, Brain Default included', () => {
  const brainsUi = dashboardFile('brains-ui.js');
  assertHas(brainsUi, 'const reuse = brain.is_default && defaultOption;');
  assertHas(brainsUi, "const opt = reuse ? defaultOption : document.createElement('option');");
  assertHas(brainsUi, 'opt.dataset.notes');
});

runCase('brain-picker.js is loaded after brains-ui.js and app.js', () => {
  const page = dashboardFile('index.html');
  const pickerTag = page.indexOf('/static/brain-picker.js?v=');
  assert.ok(
    pickerTag > page.indexOf('/static/brains-ui.js?v=') &&
      pickerTag > page.indexOf('/static/app.js?v='),
  );
});

runCase('a star turns any other brain into the default; the default row shows it filled', () => {
  const pickerSource = dashboardFile('brain-picker.js');
  assert.ok(
    /actBtn\(\s*'default',\s*'star',\s*t\('bpick\.make_default'/.test(pickerSource),
    'rows that are not the default get a star button',
  );
  assertHas(pickerSource, "icon('star', { cls: 'ic-fill' })", 'the default row has a filled star');
  assertHas(
    pickerSource,
    'api.setDefault(form.value)',
    'the edit form goes through brains-ui setDefault',
  );
  assert.ok(
    pickerSource.includes("actBtn('delete', 'trash-2', deleteLabel, isDefault)") &&
      /const deleteLabel = isDefault[\s\S]{0,200}: t\('bpick\.delete', null, 'Delete'\);/.test(pickerSource),
    'delete is disabled on the default row',
  );
});

runCase('the delete form lists what deleting would break', () => {
  const pickerSource = dashboardFile('brain-picker.js');
  assertHas(pickerSource, "fetch('/brains/ties?brain=' + encodeURIComponent(form.value))");
  assertHas(pickerSource, 'tiesHtml(form.ties)');
});

runCase('brains-ui publishes setDefault and sends it to the server', () => {
  const brainsUi = dashboardFile('brains-ui.js');
  assertHas(brainsUi, "post('/brains/default', { brain: value })");
  assert.ok(/window\.NaotaBrains = \{[^}]*setDefault/.test(brainsUi));
});

if (process.exitCode) process.exit(process.exitCode);
