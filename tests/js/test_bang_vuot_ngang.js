/* Markdown tables SCROLL SIDEWAYS instead of being squeezed to the frame width.

       node tests/js/test_bang_vuot_ngang.js

   The bug: on a phone, a three-column table forced into the screen width left a few
   characters per cell, so words broke into a vertical stack of single letters. The
   Claude app avoids this by keeping each column at its natural width and letting the
   reader swipe right for the rest.

   Three pieces are needed, and each one missing breaks the table differently:
     1. a wrapper with `overflow-x: auto`: without it nothing scrolls at all;
     2. `width: max-content` on the table: without it the table still shrinks to fit;
     3. a `max-width` on each cell: without it one long prose cell stretches the table
        to thousands of pixels and the reader has to swipe a dozen times.

   One more invariant is easy to miss: the wrapper is an extra <div> inside the .md
   editor DOM, so the WYSIWYG save must still produce the original markdown table.
   This was measured with turndown 7.2 plus the gfm plugin (the same set console.js
   loads): the markdown comes back identical with or without the wrapper. */
const fs = require('fs');
const path = require('path');
const { mdToHtml } = require('../../dashboard/chat-render.js');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const readDashboard = (fileName) => fs.readFileSync(path.join(dashboardDir, fileName), 'utf8');
const styleCss = readDashboard('style.css');
const dataviewJs = readDashboard('dataview.js');
const indexHtml = readDashboard('index.html');

const failedChecks = [];
function check(label, passed, detail) {
  const suffix = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failedChecks.push(label);
}

const sampleTable = [
  '| | Chọn ở đâu | Dùng khi nào |',
  '|---|---|---|',
  '| Model chính | Trang Models | Chat thường |',
  '| Model việc nền | Trang Models, mục việc nền | Loop, Kanban |',
].join('\n');

// Rendered HTML carries the scroll wrapper and still a complete table.
const rendered = mdToHtml(sampleTable);
const countTags = (tagPattern) => (rendered.match(tagPattern) || []).length;
check(
  'table sits inside the scroll wrapper',
  rendered.indexOf('<div class="md-tablewrap">') !== -1,
  rendered.slice(0, 80),
);
check(
  'table keeps its <table class="md-table"> markup',
  rendered.indexOf('<table class="md-table">') !== -1,
);
check('wrapper closes right after the table', rendered.indexOf('</table></div>') !== -1);
const rowCount = countTags(/<tr>/g);
check(
  'every row and cell is still built',
  rowCount === 3 && countTags(/<td>/g) === 6,
  rowCount + ' rows',
);

// Plain prose must not gain a pointless wrapper.
check(
  'a plain paragraph gets no wrapper',
  mdToHtml('Chỉ là một câu.').indexOf('md-tablewrap') === -1,
);

// The three CSS pieces, plus the two guards that keep them pleasant to use.
const cssRules = [
  ['1/3: wrapper scrolls horizontally', /\.md-tablewrap[^{]*\{[^}]*overflow-x:\s*auto/],
  [
    '2/3: table drops shrink-to-fit and takes its natural width',
    /\.md-tablewrap > \.md-table[^{]*\{[^}]*width:\s*max-content/,
  ],
  [
    'a SHORT table still spans the full frame instead of huddling in a corner',
    /\.md-tablewrap > \.md-table[^{]*\{[^}]*min-width:\s*100%/,
  ],
  [
    '3/3: each cell has a width cap (long prose wraps inside it)',
    /\.md-tablewrap > \.md-table :is\(th, td\)[^{]*\{[^}]*max-width:/,
  ],
  [
    'scrolling stops at the table edge instead of dragging the page along',
    /\.md-tablewrap[^{]*\{[^}]*overscroll-behavior-x:\s*contain/,
  ],
];
for (const [label, rulePattern] of cssRules) check(label, rulePattern.test(styleCss));

// Dataview tables share the same rule. They already had .dv-tablewrap with
// overflow-x:auto, but the inner table was width:100%, so it never overflowed and
// never scrolled: squeezed exactly like the chat table.
check(
  'dataview tables reuse the scroll wrapper',
  dataviewJs.indexOf('class="dv-tablewrap md-tablewrap"') !== -1,
);
check('CSS rule covers both places', styleCss.indexOf('.nt-dataview .dv-tablewrap') !== -1);

// Canary: a CSS change needs a new ?v= or browsers keep serving the old file.
const assetVersion = (pattern) => Number(indexHtml.match(pattern)[1]);
check(
  'style.css and chat-render.js carry a bumped ?v=',
  /style\.css\?v=(\d+)/.test(indexHtml) &&
    assetVersion(/style\.css\?v=(\d+)/) >= 89 &&
    assetVersion(/chat-render\.js\?v=(\d+)/) >= 15,
);

console.log();
if (failedChecks.length) {
  console.log('FAILED ' + failedChecks.length + ': ' + failedChecks.join(', '));
  process.exit(1);
}
console.log('OK - test_bang_vuot_ngang: all checks passed');
