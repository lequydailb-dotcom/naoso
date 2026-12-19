/*
 * The Team list bar stays on a single row (2026-11-19).
 *
 *   node tests/js/test_team_list_bar_mot_hang.js
 *
 * The owner asked for "create team" and "import team" on one row, since two rows waste space,
 * and for icons only once the column is dragged too narrow.
 */
const fs = require('fs');
const path = require('path');

const DASHBOARD = path.join(__dirname, '..', '..', 'dashboard');
const consoleCss = fs.readFileSync(path.join(DASHBOARD, 'console.css'), 'utf8');
const teamsSource = fs.readFileSync(path.join(DASHBOARD, 'teams.js'), 'utf8');

let failureCount = 0;
function check(label, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}`);
  if (!passed) failureCount++;
}

// The CSS side.
check('the bar does not wrap', /\.tm-list-bar \{ flex-wrap: nowrap; \}/.test(consoleCss));
check(
  'no label wraps inside its button',
  /\.tm-list-bar \.ws-btn \{ white-space: nowrap; flex: none; \}/.test(consoleCss),
);
check(
  'icon-only mode hides both labels',
  /\.tm-list-bar\.tm-chi-icon \.tm-new, \.tm-list-bar\.tm-chi-icon \.tm-import \{ font-size: 0;/.test(
    consoleCss,
  ),
);
check(
  'the folded strip also shows Import as an icon',
  /\.tm-page\.tm-mini \.tm-new, \.tm-page\.tm-mini \.tm-import \{ font-size: 0;/.test(consoleCss),
);
check(
  'the no-wrap rule comes last, so the older phone rule that wrapped the bar cannot win',
  consoleCss.lastIndexOf('.tm-list-bar { flex-wrap: nowrap; }') >
    consoleCss.lastIndexOf('.tm-list-bar { flex-wrap: wrap'),
);

// The teams.js side.
check(
  'teams.js measures the bar and switches icon-only mode',
  /function fitTagBar\(\)/.test(teamsSource) &&
    /barEl\.scrollWidth > barEl\.clientWidth \+ 1\)\s*barEl\.classList\.add\('tm-chi-icon'\)/.test(
      teamsSource,
    ),
);
check(
  'the bar is measured again when the list column is resized',
  /new ResizeObserver\(fitTagBar\)/.test(teamsSource) &&
    /state\.barRO\.disconnect\(\)/.test(teamsSource),
);
check(
  'Create still names itself on hover when only its icon shows',
  /class="ws-btn tm-new" title="/.test(teamsSource),
);

// The measuring function itself, run on a fake bar of chosen widths.
const fitListBarSource = teamsSource.match(/function fitTagBar\(\) \{[\s\S]*?\n\t\}/)[0];

function makeBar(clientWidth, scrollWidth) {
  const classes = new Set();
  return {
    clientWidth,
    scrollWidth,
    classList: {
      add: (name) => classes.add(name),
      remove: (name) => classes.delete(name),
      contains: (name) => classes.has(name),
    },
  };
}

// Run fitListBar against `bar` and say whether it ended up icon-only.
function fitsToIcons(bar) {
  const teamState = { el: { querySelector: () => bar } };
  new Function('state', fitListBarSource + '\nfitTagBar();')(teamState);
  return bar.classList.contains('tm-chi-icon');
}

check('enough room for both labels: the text stays', fitsToIcons(makeBar(264, 264)) === false);
check('too narrow: icons only', fitsToIcons(makeBar(200, 236)) === true);
const resizedBar = makeBar(200, 236);
fitsToIcons(resizedBar);
Object.assign(resizedBar, { clientWidth: 300, scrollWidth: 300 });
check('wide again: the text comes back', fitsToIcons(resizedBar) === false);
check('a hidden list (width 0) is left as it is', fitsToIcons(makeBar(0, 0)) === false);

console.log(
  failureCount
    ? '\nFAIL - test_team_list_bar_mot_hang'
    : '\nOK - test_team_list_bar_mot_hang: all pass',
);
process.exit(failureCount ? 1 : 0);
