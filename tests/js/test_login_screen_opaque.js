/*
 * The sign-in screen has to hide the dashboard behind it completely.
 *
 *   node tests/js/test_login_screen_opaque.js
 *
 * Reported: the sign-in box sat on a see-through scrim with a 6px blur, so the app layout was
 * still readable underneath, worst in the light theme where the scrim alpha is 0.34. No data
 * leaked, since the server answers 401 to every data endpoint for an anonymous client; this
 * closes the visual leak only.
 *
 * The fix gives #authOverlay alone a solid backdrop. Other modals keep their scrim on purpose:
 * a signed-in user opens them and is meant to see the page behind.
 */
const fs = require('fs');
const path = require('path');

const DASHBOARD = path.join(__dirname, '..', '..', 'dashboard');
const stylesheet = fs.readFileSync(path.join(DASHBOARD, 'style.css'), 'utf8');
const indexHtml = fs.readFileSync(path.join(DASHBOARD, 'index.html'), 'utf8');

const failures = [];
function check(label, passed, detail) {
  const note = !passed && detail ? `  [${detail}]` : '';
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}${note}`);
  if (!passed) failures.push(label);
}

// Declarations of every rule whose selector list mentions #authOverlay, joined together.
const overlayRules = [...stylesheet.matchAll(/([^{}]*#authOverlay[^{}]*)\{([^{}]*)\}/g)];
const overlayDeclarations = overlayRules.map((rule) => rule[2]).join('\n');

check('style.css has a rule for #authOverlay', overlayRules.length > 0);
check(
  'the backdrop is the solid page colour, not the see-through scrim',
  /background:\s*var\(--bg\)/.test(overlayDeclarations) && !/--scrim/.test(overlayDeclarations),
  overlayDeclarations.trim(),
);

// The declared values are read out instead of matched with a lookahead: `\s*` can backtrack to
// zero spaces, which would let `(?!none)` match "backdrop-filter: none" itself.
const blurValues = [...overlayDeclarations.matchAll(/backdrop-filter:\s*([^;}]+)/g)].map((m) =>
  m[1].trim(),
);
const allNone = blurValues.every((value) => value === 'none');
check('there is no blur, which would let the layout show', allNone, blurValues.join(' | '));
check(
  'the blur is turned off explicitly so the shared .modal-overlay blur cannot return',
  blurValues.length > 0 && allNone,
  blurValues.join(' | '),
);

// A solid colour only hides the page when --bg has no alpha, in both themes.
const pageColours = [...stylesheet.matchAll(/(^|[\s;{])--bg:\s*([^;]+);/g)].map((m) => m[2].trim());
const coloursNote = pageColours.join(' | ');
check('--bg is set for both the dark and the light theme', pageColours.length >= 2, coloursNote);
check(
  'each --bg value is an opaque six-digit hex colour',
  pageColours.length > 0 && pageColours.every((value) => /^#[0-9a-f]{6}$/i.test(value)),
  coloursNote,
);

// Scope: the shared modal rule keeps its scrim, or every other dialog would hide the page.
const sharedModalRule = (stylesheet.match(/\.modal-overlay\s*\{[^}]*\}/) || [''])[0];
check(
  'other modals still use the see-through scrim',
  /background:\s*var\(--scrim\)/.test(sharedModalRule),
  sharedModalRule,
);

// The targeted element must exist and still be a modal stacked on top.
check('index.html still has an #authOverlay element', /id="authOverlay"/.test(indexHtml));
check(
  '#authOverlay keeps the modal-overlay class, and with it the stacking and layout',
  /class="modal-overlay"\s+id="authOverlay"/.test(indexHtml),
);

if (failures.length) {
  console.log(`\n${failures.length} FAILED`);
  process.exit(1);
}
console.log('\nall ok');
