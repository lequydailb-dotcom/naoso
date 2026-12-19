/* Clicking a file link inside a team chat must show that file somewhere the owner can see.

       node tests/js/test_team_file_link.js

   Owner report, 2026-11-15: on the Teams page, a file the team mentioned (for example
   "ghi ở marketing/bai-dang/...md") did nothing when clicked. console.js did handle the click
   and opened the docked editor (#noteEditor), but in its home spot on the main screen, hidden
   behind the Teams page, since that page offered no [data-ne-host] slot. No error, no toast,
   nothing visible. Partners (0.59.2) and Coding (0.63.4) once failed in the same way.

   What is held here:
   1. Teams has its own slot in the chat column, and console.js docks the editor into it there.
   2. Leaving or re-rendering the page hands the editor back before the slot is discarded.
   3. Switching to another team closes a docked file.
   4. A page with no slot uses the popup editor rather than docking out of view. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const REPO = path.join(__dirname, '..', '..');
const dashboardFile = (name) => fs.readFileSync(path.join(REPO, 'dashboard', name), 'utf8');
const consoleJs = dashboardFile('console.js');
const teamsJs = dashboardFile('teams.js');
const consoleCss = dashboardFile('console.css');

const SAMPLE_FILE = 'marketing/bai-dang/2026-11-15-fiona-calibration-14-bai-xuong-lap-rap.md';

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// `length` characters of `text` starting at `marker`, or '' when the marker is missing.
function excerpt(text, marker, length) {
  const start = text.indexOf(marker);
  if (start < 0) return '';
  return text.slice(start, start + length);
}

// ---- 1. the slot and the docking ----
const shellSrc = excerpt(teamsJs, 'function shellEl()', 2600);
check('teams.js shell found', shellSrc.length > 0);
check(
  'CANARY: the team chat column has a slot for the editor',
  /<div class="tm-edit" data-ne-host><\/div><\/section>/.test(shellSrc),
);
const slotAt = shellSrc.indexOf('class="tm-edit"');
check(
  'the slot lives in .tm-chat after the composer, so it replaces the chat column',
  shellSrc.indexOf('class="tm-composer"') < slotAt &&
    shellSrc.indexOf('<section class="tm-chat">') < slotAt,
);

const openNoteSrc = excerpt(consoleJs, 'async function openNote(rel, entry, options)', 4000);
check('openNote found', openNoteSrc.length > 0);
check(
  'CANARY: openNote also docks the editor on the Teams page',
  /classList\.contains\('on-chat'\) \|\| document\.body\.classList\.contains\('on-teams'\)\)\s*_borrowNoteEditor\(\)/.test(
    openNoteSrc,
  ),
);
check(
  'the Teams page still adds on-teams to the body',
  /document\.body\.classList\.add\('on-teams'\)/.test(consoleJs),
);

const cssRules = [
  [
    'CSS: an open file shows its slot in the chat column',
    /\.tm-chat\.edit-on > \.tm-edit \{ display: flex; \}/,
  ],
  [
    'CSS: the rest of the column is hidden meanwhile',
    /\.tm-chat\.edit-on > :not\(\.tm-edit\) \{ display: none; \}/,
  ],
  ['CSS: the slot stays hidden while no file is open', /\.tm-edit \{ display: none;/],
  [
    'CSS: a docked editor is not floating, unless maximized',
    /\.tm-edit > \.note-editor:not\(\.ne-full\) \{ position: static;/,
  ],
];
for (const [label, rule] of cssRules) check(label, rule.test(consoleCss));

// ---- 2. leaving or re-rendering returns the editor ----
const teamsPageSrc = excerpt(consoleJs, "if (key === 'teams') {", 1600);
check('renderPage Teams branch found', teamsPageSrc.length > 0);
const leaveHookAt = teamsPageSrc.indexOf('_pageLeave = () => {');
check(
  'CANARY: leaving Teams returns the editor to the main screen',
  leaveHookAt > 0 && teamsPageSrc.indexOf('_returnNoteEditor();', leaveHookAt) > leaveHookAt,
);
const firstReturnAt = teamsPageSrc.indexOf('_returnNoteEditor();');
check(
  'redrawing Teams returns the editor before rendering',
  firstReturnAt >= 0 && firstReturnAt < leaveHookAt,
);

// ---- 3. switching team closes the docked file ----
check('console.js publishes closeNote', /window\.NaotaCloseNote = closeNote;/.test(consoleJs));
const openTeamSrc = excerpt(teamsJs, 'function selectTeam(ident, taskIdent)', 400);
check(
  'CANARY: opening a team closes a file docked in its chat column',
  /closeFileDock\(\);/.test(openTeamSrc),
);
const closeDockedSrc = excerpt(teamsJs, 'function closeFileDock()', 400);
check(
  'only a file docked on THIS page is closed, one open elsewhere stays',
  /state\.el\.contains\(editorEl\)/.test(closeDockedSrc),
);
check(
  'closing uses NaotaCloseNote, which saves pending text',
  /window\.NaotaCloseNote\(\)/.test(closeDockedSrc),
);

// ---- 4. no slot: popup, never hidden docking ----
const canDockSrc = excerpt(consoleJs, 'function _neCanDock()', 700);
check('_neCanDock found', canDockSrc.length > 0);
check('the main screen docks in place', /if \(current === 'home'\) return true;/.test(canDockSrc));
check(
  'the Files page docks into its list (#fmEdit)',
  /on-files'\)\) return !!document\.getElementById\('fmEdit'\)/.test(canDockSrc),
);
check(
  'a page hosting the editor must have its [data-ne-host] slot',
  /\(bodyClasses\.contains\('on-chat'\) \|\| bodyClasses\.contains\('on-teams'\)\) &&\s*!!document\.querySelector\('\[data-ne-host\]'\)/.test(
    canDockSrc,
  ),
);
const openVaultSrc = excerpt(consoleJs, 'function openVaultPath(absPath)', 1800);
check(
  'CANARY: openVaultPath docks only where the editor is visible',
  /!isNarrow\(\) && _neCanDock\(\) && typeof window\.NaotaOpenNote === 'function'/.test(
    openVaultSrc,
  ),
);
check(
  'otherwise the file opens in the popup editor',
  openVaultSrc.indexOf('_neCanDock()') < openVaultSrc.indexOf('window.NaotaEditFile(tidy)'),
);

// ---- openVaultPath executed: no slot gives popup, slot gives docked ----
function sliceOpenVaultPath() {
  const header = '\tfunction openVaultPath(';
  const start = consoleJs.indexOf(header);
  return consoleJs.slice(start, consoleJs.indexOf('\n\t}\n', start) + 4);
}

function moduleConstant(pattern) {
  const found = pattern.exec(consoleJs);
  return found ? found[0] : '';
}

const openVaultPathCode = sliceOpenVaultPath();
const helperConstants =
  moduleConstant(/\n\tconst LINE_SUFFIX_RE = [^\n]+/) +
  ['VT_IMG_EXTS', 'VT_TEXT_EXTS']
    .map((name) => moduleConstant(new RegExp('\\n\\tconst ' + name + ' = \\[[^\\]]*\\];')))
    .join('');

function openWithDocking(dockable) {
  const actions = [];
  const sandbox = {
    window: {
      NaotaOpenNote: (rel) => actions.push('docked:' + rel),
      NaotaEditFile: (rel) => actions.push('popup:' + rel),
    },
    _goFileUri: (rel) => rel,
    isNarrow: () => false,
    _vtRaw: (rel) => rel,
    _neCanDock: () => dockable,
    openFilesAt: (rel) => actions.push('files:' + rel),
  };
  vm.createContext(sandbox);
  vm.runInContext(
    helperConstants + '\n' + openVaultPathCode + '\nthis.openVaultPath = openVaultPath;',
    sandbox,
  );
  sandbox.openVaultPath(SAMPLE_FILE);
  return actions.join(',');
}
check(
  "CANARY run: the screenshot's file opens in the popup when the page has no slot",
  openWithDocking(false) === 'popup:' + SAMPLE_FILE,
);
check(
  'run: with a slot the same file opens docked',
  openWithDocking(true) === 'docked:' + SAMPLE_FILE,
);

// ---- _neCanDock executed against stub pages ----
const canDockCode = canDockSrc.slice(0, canDockSrc.indexOf('\n\t}\n') + 3);
function dockDecision(activePage, bodyClasses, presentNodes) {
  const document = {
    body: { classList: { contains: (name) => bodyClasses.includes(name) } },
    getElementById: (id) => (presentNodes.includes('#' + id) ? {} : null),
    querySelector: (selector) => (presentNodes.includes(selector) ? {} : null),
  };
  const Alpine = { store: () => ({ active: activePage }) };
  const window = { Alpine };
  const run = new Function('window', 'document', 'Alpine', canDockCode + '\nreturn _neCanDock();');
  return run(window, document, Alpine);
}

const dockCases = [
  ['run: main screen -> dock', ['home', [], []], true],
  ['run: Teams page with its slot -> dock', ['teams', ['on-teams'], ['[data-ne-host]']], true],
  ['run: Teams page without a slot -> popup', ['teams', ['on-teams'], []], false],
  ['run: Chat page -> dock', ['chat', ['on-chat'], ['[data-ne-host]']], true],
  ['run: Files page -> dock', ['files', ['on-files'], ['#fmEdit']], true],
  ['run: Tasks page (no slot) -> popup', ['tasks', [], []], false],
  ['run: Chatbot inbox (no slot) -> popup', ['conversations', [], ['[data-ne-host]']], false],
];
for (const [label, args, expected] of dockCases) check(label, dockDecision(...args) === expected);

if (failed.length) {
  console.error('\n' + failed.length + ' FAIL');
  process.exit(1);
}
console.log('\nAll good.');
