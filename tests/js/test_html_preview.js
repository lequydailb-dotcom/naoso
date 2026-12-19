// An .html file opens on its rendered preview with a Code tab beside it (dashboard/html-preview.js).
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const preview = require('../../dashboard/html-preview.js');

const DASHBOARD = path.resolve(__dirname, '../../dashboard');
const dashboardFile = (name) => fs.readFileSync(path.join(DASHBOARD, name), 'utf8');

function runCase(label, body) {
  try {
    body();
    console.log(`ok   ${label}`);
  } catch (err) {
    console.error(`FAIL ${label}: ${err.message}`);
    process.exitCode = 1;
  }
}

runCase('the preview is offered for .html and .htm files only', () => {
  const expectations = [
    ['exports/landing.html', true],
    ['a/B.HTM', true],
    ['notes/x.md', false],
    ['x.html.txt', false],
  ];
  for (const [file, isHtml] of expectations) assert.equal(preview.isHtmlPath(file), isHtml);
});

runCase('only relative asset URLs are loaded from the brain', () => {
  const relative = ['img/a.png', './a.css', '../x.js', '/attachments/a.jpg', 'a%20b.png'];
  const notRelative = [
    'https://cdn.x/a.png',
    '//cdn.x/a.js',
    'data:image/png;base64,x',
    '#top',
    '',
    'javascript:alert(1)',
    'mailto:a@b',
    '{{img}}',
    '${x}',
  ];
  for (const url of relative) assert.equal(preview.isRelativeUrl(url), true, url);
  for (const url of notRelative) assert.equal(preview.isRelativeUrl(url), false, url);
});

runCase('relative paths resolve from the folder of the file', () => {
  assert.equal(preview.resolveRel('site', 'img/a.png'), 'site/img/a.png');
  assert.equal(preview.resolveRel('site/sub', '../css/s.css?v=2'), 'site/css/s.css');
  assert.equal(preview.resolveRel('site', './a%20b.png#x'), 'site/a b.png');
  assert.equal(preview.resolveRel('site', '/attachments/a.jpg'), 'attachments/a.jpg');
  // Climbing past the vault root is clamped at the root.
  assert.equal(preview.resolveRel('', '../../etc/passwd'), 'etc/passwd');
  assert.equal(preview.dirOf('exports/site/index.html'), 'exports/site');
  assert.equal(preview.dirOf('index.html'), '');
});

runCase('the preview frame never runs with the Naota origin', () => {
  assert.ok(!/allow-same-origin/.test(preview.SANDBOX));
  assert.ok(/allow-scripts/.test(preview.SANDBOX));
});

runCase('both file viewers start an .html file on the preview', () => {
  const fileEditor = dashboardFile('file-editor.js');
  assert.ok(
    /NaotaHtmlPreview\.isHtmlPath\((\w+)\)\)\s*renderHtmlEditor\(\w+, \1, \w+\)/.test(fileEditor),
  );
  assert.ok(fileEditor.includes('<div class="jvfe-html mode-preview">'));
  const consoleSource = dashboardFile('console.js');
  assert.ok(
    /NaotaHtmlPreview\.isHtmlPath\(rel\)\)\s*_neHtmlTabs\(\w+, \w+, ta, rel\)/.test(consoleSource),
  );
  assert.ok(/\w+\.className = ['"]ne-body mode-preview['"]/.test(consoleSource));
});

runCase('html-preview.js is loaded before both viewers', () => {
  const page = dashboardFile('index.html');
  const previewTag = page.indexOf('/static/html-preview.js?v=');
  assert.ok(
    previewTag > 0 &&
      previewTag < page.indexOf('/static/file-editor.js?v=') &&
      previewTag < page.indexOf('/static/console.js?v='),
  );
});

if (process.exitCode) process.exit(process.exitCode);
