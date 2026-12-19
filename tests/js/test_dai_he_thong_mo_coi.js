/* The "Hệ thống" strip in the rail must never be left behind once it is empty.

       node tests/js/test_dai_he_thong_mo_coi.js

   Symptom reported: now and then a large "Hệ thống" heading appeared between the
   language picker and the version row, with nothing at all underneath it.

   Cause: on narrow screens `mobile-chat.js` builds a `.rail-sys` box (heading plus a
   container) and borrows a few controls from the HUD into it (brain picker, theme
   switch, the recent-calls strip). Going back to desktop returned those controls to
   their old places but left the box itself. `ensureSysHost` kept its reference and
   returned early when one existed, so the heading stayed forever above a blank gap.

   This only shows up when the viewport WIDTH changes, which is why a read-through
   misses it: the mobile branch is correct, the way back was missing one line. */
const fs = require('fs');
const path = require('path');

const mobileChatJs = fs.readFileSync(
  path.join(__dirname, '..', '..', 'dashboard', 'mobile-chat.js'),
  'utf8',
);

const failedChecks = [];
function check(label, passed, detail) {
  const suffix = !passed && detail ? '  [' + detail + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failedChecks.push(label);
}

// Both functions are nested two tabs deep, so their body ends at "\n\t\t}".
const firstMatch = (pattern) => (mobileChatJs.match(pattern) || [''])[0];
const placeSystemBody = firstMatch(/function arrangeDrawer\(\)[\s\S]*?\n\t\t\}/);
const removeHostBody = firstMatch(/function dropDrawerBox\(\)[\s\S]*?\n\t\t\}/);

check('arrangeDrawer was found', placeSystemBody.length > 100);

// A teardown helper exists and drops the references as well as the node.
check('a helper removes the box from the rail', removeHostBody.length > 20, removeHostBody);
check(
  'it detaches the box from the DOM',
  /removeChild\(drawerBox\)/.test(removeHostBody),
  removeHostBody,
);
// Calling removeChild while keeping the variable means the next ensureSysHost returns
// early and never rebuilds, so the System group vanishes on the next narrow screen.
check(
  'it also clears the references so the box can be rebuilt',
  /drawerBox = null/.test(removeHostBody) && /drawerButtons = null/.test(removeHostBody),
  removeHostBody,
);

// Each case below inspects arrangeDrawer and prints it when the pattern is missing.
const placeSystemRules = [
  // Returning to desktop tears the box down.
  [
    'returning the controls to desktop also removes the box',
    /if \(!phone\.matches\) \{[\s\S]{0,300}borrowed\.forEach\(putBack\);\s*\n\s*borrowed = \[\];[\s\S]{0,20}dropDrawerBox\(\)/,
  ],
  // The desktop branch with an empty `borrowed` (box half-built, or controls redrawn away)
  // used to do nothing, which is exactly how the orphan heading appeared.
  [
    'desktop with an empty borrowed list still removes the box (the orphan case)',
    /\n\t\t\t\t\}\n\t\t\t\tdropDrawerBox\(\);\n\t\t\t\treturn;/,
  ],
  // Narrow screen: the heading must not stand alone either.
  [
    'narrow screen with no borrowed control left also removes the box',
    /drawerBox && !drawerBox\.querySelector\(/,
  ],
  // The recent-calls strip (#sysBar) is gone, so only two borrowed controls remain.
  [
    'looks for exactly the two borrowed controls',
    /querySelector\('\.navbar-brain, #themeToggle'\)/,
  ],
  [
    'resets borrowed after cleanup so the next borrow can happen',
    /!drawerBox\.querySelector\([\s\S]{0,80}borrowed = \[\];/,
  ],
];
for (const [label, pattern] of placeSystemRules) {
  check(label, pattern.test(placeSystemBody), placeSystemBody);
}

// The mobile branch was right all along and has to stay that way.
check(
  'narrow screen still borrows both controls',
  /borrow\(document\.querySelector\('\.navbar-brain'\)/.test(placeSystemBody) &&
    /borrow\(document\.getElementById\('themeToggle'\)/.test(placeSystemBody),
  placeSystemBody,
);
check('the removed recent-calls strip is no longer borrowed', !/sysBar/.test(mobileChatJs));
// On phones the light/dark switch sits in the drawer foot, left of the collapse button.
check(
  'theme switch moves to the drawer foot beside the collapse button',
  /borrow\(document\.getElementById\('themeToggle'\), true, true\)/.test(placeSystemBody) &&
    /foot\.insertBefore\(el, foot\.querySelector\('\.rail-collapse-btn'\)\)/.test(mobileChatJs),
);
check(
  'borrows only when nothing is borrowed yet (no double borrowing)',
  /if \(!borrowed\.length\)/.test(placeSystemBody),
  placeSystemBody,
);

console.log();
if (failedChecks.length) {
  console.log('FAIL ' + failedChecks.length + ': ' + failedChecks.join('; '));
  process.exit(1);
}
console.log('All green.');
