// Partners page, assistant card: under the name sits one extra line holding the System badge (Naota Core)
// and the assistant's tags. That line stops at the time / Auto corner, and fitCardTags keeps only the chips
// that fit in full, folding the rest into a "+n" chip.
//
//     node tests/js/test_agent_card_tags.js
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const repoRoot = path.join(__dirname, '..', '..');
const readDashboard = (name) => fs.readFileSync(path.join(repoRoot, 'dashboard', name), 'utf8');
const workspaceJs = readDashboard('workspace.js');

let failures = 0;
function check(label, passed, detail) {
  const note = !passed && detail ? '  ' + detail : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failures++;
}

const writer = { slug: 'w', name: 'Writer', tags: ['Marketing', 'Content writing', 'Email'] };
const naotaCore = { slug: 'core', name: 'Naota Core', system: true, tags: [] };

// Cut the chip, sub-line and fitting helpers out of workspace.js and run them in a sandbox.
const helpersSource = workspaceJs.slice(
  workspaceJs.indexOf('\tvar MAX_CHIPS = 3;'),
  workspaceJs.indexOf('\tfunction rowHtml('),
);
const sandbox = vm.createContext({
  view: {},
  escapeHtml: (text) => String(text),
  currentList: () => [writer, naotaCore],
  tagNames: (agent) => agent.tags || [],
  t: (key, vars) => (key === 'ws.tag_more' ? '+' + vars.n : key),
});
vm.runInContext(
  helpersSource + '\nglobalThis.api = { cardSubHtml: cardLineHtml, fitCardTags: fitChips };',
  sandbox,
);
const { cardSubHtml, fitCardTags } = sandbox.api;

// --- markup of the sub line ---
const writerHtml = cardSubHtml(writer, false);
check(
  'tagged assistant: a single sub line, two chips, then +1',
  writerHtml ===
    '<span class="ws-item-sub"><span class="ws-tags" aria-label="ws.tags_aria">' +
      '<span class="ws-tag" title="Marketing">Marketing</span><span class="ws-tag" title="Content writing">Content writing</span>' +
      '<span class="ws-tag ws-tag-more" title="Email">+1</span></span></span>',
  writerHtml,
);
check(
  'Naota Core has no tags: only the System badge on its line',
  cardSubHtml(naotaCore, true) ===
    '<span class="ws-item-sub"><span class="ws-sys">ws.system_badge</span></span>',
);
check(
  'neither badge nor tags: the line is left out',
  cardSubHtml({ slug: 'z', name: 'Z' }, false) === '',
);

// --- fitting against a fake layout ---
// Each chip measures 8px per letter plus 14px padding, chips are 4px apart, and the time / Auto corner
// begins `room + 8` px to the right of the line's left edge.
const CHIP_PATTERN = /<span class="ws-tag[^"]*"[^>]*>[^<]*<\/span>/g;
const stripTags = (html) => html.replace(/<[^>]+>/g, '');

function measureTags(html, room) {
  const widths = (html.match(CHIP_PATTERN) || []).map((chip) => stripTags(chip).length * 8 + 14);
  const gaps = 4 * Math.max(0, widths.length - 1);
  const total = widths.reduce((sum, width) => sum + width, 0) + gaps;
  return { scrollWidth: total, clientWidth: Math.min(total, room) };
}

function makeSubLine(slug, room) {
  const classes = new Set();
  const line = {
    innerHTML: '',
    style: {},
    cls: classes,
    clientWidth: 200,
    classList: {
      add: (name) => classes.add(name),
      remove: (name) => classes.delete(name),
    },
    getBoundingClientRect: () => ({ left: 100 }),
    querySelector: (selector) =>
      selector === '.ws-tags' ? measureTags(line.innerHTML, room) : null,
  };
  const card = {
    classList: { contains: (name) => name === 'he' && slug === 'core' },
    querySelector(selector) {
      if (selector === '[data-slug]') return { dataset: { slug } };
      if (selector === '.ws-item-end')
        return { getBoundingClientRect: () => ({ left: 100 + room + 8 }) };
      return null;
    },
  };
  line.closest = () => card;
  return line;
}

const fitAll = (line) => fitCardTags({ querySelectorAll: () => [line] });

function drawAndFit(agent, isSystem, slug, room) {
  const line = makeSubLine(slug, room);
  line.innerHTML = cardSubHtml(agent, isSystem);
  fitAll(line);
  return line;
}

const fitWriter = (room) => drawAndFit(writer, false, 'w', room);
const visibleChips = (line) => (line.innerHTML.match(CHIP_PATTERN) || []).map(stripTags).join('|');

let line = fitWriter(400);
check(
  'roomy column: every tag visible, none folded',
  visibleChips(line) === 'Marketing|Content writing|Email',
  visibleChips(line),
);
check(
  'line width runs to the corner and the 104px CSS fallback is dropped',
  line.style.maxWidth === '400px' && line.style.paddingRight === '0',
);

line = fitWriter(260);
check(
  'medium column: two full chips plus +1',
  visibleChips(line) === 'Marketing|Content writing|+1',
  visibleChips(line),
);

line = fitWriter(200);
check(
  'a second chip that would be clipped gets folded instead',
  visibleChips(line) === 'Marketing|+2',
  visibleChips(line),
);

line = fitWriter(110);
check(
  'default narrow column: one full chip and +2 whose title lists the folded tags',
  visibleChips(line) === 'Marketing|+2' &&
    line.innerHTML.includes('title="Content writing, Email"'),
  visibleChips(line),
);

line = fitWriter(40);
check(
  'tiny column: the first chip is never dropped (CSS shrinks only that one)',
  visibleChips(line) === 'Marketing|+2',
);
check('the measure class is gone once fitting ends', !line.cls.has('measure'));

// A page that is not laid out yet reports zero width; the row must stay untouched.
const unlaid = makeSubLine('w', 0);
unlaid.clientWidth = 0;
unlaid.innerHTML = cardSubHtml(writer, false);
const unlaidBefore = unlaid.innerHTML;
fitAll(unlaid);
check(
  'page without layout: row stays as drawn and the CSS fallback holds',
  unlaid.innerHTML === unlaidBefore && unlaid.style.maxWidth === undefined,
);

const coreLine = makeSubLine('core', 300);
coreLine.innerHTML = cardSubHtml(naotaCore, true);
const coreBefore = coreLine.innerHTML;
fitAll(coreLine);
check('Naota Core without tags keeps its badge untouched', coreLine.innerHTML === coreBefore);
check(
  'yet its line still stops at the time / Auto corner, so the badge never slides under the time',
  coreLine.style.maxWidth === '300px' && coreLine.style.paddingRight === '0',
  JSON.stringify(coreLine.style),
);

const crampedCore = drawAndFit(naotaCore, true, 'core', 30);
check(
  'not even a clipped badge fits: the badge hides so the time stays legible',
  crampedCore.style.visibility === 'hidden' && coreLine.style.visibility === '',
  JSON.stringify([crampedCore.style, coreLine.style]),
);

const consoleCss = readDashboard('console.css');
check(
  'System badge has its own ellipsis and shrinks when space is short',
  /\.ws-item-sub \.ws-sys \{ flex: 0 1 auto; min-width: 2\.6em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;/.test(
    consoleCss,
  ),
);

// Since 2026-11-13 a refit happens only when a draw really replaced the rows (redrawing the same list keeps
// the fitted rows), and the observer's first callback, which just echoes the width already fitted, is ignored.
check(
  'refit after each draw and on column resize (ResizeObserver)',
  /wireList\(box\);\s*if \(byTag\) watchChips\(box\);/.test(workspaceJs) &&
    /view\.tagRo = new ResizeObserver\(function \(\) \{\s*var width = box\.clientWidth;\s*if \(typeof width === 'number' && width > 0 && width === view\.tagFitW\) return;\s*fitChips\(box\);\s*\}\);/.test(
      workspaceJs,
    ),
);

if (failures) {
  console.log('\nFAIL ' + failures);
  process.exit(1);
}
console.log('\nOK test_agent_card_tags');
