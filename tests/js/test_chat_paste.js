// A long paste in the main chat or the Team chat (dashboard/chat-paste.js), tested without a browser.
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const paste = require('../../dashboard/chat-paste.js');

const DASHBOARD = path.resolve(__dirname, '../../dashboard');
const dashboardFile = (name) => fs.readFileSync(path.join(DASHBOARD, name), 'utf8');

// N copies of "x", one per line, joined with the given line ending.
const linesOfX = (count, eol = '\n') => new Array(count).fill('x').join(eol);

function runCase(label, body) {
  try {
    body();
    console.log(`ok   ${label}`);
  } catch (err) {
    console.error(`FAIL ${label}: ${err.message}`);
    process.exitCode = 1;
  }
}

runCase('short and medium pastes stay plain text', () => {
  assert.equal(paste.isLong('Xin chào, đây là ghi chú ngắn.\nBảng giá 2026'), false);
  // 1501 characters used to become a file under the old limit; not any more.
  assert.equal(paste.isLong('a'.repeat(1501)), false);
  assert.equal(paste.isLong(linesOfX(26)), false);
  assert.equal(paste.isLong('a'.repeat(12000)), false);
});

runCase('the dialog opens only past one of the two limits', () => {
  assert.equal(paste.isLong('a'.repeat(12001)), true);
  assert.equal(paste.isLong(linesOfX(150)), false);
  assert.equal(paste.isLong(linesOfX(151)), true);
});

runCase('Windows line endings are counted the same way', () => {
  assert.equal(paste.isLong(linesOfX(150, '\r\n')), false);
  assert.equal(paste.isLong(linesOfX(151, '\r\n')), true);
  assert.equal(paste.lineCount('a\r\nb\rc'), 3);
});

runCase('the main chat asks rather than silently making a file', () => {
  const appSource = dashboardFile('app.js');
  assert.ok(!appSource.includes('PASTE_TXT_CHARS'), 'the old 1500-character limit is gone');
  assert.match(appSource, /if \(ev\.defaultPrevented \|\| ev\.target !== chatInput\) return;/);
  assert.match(appSource, /if \(!pasteApi \|\| !pasteApi\.isLong\(pastedText\)\) return;/);
  assert.match(
    appSource,
    /pasteApi\.offer\(pastedText, \(val\) => pasteApi\.insertAt\(chatInput, selRange, val\), pasteAsTextFile\)/,
  );
});

runCase('the Team chat opens the same dialog', () => {
  const teamsSource = dashboardFile('teams.js');
  assert.ok(!teamsSource.includes('PASTE_TXT_CHARS'));
  assert.ok(teamsSource.includes('pasteText.isLong(txtVal)') && /pasteText\.offer\(\s*txtVal,/.test(teamsSource));
  assert.ok(teamsSource.includes('addAttachments([pasteText.textFile(valueText)])'));
});

runCase('chat-paste.js is loaded before app.js', () => {
  const page = dashboardFile('index.html');
  const pasteTag = page.indexOf('/static/chat-paste.js?v=');
  assert.ok(pasteTag > 0 && pasteTag < page.indexOf('/static/app.js?v='));
});

runCase('the preview shows raw text and can be dismissed', () => {
  const pasteSource = dashboardFile('chat-paste.js');
  assert.ok(
    pasteSource.includes('preview.value = text') && pasteSource.includes('preview.readOnly = true'),
  );
  assert.ok(!/innerHTML/.test(pasteSource), 'pasted text is never parsed as HTML');
  assert.ok(
    /setAttribute\((["'])aria-modal\1, (["'])true\2\)/.test(pasteSource) &&
      /e\.key === (["'])Escape\1/.test(pasteSource),
  );
  const dialogKeys = ['title', 'note', 'preview', 'inline', 'attach', 'cancel'].map(
    (part) => `paste.${part}`,
  );
  for (const key of dialogKeys) {
    assert.ok(pasteSource.includes(`"${key}"`) || pasteSource.includes(`'${key}'`), key);
  }
});

if (process.exitCode) process.exit(process.exitCode);
