/* Phone layout: with a file open for editing, the Conversations/Folders drawer must still close.

       node tests/js/test_ngan_keo_mobile_ket_cung.js

   Reported on a phone: after opening a file to edit, the side drawer stayed on screen and
   nothing would dismiss it.

   Three separate close paths were dead at the same moment:

     1. The toggle button (.cp-side-toggle) lives in the main pane's title bar, and the drawer
        is 84vw wide, so it sits on top of that button.
     2. The "tap the chat to close" listener is bound to .chatpage-slot, which goes
        `display:none` while the editor takes its place.
     3. The "tap a row in the drawer to close" listener only matched .cside-item (chat rows),
        while the Folders tab builds its tree from .vt-node.

   On top of that the drawer had no backdrop, so there was nothing outside it to tap. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const readDashboard = (name) => fs.readFileSync(path.join(repoRoot, 'dashboard', name), 'utf8');
const consoleSource = readDashboard('console.js');
const codingSource = readDashboard('coding.js');
const indexHtml = readDashboard('index.html');

const failed = [];
// `detail` is printed next to a failing check to show what was actually found.
function check(label, passed, detail) {
  const suffix = !passed && detail ? '  [' + detail + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failed.push(label);
}

// First match of `pattern` in `text`, or '' when absent.
const firstMatch = (text, pattern) => (text.match(pattern) || [''])[0];
const zIndexOf = (rule) => Number((rule.match(/z-index:(\d+)/) || [])[1]);

// Narrow-screen CSS block. Everything below must apply to phones only, never to desktop.
const phoneCss = firstMatch(consoleSource, /@media \(max-width:860px\)\{[\s\S]*?\}\s*\}`/);
check('narrow-screen CSS block of the Chat page found', phoneCss.length > 200);

// ---- Backdrop
check(
  'open drawer gets a backdrop to tap outside of',
  /\.chatpage\.side-open::before\{[^}]*content:""/.test(phoneCss),
  phoneCss.slice(0, 120),
);
const backdropRule = firstMatch(phoneCss, /\.chatpage\.side-open::before\{[^}]*\}/);
check('backdrop covers the whole pane', /inset:0/.test(backdropRule), backdropRule);
check('backdrop is tinted, not an invisible layer', /background:/.test(backdropRule), backdropRule);
// Stacking decides everything here: the backdrop has to be above the content to catch the tap
// and below the drawer so it does not hide it.
const backdropZ = zIndexOf(backdropRule);
const drawerZ = zIndexOf(firstMatch(phoneCss, /\.chatpage-side\{[^}]*\}/));
check(
  `backdrop (z=${backdropZ}) sits below the drawer (z=${drawerZ})`,
  backdropZ > 0 && drawerZ > 0 && backdropZ < drawerZ,
);

// ---- Tapping the backdrop closes the drawer
// All close paths now live in one shared helper, _neoCotTrai. The Code page reuses the
// .chatpage* classes and once had its own broken copy (it toggled side-thu, so taps did nothing
// on a phone). Search that helper, and also require that both pages go through it.
const sharedHelper = firstMatch(
  consoleSource,
  /function _neoCotTrai\(page, sideNode, spot\)[\s\S]*?\n\t\}/,
);
check('shared helper _neoCotTrai found', sharedHelper.length > 200);
// A pseudo-element is not its own node, so the tap lands on .chatpage itself and the test must
// be e.target === page. closest(".chatpage") would also fire for taps inside the drawer.
check(
  'tap on the backdrop closes the drawer',
  /page\.addEventListener\('click', \(ev\) => \{\s*if \(ev\.target === page\) dong\(\);\s*\}\)/.test(
    sharedHelper,
  ),
  sharedHelper,
);
check(
  'closing only happens on a narrow screen',
  /const dong = \(\) => \{\s*if \(hep\(\)\) page\.classList\.remove\('side-open'\);\s*\}/.test(
    sharedHelper,
  ),
  sharedHelper,
);
check(
  'Chat page and Code page both use the helper',
  /_neoCotTrai\(page,/.test(consoleSource) && /W\.NaotaNeoCotTrai\(/.test(codingSource),
);

// ---- Opening a file closes the drawer
// Hooked into _borrowNoteEditor because every way of opening a file passes through it (tree
// click, [[wikilink]], pinned file chip). Hooking each handler would miss some.
const borrowEditor = firstMatch(consoleSource, /function _borrowNoteEditor\(dest\)[\s\S]*?\n\t\}/);
check('_borrowNoteEditor found', borrowEditor.length > 100);
check(
  'opening a file on a narrow screen closes the drawer',
  /remove\('side-open'\)/.test(borrowEditor),
  borrowEditor,
);
check(
  'that close is limited to narrow screens',
  /matchMedia\('\(max-width: 860px\)'\)\.matches/.test(borrowEditor),
  borrowEditor,
);
check(
  '#chatPage is looked up in the DOM, not taken from a renderChat local',
  /getElementById\('chatPage'\)/.test(borrowEditor),
  borrowEditor,
);
// The Files page borrows the same editor and has no #chatPage, so the lookup must be guarded.
check(
  'missing #chatPage (Files page) is skipped without throwing',
  /const _cp = document\.getElementById\('chatPage'\);\s*\n\s*if \(_cp &&/.test(borrowEditor),
  borrowEditor,
);

// ---- The earlier close paths are still there
// They remain correct in other situations; they were just not enough on their own.
check(
  'tap on the chat still closes',
  /if \(spot\) spot\.addEventListener\('click', dong\)/.test(sharedHelper),
  sharedHelper,
);
check(
  'picking a conversation in the drawer still closes',
  /closest\('\.cside-item'\)\) dong\(\)/.test(sharedHelper),
  sharedHelper,
);
// The title-bar button on the Chat page is bound directly to the shared toggle.
check(
  'toggle button still toggles on a narrow screen',
  /if \(hep\(\)\) \{\s*page\.classList\.toggle\('side-open'\);\s*return;\s*\}/.test(sharedHelper) &&
    /querySelector\('\.cp-side-toggle'\)\.onclick = _neoCotTrai\(page, sideNode, spot\)/.test(
      consoleSource,
    ),
);

check(
  'index.html bumps the console.js version so browsers drop the cached copy',
  /console\.js\?v=(12[3-9]|1[3-9]\d|[2-9]\d\d)/.test(indexHtml),
  (indexHtml.match(/console\.js\?v=\d+/) || [])[0],
);

console.log();
if (failed.length) {
  console.log('FAIL ' + failed.length + ': ' + failed.join('; '));
  process.exit(1);
}
console.log('All checks passed.');
