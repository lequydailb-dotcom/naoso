/* Dragging a file from the computer onto the main chat.

   The bug: the drop did nothing at all, no overlay and no attachment. The Teams page
   tags #cviewBody with data-localdrop to claim its own drop zone, and renderPage
   replaces #cviewBody with cloneNode(false), which copies every attribute. The Chat page
   then borrows that very node, so after a single visit to Teams the main chat's drop
   handler took the whole chat for another page's drop zone and ignored the file.

   Two halves are guarded here: the window-level drop handler in app.js is still there
   and still attaches files, and a page swap strips the data-localdrop tag.

   Run: node tests/js/test_main_chat_drop.js */
'use strict';
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const readDashboard = (fileName) => fs.readFileSync(path.join(dashboardDir, fileName), 'utf8');
const appJs = readDashboard('app.js');
const consoleJs = readDashboard('console.js');
const indexHtml = readDashboard('index.html');

const failedChecks = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failedChecks.push(label);
}
const firstMatch = (source, pattern) => (source.match(pattern) || [''])[0];

// Part 1: the main chat's own drop wiring.
check('index.html keeps the drop overlay element', /id="dropOverlay"/.test(indexHtml));
check('app.js looks up the overlay', /document\.getElementById\('dropOverlay'\)/.test(appJs));
for (const dragEvent of ['dragenter', 'dragover', 'dragleave', 'drop']) {
  const listener = new RegExp("window\\.addEventListener\\('" + dragEvent + "'");
  check('app.js has a window listener for ' + dragEvent, listener.test(appJs));
}
const dropHandler = firstMatch(
  appJs,
  /window\.addEventListener\('drop', \(ev\) => \{[\s\S]*?\n\}\);/,
);
check(
  'drop handler stays out of data-localdrop zones',
  /if \(isLocalDrop\(ev\)\) return;/.test(dropHandler),
);
check(
  'drop handler attaches files the way the paperclip does',
  /sendFile\(fileObj\)/.test(dropHandler),
);

// Part 2: swapping pages must not carry the Teams drop tag along.
const renderPageSource = firstMatch(
  consoleJs,
  /async function renderPage\(key\) \{[\s\S]*?\n\t\}\n/,
);
check('renderPage was found', renderPageSource.length > 0);
const cloneOffset = renderPageSource.indexOf('node.cloneNode(false)');
const stripOffset = renderPageSource.indexOf("node.removeAttribute('data-localdrop')");
check('renderPage strips data-localdrop from the new #cviewBody', stripOffset > 0);
check(
  '... straight after cloning, before any page draws',
  cloneOffset > 0 &&
    stripOffset > cloneOffset &&
    renderPageSource.indexOf("if (key === 'chat')") > stripOffset,
);

// Part 3: replay the swap on a tiny fake DOM node and confirm the tag is gone.
function makeFakeNode(attributeEntries) {
  return {
    attrs: new Map(attributeEntries),
    cloneNode() {
      return makeFakeNode(this.attrs);
    },
    removeAttribute(name) {
      this.attrs.delete(name);
    },
    hasAttribute(name) {
      return this.attrs.has(name);
    },
    parentNode: { replaceChild() {} },
  };
}
if (cloneOffset > 0 && stripOffset > cloneOffset) {
  const teamsTaggedBody = makeFakeNode([
    ['id', 'cviewBody'],
    ['class', 'cview-body'],
    ['data-localdrop', ''],
  ]);
  // Run renderPage's own lines from the clone up to and including the strip.
  const swapCode =
    renderPageSource.slice(renderPageSource.indexOf('const latest'), stripOffset) +
    "node.removeAttribute('data-localdrop');";
  const runSwap = new Function('node', swapCode.replace(/\/\/[^\n]*/g, '') + '\nreturn node;');
  const swappedBody = runSwap(teamsTaggedBody);
  check('swapped node still carries its id', swappedBody.hasAttribute('id'));
  check(
    'swapped node no longer carries data-localdrop',
    !swappedBody.hasAttribute('data-localdrop'),
  );
}

// Part 4: Teams still tags itself, so drops on that page keep working.
check(
  'teams.js still tags its page data-localdrop while rendering',
  /node\.setAttribute\('data-localdrop', ''\)/.test(readDashboard('teams.js')),
);

if (failedChecks.length) {
  console.log('\n' + failedChecks.length + ' FAIL');
  process.exit(1);
}
console.log('\nEverything passed.');
