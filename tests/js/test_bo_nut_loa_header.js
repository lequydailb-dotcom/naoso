/* The speaker button (Naota voice on/off) is gone: first from the header, now from the input bar too.

       node tests/js/test_bo_nut_loa_header.js

   One voice switch had three places to press it: a speaker in the header, a speaker on the
   chat input bar and a toggle in Quick settings. The header one went to make room for the
   inbox. The decision was "no speaker toggle any more, the mic is enough: mic on means voice on".
   So the input-bar button (#ttsToggleBar) is gone too and app.js calls window.NaotaTts.set()
   from the mic. The Quick settings toggle (#qsTts) duplicated the mic and was removed as well:
   pressing the mic calls Naota (voice on), hanging up turns it off. quick-settings.js must
   still cope when that element is missing.

   The trap in removing an element: app.js kept it in a module-level `const` and called
   `ttsToggle.addEventListener(...)` with NO null guard. Drop the button but keep that line and
   getElementById returns null, a TypeError fires during load and app.js dies halfway through.
   That takes chat, voice and the model badge with it, not just one button. So this test looks
   at all three files that used to hold that id: app.js, quick-settings.js and mobile-chat.js. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const readRepoFile = (rel) => fs.readFileSync(path.join(repoRoot, rel), 'utf8');

const indexHtml = readRepoFile('dashboard/index.html');
const appJs = readRepoFile('dashboard/app.js');
const quickSettingsJs = readRepoFile('dashboard/quick-settings.js');
const mobileChatJs = readRepoFile('dashboard/mobile-chat.js');
const voiceJs = readRepoFile('dashboard/voice.js');

const failedLabels = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failedLabels.push(label);
}

// --- 1. None of the three voice controls is left in the page markup ---
const removedIds = [
  ['the header has no speaker button', 'id="ttsToggle"'],
  ['the INPUT BAR speaker is gone too (voice follows the mic)', 'id="ttsToggleBar"'],
  ['the Quick settings voice toggle is gone (it duplicated the mic)', 'id="qsTts"'],
];
for (const [label, attribute] of removedIds) {
  check(label, indexHtml.indexOf(attribute) === -1);
}

// --- 2. CANARY: no script still looks up the removed id ---
// This is the real guard. `ttsToggle.addEventListener` on null throws a TypeError, and with no
// try/catch around it the second half of app.js would never run.
const countLookups = (source) =>
  (source.match(/getElementById\(\s*["']ttsToggle["']\s*\)/g) || []).length;
const lookupSites = [
  ['app.js no longer looks up #ttsToggle', appJs],
  ['quick-settings.js no longer looks up #ttsToggle', quickSettingsJs],
  ['mobile-chat.js no longer carries #ttsToggle into the narrow rail', mobileChatJs],
];
for (const [label, source] of lookupSites) {
  const found = countLookups(source);
  check(label, found === 0, found);
}
check(
  'CANARY: app.js never touches ttsToggle.<anything> (null would kill the whole file)',
  !/(^|[^.\w])ttsToggle\s*\./m.test(appJs),
);
check('app.js declares no const ttsToggle', !/const\s+ttsToggle\s*=/.test(appJs));

// --- 3. The one control left works fully: driven by the mic, Quick settings in sync ---
check(
  'quick-settings does not look up #ttsToggleBar (removed, the lookup would be null)',
  !/['"]ttsToggleBar['"]/.test(quickSettingsJs),
);
check(
  'mobile-chat.js no longer treats #ttsToggleBar as a real button',
  !/getElementById\(\s*["']ttsToggleBar["']\s*\)/.test(mobileChatJs),
);
check(
  'quick-settings exposes window.NaotaTts.set for the mic',
  /window\.NaotaTts = \{ set: setSpeech/.test(quickSettingsJs),
);
// Voice is no longer remembered across reloads: every page load starts OFF and only turning
// the MIC on starts reading aloud. An older test looked for the "naota.ttsEnabled" string and
// stayed green thanks to a dead persist() function, a false pass guarding a promise the
// product had already dropped.
check('voice starts OFF on every page load', /let speaking = false;/.test(quickSettingsJs));
check(
  'the old choice is neither read nor written in localStorage',
  quickSettingsJs.indexOf('naota.ttsEnabled') === -1 &&
    !/localStorage\.(get|set)Item/.test(quickSettingsJs),
);
check(
  'only the MIC turns voice on (the toggle must ask handsFreeActive)',
  /toggle\.checked && micIsOn\(\)/.test(quickSettingsJs) && /handsFreeActive/.test(quickSettingsJs),
);
check(
  'voice.js does not persist the choice across reloads either',
  voiceJs.indexOf('naota.ttsEnabled') === -1,
);
check(
  'CANARY: quick-settings copes without #qsTts (a null lookup just stops, no crash)',
  /const toggle = byId\('qsTts'\);\s*if \(!toggle\) return;/.test(quickSettingsJs) &&
    /const toggle = byId\('qsTts'\);\s*if \(toggle\)/.test(quickSettingsJs),
);
check('app.js switches voice with the mic', /window\.NaotaTts\.set\(talkMode\)/.test(appJs));

// --- 4. Cache busting: an edited file needs a bumped ?v=, or browsers keep the old copy ---
function cacheVersion(fileName) {
  const escaped = fileName.replace(/\./g, '\\.').replace('-', '\\-');
  const hit = indexHtml.match(new RegExp(escaped + '\\?v=(\\d+)')) || [];
  return Number(hit[1] || 0);
}
const minimumVersions = [
  ['app.js', 94],
  ['quick-settings.js', 6],
  ['mobile-chat.js', 6],
];
for (const [fileName, minimum] of minimumVersions) {
  const version = cacheVersion(fileName);
  check(fileName + ' has a bumped ?v= (>= ' + minimum + ')', version >= minimum, version);
}

console.log();
if (failedLabels.length) {
  console.log('FAILED ' + failedLabels.length + ': ' + failedLabels.join(', '));
  process.exit(1);
}
console.log('OK - test_bo_nut_loa_header: everything holds');
