/* Opening a .txt or .md file on a PHONE must always leave a way back out.

       node tests/js/test_xem_file_tren_dien_thoai.js

   The bug: on a phone, a file opened from the chat or the .md viewer had no reachable close
   button, and nothing returned to the previous screen.

   Reading the source showed three causes stacking into one trap:

     1. The editor called `ta.focus()` the moment it opened. On a phone that pops the on-screen
        keyboard over half the display and the browser scrolls the textarea into the middle.
        The modal card was centred against the FULL screen height (`max-height:88vh`), so its
        top edge, where Close lives, was pushed out of view.
     2. The other exits did not work there either: phones have no Esc key, and the backdrop
        only listened for `mousedown`, which iOS does not reliably fire on a plain <div>.
     3. The phone's Back button left the app instead of closing the modal, because no history
        entry had been pushed.

   Desktop never showed it: the wide screen keeps Close in view and Esc is always there.

   CI only has node, so this file pins the parts of the contract visible in the source. */
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const editorSource = fs.readFileSync(path.join(dashboardDir, 'file-editor.js'), 'utf8');

const failedLabels = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failedLabels.push(label);
}

// Each entry: [label, predicate]. Run in order so the printed report reads top to bottom.
function runGroup(entries) {
  for (const [label, predicate] of entries) check(label, predicate());
}

// --- Part 1: do not drop the caret into the textarea on a touch screen ---------------------
// This is the root fix: with no keyboard popping up the card fits and Close stays visible.
// A user who taps over to the edit mode themselves does want focus, so that path stays.
runGroup([
  [
    'CANARY: a touch-screen gate runs before any focus',
    () => /function\s+focusNeuDuocPhep/.test(editorSource),
  ],
  [
    'the gate detects touch via pointer:coarse, not the user agent',
    () => /pointer:\s*coarse/.test(editorSource),
  ],
  [
    'CANARY: the plain-file editor no longer focuses straight on open',
    () =>
      !/setTimeout\(function \(\) \{ try \{ ta\.focus\(\); \} catch \(e\) \{\} \}, 30\);/.test(
        editorSource,
      ),
  ],
  [
    'the .md editor passes through the same gate',
    () => /setMode\(['"]wys['"]\);\s*focusNeuDuocPhep\(wys\)/.test(editorSource),
  ],
  [
    'tapping into edit mode by hand still focuses',
    () =>
      /bWys\.onclick = function \(\) \{\s*setMode\(['"]wys['"]\);\s*focusQuietly\(wys\);/.test(
        editorSource,
      ) && /function focusQuietly\(target\) \{[\s\S]{0,80}target\.focus\(\)/.test(editorSource),
  ],
]);

// --- Part 2: narrow screens go full screen and Close never drifts out of reach -------------
const narrowCss = (editorSource.match(/@media\(max-width:700px\)\{[\s\S]{0,1200}?\n\s*['"]\}['"]/) || [
  '',
])[0];
const styleCss = fs.readFileSync(path.join(dashboardDir, 'style.css'), 'utf8');
// The card stretches with the fixed backdrop (inset:0, align-items:stretch) instead of using
// 100dvh. The backdrop now pads for the iPhone safe area when launched from the home screen
// (the see-through status bar used to cover the card's top and its Close button); 100dvh plus
// that padding would make the card overflow at the bottom.
runGroup([
  ['there is a dedicated narrow-screen CSS block', () => narrowCss.length > 0],
  [
    'CANARY: card fills the backdrop height instead of a centred 88vh',
    () =>
      /\.jvfe-card\{[^"']*height:auto;align-self:stretch;max-height:none/.test(narrowCss) &&
      /align-items:stretch/.test(narrowCss),
  ],
  [
    'backdrop pads exactly the safe area so the card meets all four edges',
    () =>
      /\.jvfe-modal\{padding:env\(safe-area-inset-top,0px\) env\(safe-area-inset-right,0px\) env\(safe-area-inset-bottom,0px\) env\(safe-area-inset-left,0px\)/.test(
        narrowCss,
      ),
  ],
  [
    'the maximised note editor (always maximised when narrow) pads the iPhone safe area',
    () => /\.note-editor\.ne-full \{[^}]*padding: env\(safe-area-inset-top, 0px\)/.test(styleCss),
  ],
  ['card header sticks to the top while the body scrolls', () => /position:sticky/.test(narrowCss)],
  ['icon buttons are finger sized (>=40px)', () => /\.jvfe-btn\.icon\{width:40px/.test(narrowCss)],
  // The scroll-lock class was being added for ages with no CSS rule behind it, so the page
  // behind the modal kept scrolling.
  [
    'CANARY: body.jvfe-open really locks scrolling',
    () => /body\.jvfe-open\{overflow:hidden\}/.test(editorSource),
  ],
]);

// --- Part 3: three ways out, not one -------------------------------------------------------
runGroup([
  [
    'CANARY: the phone Back button closes the editor',
    () => /addEventListener\(['"]popstate['"]/.test(editorSource),
  ],
  ['opening pushes a history step for Back to pop', () => /history\.pushState/.test(editorSource)],
  [
    'closing with X releases that step so Back is never a dead press',
    () => /history\.back\(\)/.test(editorSource),
  ],
  [
    'the backdrop listens for click too, not only mousedown (iOS)',
    () => /modal\.addEventListener\(['"]click['"]/.test(editorSource),
  ],
  ['Esc still works on desktop', () => /ev\.key === ['"]Escape['"]/.test(editorSource)],
  [
    'every file kind still renders a Close button',
    () => (editorSource.match(/closeBtn\(\)/g) || []).length >= 5,
  ],
]);

console.log('');
if (failedLabels.length) {
  console.log(
    'FAIL - test_xem_file_tren_dien_thoai: ' +
      failedLabels.length +
      ' broken: ' +
      failedLabels.join(', '),
  );
  process.exit(1);
}
console.log('OK - test_xem_file_tren_dien_thoai: everything holds');
