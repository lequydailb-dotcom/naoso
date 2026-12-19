/*
 * A page change swaps the content at once, with no View Transition on the document.
 *
 *   node tests/js/test_page_switch_instant.js
 *
 * Measured in a real browser on a simulated phone (CPU slowed 4x, 16 page changes, run twice):
 * wrapping the swap in document.startViewTransition settled the new page after 490 ms, without it
 * after 76 ms, with a third of the long tasks. The transition snapshots the whole document, so
 * every element is restyled twice while the new page waits; a shorter 0.1 s fade still measured
 * 505 ms because the snapshot is the cost, not the fade. navigateTo is a closure inside console.js
 * with no way to run it alone, so this test reads the source; the browser figures are in the PR.
 */
const fs = require('fs');
const path = require('path');

const DASHBOARD = path.join(__dirname, '..', '..', 'dashboard');

const failures = [];
function check(label, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}`);
  if (!passed) failures.push(label);
}

// navigateTo itself.
const consoleSource = fs.readFileSync(path.join(DASHBOARD, 'console.js'), 'utf8');
const navigateBody = (consoleSource.match(/\n\tfunction navigateTo\(id\) \{[\s\S]*?\n\t\}\n/) || [
  '',
])[0];
check('navigateTo was found', navigateBody.length > 500);
check('CANARY: navigateTo calls the swap directly', /\n\t\tswap\(\);\n\t\}\n$/.test(navigateBody));
check('navigateTo starts no view transition', !/startViewTransition/.test(navigateBody));
check(
  'the swap is still one function that cleans up the old page first',
  /const swap = \(\) => \{\n\s*const (\w+) = _pageLeave;\s*_pageLeave = null;\s*if \(\1\)/.test(navigateBody),
);

// No other dashboard file may wrap a page change in a transition, and no stylesheet may time one.
// Vendored and minified files are not ours and are skipped.
function ownSourceFiles(dir) {
  const found = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      if (entry.name !== 'vendor') found.push(...ownSourceFiles(full));
    } else if (/\.(js|css|html)$/.test(entry.name) && !/\.min\./.test(entry.name)) {
      found.push(full);
    }
  }
  return found;
}
const sourceFiles = ownSourceFiles(DASHBOARD);
check('the dashboard sources were found', sourceFiles.length > 100);

const filesMatching = (pattern) =>
  sourceFiles.filter((file) => pattern.test(fs.readFileSync(file, 'utf8')));
const nameList = (files) => files.map((file) => path.basename(file)).join(', ') || 'none';

const transitionStarters = filesMatching(/\.startViewTransition\s*\(/);
check(
  `CANARY: no dashboard file starts a view transition (${nameList(transitionStarters)})`,
  transitionStarters.length === 0,
);
const transitionStyles = filesMatching(/::view-transition|view-transition-name/);
check(
  `no stylesheet styles a view transition (${nameList(transitionStyles)})`,
  transitionStyles.length === 0,
);

if (failures.length) {
  console.log(`\n${failures.length} FAILED: ${failures.join('; ')}`);
  process.exit(1);
}
console.log('\nall ok');
