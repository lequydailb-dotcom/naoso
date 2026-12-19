/*
 * Three UX bugs fixed together (shipped alongside a Groq 429 fix).
 *
 *   node tests/js/test_ui_fixes_0_12_1.js
 *
 * 1. A zoomed chat did not close on a tab switch, so its overlay covered the new page.
 * 2. On a phone, tapping a note opened the editor, whose button bar overflowed the narrow screen
 *    and left no way out.
 * 3. Changing the model on the Models page did not update the model bar in the chat.
 *
 * Every check reads the real source rather than a copy of the expected text.
 */
const fs = require('fs');
const path = require('path');

const dashboardFile = (name) =>
  fs.readFileSync(path.join(__dirname, '..', '..', 'dashboard', name), 'utf8');
const consoleSource = dashboardFile('console.js');
const editorSource = dashboardFile('file-editor.js');

const failures = [];
function check(label, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}`);
  if (!passed) failures.push(label);
}

// The text of console.js from `startMarker` up to `endMarker` (searched after the start). The end
// marker may be a string or a RegExp.
function sliceBetween(startMarker, endMarker, searchOffset = 0) {
  const start = consoleSource.indexOf(startMarker);
  let end;
  if (endMarker instanceof RegExp) {
    const found = start < 0 ? -1 : consoleSource.slice(start + searchOffset).search(endMarker);
    end = found < 0 ? -1 : start + searchOffset + found;
  } else {
    end = consoleSource.indexOf(endMarker, start + searchOffset);
  }
  return { start, end, text: consoleSource.slice(start, end) };
}

// Bug 1. The old zoom overlay BORROWED cockpit nodes (#chatArea, #modelBar...) and, when the page
// changed without closing it, stayed on top while still holding them. The root fix removed the
// overlay: zooming now navigates to the Chat page. test_chat_zoom_sang_trang.js covers that path;
// this file only pins the invariant that no floating layer borrows HUD nodes again.
const navigate = sliceBetween('function navigateTo(id)', '\n\tfunction ', 10);
check('navigateTo was found', navigate.start !== -1 && navigate.end > navigate.start);
// _pageLeave hands the nodes back to the HUD before cviewBody is overwritten.
check(
  'leaving a page returns the chat nodes to the HUD first',
  navigate.text.indexOf('_pageLeave') !== -1 &&
    navigate.text.indexOf('leave()') < navigate.text.indexOf('store.active = id'),
);
check(
  'CANARY: no floating layer borrows HUD nodes any more',
  dashboardFile('chat-zoom.js').indexOf('appendChild') === -1,
);

// Bug 2. Phones do not open the note editor.
const openNote = sliceBetween('window.NaotaOpenNote = function', /\n\s*\};/);
check('NaotaOpenNote was found', openNote.start !== -1 && openNote.end > openNote.start);
check('on a phone the note editor is NOT opened', openNote.text.indexOf('isNarrow()') !== -1);
// Doing nothing silently would repeat a UX mistake fixed elsewhere, so the reason is shown. It
// uses the console.js toast: window.NaotaToast never existed, so the older call said nothing.
check(
  'the user is told why instead of nothing happening',
  /toast\(window\.t\(['"]cs\.note_mobile_off['"]\)\)/.test(openNote.text),
);
check(
  'the phone guard comes BEFORE openNote is called',
  openNote.text.indexOf('isNarrow()') < openNote.text.indexOf('openNote('),
);
// Reached some other way (the Files page), the editor must still be escapable.
check('the editor has narrow-screen CSS', editorSource.indexOf('@media(max-width:700px)') !== -1);
check('its button bar wraps instead of overflowing', editorSource.indexOf('flex-wrap:wrap') !== -1);

// Bug 3. A model change refreshes every place that shows it. The old check on the engine badge
// went away with that badge at the top of the chat; a canary pointing at deleted code guards
// nothing. The model bar and the Models page remain.
check(
  'a shared refresh function exists',
  consoleSource.indexOf('function refreshModelUi()') !== -1,
);
check('the model bar is refreshed', consoleSource.indexOf('window.initModelBar') !== -1);

const saveStart = consoleSource.search(/async function saveSetting\(\w+, dataObj\)/);
const saveEnd = consoleSource.indexOf('\n\t}', saveStart);
const saveSetting = consoleSource.slice(saveStart, saveEnd > saveStart ? saveEnd : saveStart + 900);
// The name saveSetting gives its first parameter (the settings section).
const sectionParam = (consoleSource.slice(saveStart).match(/^async function saveSetting\((\w+),/) ||
  [])[1];
check('saving the model setting refreshes at once', saveSetting.indexOf('refreshModelUi()') !== -1);
check(
  'the refresh is limited to model changes',
  new RegExp('\\b' + sectionParam + ' === [\'"]model[\'"]').test(saveSetting) &&
    new RegExp('append\\([\'"]section[\'"], ' + sectionParam + '\\)').test(saveSetting),
);
check('returning to chat/home also refreshes', navigate.text.indexOf('refreshModelUi()') !== -1);

console.log();
if (failures.length) {
  console.log(`THAT BAI ${failures.length}: ${failures.join(', ')}`);
  process.exit(1);
}
console.log('OK - test_ui_fixes_0_12_1: tat ca pass');
