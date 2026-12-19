/* The only password fields are Naota's own sign-in boxes, and each lives in a form of its own.

       node tests/js/test_password_fields.js

   Chrome's password manager lumps every input outside a <form> into ONE form. The dashboard used
   to have no form at all, two boxes marked autocomplete="username" (sign-in and the setup
   wizard), and some two dozen API key and token boxes typed as passwords. Chrome then ignored
   both username hints (it only trusts one when exactly one exists), treated the visible text box
   nearest a password field as the username, and offered the saved Naota password inside search
   boxes. Accepting that also pasted the Naota password into API key boxes.

   What this file locks in:
   1. Key and token boxes are masked text: type="text" with data-secret, masked by style.css,
      never type="password".
   2. type="password" appears only on Naota's own sign-in boxes (SIGN_IN_IDS below), each inside
      <form class="cred-form" onsubmit="return false">, so a password manager keeps them separate
      from the rest of the page.
   3. Every autocomplete="username" box also sits in such a form, leaving the page-wide group
      without any username hint.
   4. .cred-form uses display: contents, so the wrapper does not affect layout. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');
const dashboardDir = path.join(repoRoot, 'dashboard');
const readDashboard = (name) => fs.readFileSync(path.join(dashboardDir, name), 'utf8');

const failures = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : '  -> ' + detail;
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failures.push(label);
}

// Naota's own sign-in boxes: sign-in screen, setup wizard, Settings block, Account page, turning 2FA off.
const SIGN_IN_IDS = [
  'authPass',
  'wzPass',
  'wzPass2',
  'setAuthCur',
  'setAuthPass',
  'setAuthPass2',
  'acCur',
  'acPass',
  'acPass2',
  'tfaPw',
];

function lineAround(text, index) {
  const start = text.lastIndexOf('\n', index) + 1;
  return text.slice(start, text.indexOf('\n', index));
}
const isCommentLine = (line) => /^\s*(\/\/|\/\*|\*)/.test(line);

const dashboardFiles = fs
  .readdirSync(dashboardDir)
  .filter((name) => /\.(js|html)$/.test(name) && !/\.min\./.test(name));

// Walk every type="password" in the dashboard; sign-in ids are collected, anything else is a leak.
const leaks = [];
const seenSignInIds = new Set();
for (const fileName of dashboardFiles) {
  const text = readDashboard(fileName);
  const passwordType = /type=\\?"password\\?"/g;
  let hit;
  while ((hit = passwordType.exec(text))) {
    const line = lineAround(text, hit.index);
    // A comment describing the old approach is not a real field.
    if (isCommentLine(line)) continue;
    const tag = text.slice(text.lastIndexOf('<input', hit.index), text.indexOf('>', hit.index) + 1);
    const id = (tag.match(/id="([A-Za-z0-9]+)"/) || [])[1];
    if (id && SIGN_IN_IDS.includes(id)) seenSignInIds.add(id);
    else leaks.push(fileName + ': ' + line.trim().slice(0, 140));
  }
  // A ternary like type="${secret ? "password" : "text"}" would sneak the old way back into a key box.
  if (/["']password["']\s*:\s*["']text["']/.test(text))
    leaks.push(fileName + ': password/text ternary');
}
check(
  'no key or token box uses type password (data-secret instead)',
  leaks.length === 0,
  leaks.join(' | '),
);
check(
  'every sign-in box is still a password field',
  SIGN_IN_IDS.every((id) => seenSignInIds.has(id)),
  SIGN_IN_IDS.filter((id) => !seenSignInIds.has(id)).join(', '),
);

// True when position `at` falls between a <form class="cred-form" ...> and its </form>.
function insideCredForm(text, at) {
  const formStart = text.lastIndexOf('<form class="cred-form"', at);
  if (formStart < 0) return false;
  return text.indexOf('</form>', formStart) > at;
}

const markupSources = {
  'index.html': readDashboard('index.html'),
  'console.js': readDashboard('console.js'),
};

for (const id of SIGN_IN_IDS) {
  const marker = 'id="' + id + '"';
  const owner = Object.keys(markupSources).find((name) => markupSources[name].includes(marker));
  check(
    `#${id} is wrapped in a cred-form`,
    !!owner && insideCredForm(markupSources[owner], markupSources[owner].indexOf(marker)),
  );
}

for (const [fileName, text] of Object.entries(markupSources)) {
  const usernameHint = /autocomplete="username"/g;
  let outside = 0;
  let hit;
  while ((hit = usernameHint.exec(text))) if (!insideCredForm(text, hit.index)) outside++;
  check(
    `${fileName}: each autocomplete="username" box is wrapped in a cred-form`,
    outside === 0,
    outside,
  );

  const credForms = text.match(/<form class="cred-form"[^>]*>/g) || [];
  check(
    `${fileName}: each cred-form blocks its own submit`,
    credForms.length > 0 && credForms.every((tag) => /onsubmit="return false"/.test(tag)),
  );
}

const styleSheet = readDashboard('style.css');
check(
  'style.css: .cred-form uses display: contents',
  /\.cred-form\s*\{\s*display:\s*contents;\s*\}/.test(styleSheet),
);
check(
  'style.css: data-secret boxes stay masked until revealed',
  /input\[data-secret\]:not\(\[data-secret="shown"\]\)\s*\{\s*-webkit-text-security:\s*disc;/.test(
    styleSheet,
  ),
);

const consoleSource = markupSources['console.js'];
check(
  'console.js: SECRET_ATTRS gives masked text',
  /const SECRET_ATTRS =\s*'type="text" data-secret /.test(consoleSource),
);
const revealToggles =
  consoleSource.match(
      /(\w+)\.dataset\.secret = \1\.dataset\.secret === (['"])shown\2 \? \2\2 : \2shown\2/g,
    ) || [];
check(
  'console.js: the eye button reveals via data-secret, not via type',
  revealToggles.length === 2,
);

// A masked box stays masked whatever its type, so revealing means data-secret="shown". Setting
// `.type = "text"` has no visible effect and leaves the owner copying dots (this happened with the
// generated webhook secret in conversations.js).
const revealsByType = dashboardFiles.filter((name) =>
  /\b(n|v|inp|box|val|value|field|pane|count)\.type = ['"]text['"]/.test(readDashboard(name)),
);
check(
  'no code reveals a masked box by changing its type',
  revealsByType.length === 0,
  revealsByType.join(', '),
);

if (failures.length) {
  console.log(`\n${failures.length} check(s) failed`);
  process.exit(1);
}
console.log('\nall ok');
