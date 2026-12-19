/* The code viewer (artifact) is a DIALOG IN THE MIDDLE OF THE SCREEN, and code WRAPS.
 *
 *       node tests/js/test_khung_xem_ma.js
 *
 * The bug: opening a code block from a .md file stuck the panel to the right edge of the screen, text
 * ran off to the right forever so every line had to be scrolled sideways, and clicking outside did
 * not close it.
 *
 * Three properties are guarded here because a later CSS tidy-up could easily break any of them
 * without anyone noticing:
 *
 *   1. CENTRED: the overlay centres, the real box sits inside. Not just "a wider drawer".
 *   2. WRAPS BY DEFAULT, together with `overflow-wrap`. Without the latter a long string with no
 *      spaces (a URL, base64, a path) still pushes one line out of the box, so it "wraps" yet still
 *      needs sideways scrolling.
 *   3. CLICKING OUTSIDE CLOSES IT. That is right only because this panel is purely for VIEWING; on a
 *      confirmation box, treating a stray outside click as consent would be a different matter.
 *
 * Stacking (z-index) against the maximised editor is covered by test_phong_to_md_che_het_rail.js. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const readDashboard = (...parts) =>
  fs.readFileSync(path.join(repoRoot, 'dashboard', ...parts), 'utf8');
const renderJs = readDashboard('chat-render.js');
const styleCss = readDashboard('style.css');
const viDictionary = JSON.parse(readDashboard('i18n', 'vi.json'));
const enDictionary = JSON.parse(readDashboard('i18n', 'en.json'));

const failed = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failed.push(label);
}

/** Body of the first CSS rule written exactly as `selector {`, or '' if absent. */
function cssRule(selector) {
  const start = styleCss.indexOf(selector + ' {');
  if (start === -1) return '';
  return styleCss.slice(start, styleCss.indexOf('}', start));
}

// ---------- 1. centred, no longer a drawer on the right edge ----------
const overlay = cssRule('.nt-artpanel');
check(
  'the overlay covers the whole screen',
  /position:\s*fixed/.test(overlay) && /inset:\s*0/.test(overlay),
  overlay,
);
check(
  'and centres its content',
  /align-items:\s*center/.test(overlay) && /justify-content:\s*center/.test(overlay),
  overlay,
);
check('with a dimmed scrim behind', /background:\s*var\(--scrim\)/.test(overlay), overlay);
// CANARY: exactly what made up the old drawer. Any of it left and the panel hugs the right edge again.
check(
  'CANARY: no longer pinned to the right edge (old drawer right/bottom/border-left)',
  !/right:\s*0/.test(overlay) && !/border-left/.test(overlay),
  overlay,
);
const dialogBox = cssRule('.nt-ap-box');
check(
  'the real box is .nt-ap-box, with rounded corners and a height cap',
  /border-radius/.test(dialogBox) && /max-height/.test(dialogBox),
  dialogBox,
);
check('the JS builds the box with that class', /class="nt-ap-box"/.test(renderJs));
check(
  'and marks it as a dialog for screen readers',
  /role="dialog" aria-modal="true"/.test(renderJs),
);
// A short snippet in a box 84% of the screen tall leaves it nine tenths empty; but the preview tab holds
// a 100%-tall <iframe>, and inside a content-sized box that iframe collapses to zero.
check(
  'viewing code the box hugs its content, previewing it is tall enough for the iframe',
  /\.nt-artpanel:not\(\.nt-ap-oncode\) \.nt-ap-box \{[^}]*height:/.test(styleCss),
);
check(
  'background scrolling is locked while the box is open',
  /body\.nt-artpanel-open \{[^}]*overflow:\s*hidden/.test(styleCss),
);

// ---------- 2. wrapping ----------
const codeRule = cssRule('.nt-ap-code');
check('code WRAPS by default', /white-space:\s*pre-wrap/.test(codeRule), codeRule);
check(
  'and long strings without spaces can break too',
  /overflow-wrap:\s*anywhere/.test(codeRule),
  codeRule,
);
// The shared .code-block rule sets `white-space: pre`, so this panel's rule must come AFTER it in the
// file to win (both have specificity 0,1,0).
check(
  "the panel's rule comes after .code-block so it overrides the shared one",
  styleCss.indexOf('.nt-ap-code {') > styleCss.indexOf('.code-block {'),
);
// The "Wrap" toggle was removed (nobody knew what it was for). Canary: nobody half-rebuilds it.
check(
  'CANARY: the wrap on/off button is gone',
  !/data-act="wrap"/.test(renderJs) &&
    !/wrapMa/.test(renderJs) &&
    !/nt-ap-tog|nt-ap-nowrap/.test(styleCss),
);
check(
  "the old button's i18n key was cleaned up",
  !viDictionary['crender.ap_wrap'] && !enDictionary['crender.ap_wrap'],
);
check(
  'the hint under the panel shows only while viewing code',
  /\.nt-artpanel\.nt-ap-oncode \.nt-ap-foot \{[^}]*display:\s*block/.test(styleCss) &&
    /\.nt-ap-foot \{[^}]*display:\s*none/.test(styleCss) &&
    /classList\.toggle\('nt-ap-oncode', onCode\)/.test(renderJs),
);
for (const key of ['crender.ap_edit_hint', 'crender.art_lines_n']) {
  check('key ' + key + ' exists in both vi and en', !!viDictionary[key] && !!enDictionary[key]);
}

// ---------- 2b. code is EDITABLE inside the panel (bug: "opened the file, nowhere to edit") ----------
check(
  'the code block in the panel is contenteditable',
  /setAttribute\('contenteditable', 'plaintext-only'\)/.test(renderJs),
);
check(
  'edits are read back through textContent (split highlight spans do not matter)',
  /item\.code = codeEl\.textContent/.test(renderJs),
);
check(
  'the panel works on a COPY, the registry is untouched (original message and later opens stay)',
  /shownArtifact = \{ type: item\.type, lang: item\.lang, code: item\.code \};/.test(renderJs),
);
check(
  'Copy and Download read curArt.code, so they take the edited version',
  /copyWithTick\(shownArtifact\.code, control\)/.test(renderJs) &&
    /saveArtifact\(shownArtifact\)/.test(renderJs),
);

// ---------- 3. clicking outside closes it ----------
check(
  'a click on the OVERLAY (not the box) closes it',
  /if \(event\.target === viewer\) return hideViewer\(\);/.test(renderJs),
);
check(
  'Esc still closes it as before',
  /event\.key !== 'Escape' \|\| !viewer \|\| !viewer\.classList\.contains\('open'\)\) return;\s*event\.stopPropagation\(\);\s*hideViewer\(\);/.test(renderJs),
);
check(
  'opening moves focus into the box (Tab does not wander onto the covered page)',
  /querySelector\('\.nt-ap-close'\)[\s\S]{0,60}\.focus\(\)/.test(renderJs),
);

// The Copy button became an SVG icon whose textContent is empty: restoring it from textContent would
// leave a blank button after one second, with nothing to click.
check(
  'the Copy button is restored through innerHTML, not textContent',
  /var before = button\.innerHTML;[\s\S]{0,140}button\.innerHTML = before;/.test(renderJs) &&
    !/button\.textContent = before;\s*\}, 1000\)/.test(renderJs),
);

if (failed.length) {
  console.log(`\nFAIL ${failed.length} muc: ` + failed.join(', '));
  process.exit(1);
}
console.log('\nOK - test_khung_xem_ma: tat ca pass');
