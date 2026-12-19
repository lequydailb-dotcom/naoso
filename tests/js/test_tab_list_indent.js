/* Tab / Shift+Tab indenting in the .md editor, and typing "- " / "1. " to start a real list.

       node tests/js/test_tab_list_indent.js

   The ask: Tab indents a line, and after typing a bullet, task or number, Enter supplies the next
   marker on its own (the Enter side is pinned in test_enter_list_continuation.js).

   The DOM behaviour was measured in a real Edge (Chromium) through DevTools with real key presses:
   26 cases covering Enter on tasks/bullets/numbers, leaving an empty task, Tab/Shift+Tab nesting
   sub-items, typing "- " / "3. " into a list, and the Edit -> markdown round trip through Turndown
   + GFM. CI has only node, so this test pins the pure logic plus the source spots that tend to drift.

   Spots that break WITHOUT a visible error:
     1. A sub-item has to live INSIDE its parent li. Chromium's execCommand("indent") places the sub
        <ul> beside the <li>, which Turndown does not read as nesting, so after saving the sub-item
        drops back a level.
     2. Tab in the raw source must indent by 4 spaces, the width Turndown writes sub-items with. Any
        other width makes the nesting jump when flipping between Edit and Source.
     3. Typing "- " in the render pane without turning it into a list saves "\- text" through
        Turndown, and Enter has nothing to continue (a bug noted in a daily log). */
const fs = require('fs');
const path = require('path');
const editorCmds = require('../../dashboard/editor-cmds.js');

const editorSource = fs.readFileSync(
  path.join(__dirname, '../../dashboard/editor-cmds.js'),
  'utf8',
);
const { indentLines, continueList, typedListMarker } = editorCmds;

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// Run indentLines and show the outcome as text: "[" and "]" wrap the selection, "|" marks a bare caret.
function pressTab(text, start, end, outdent) {
  const edit = indentLines(text, start, end, outdent);
  if (!edit) return null;
  const result = text.slice(0, edit.s) + edit.text + text.slice(edit.e);
  const { selS, selE } = edit;
  if (selS === selE) return result.slice(0, selS) + '|' + result.slice(selS);
  return result.slice(0, selS) + '[' + result.slice(selS, selE) + ']' + result.slice(selE);
}
const tab = (text, start, end) => pressTab(text, start, end, false);
const shiftTab = (text, start, end) => pressTab(text, start, end, true);

// ---------- 1. Tab in the raw source ----------
check(
  'Tab on a bullet -> the whole line moves in 4 spaces and the caret follows',
  tab('- a\n- b', 7, 7) === '- a\n    - b|',
);
check('Tab on a task -> the whole line moves in', tab('- [ ] viec', 10, 10) === '    - [ ] viec|');
check(
  'Tab on a numbered line -> the whole line moves in',
  tab('1. a\n2. b', 9, 9) === '1. a\n    2. b|',
);
check('Shift+Tab -> 4 spaces out', shiftTab('    - b', 7, 7) === '- b|');
check('Shift+Tab removes no more than 4 spaces', shiftTab('        - b', 11, 11) === '    - b|');
check('Shift+Tab also removes a real tab character', shiftTab('\t- b', 4, 4) === '- b|');
check('Shift+Tab on a line with no indent is a no-op', indentLines('- b', 3, 3, true) === null);
check(
  'CANARY: Shift+Tab does not drag the caret up a line',
  shiftTab('- a\n  - b', 6, 6) === '- a\n|- b',
);

check('Tab inside plain text -> 4 spaces at the caret', tab('abc', 1, 1) === 'a    |bc');
check('Tab on an empty line -> 4 spaces', tab('', 0, 0) === '    |');

check(
  'a multi-line selection -> every line moves in and the selection stays',
  tab('- a\n- b\nc', 0, 7) === '[    - a\n    - b]\nc',
);
check(
  'a multi-line selection -> Shift+Tab moves every line out',
  shiftTab('    - a\n    - b', 0, 15) === '[- a\n- b]',
);
check(
  'CANARY: a selection ending at the start of the next line leaves that line alone',
  tab('- a\n- b\n- c', 0, 4) === '[    - a\n]- b\n- c',
);
check(
  'nonsense positions give null',
  indentLines('abc', 5, 5, false) === null &&
    indentLines('abc', 2, 1, false) === null &&
    indentLines('abc', null, null, false) === null,
);

// A line just indented must read back as a sub-item, so the next Enter stays at that level.
const indented = '- a\n    - b';
const enterEdit = continueList(indented, indented.length);
check(
  'Enter after Tab carries the sub-item on at the same level',
  enterEdit && indented.slice(0, enterEdit.s) + enterEdit.text === '- a\n    - b\n    - ',
);

// ---------- 2. typing a marker at the start of a paragraph in the render pane ----------
check("'- ' -> bullet", typedListMarker('- ').kind === 'ul');
check(
  "'* ' and '+ ' -> bullet",
  typedListMarker('* ').kind === 'ul' && typedListMarker('+ ').kind === 'ul',
);
const numberedFromOne = typedListMarker('1. ');
check(
  "'1. ' -> numbered list from 1",
  numberedFromOne.kind === 'ol' && numberedFromOne.start === 1,
);
check("'3) ' -> numbered list from 3", typedListMarker('3) ').start === 3);
check(
  'the nbsp contenteditable inserts still matches',
  typedListMarker('-\u00a0').kind === 'ul' && typedListMarker('2.\u00a0').start === 2,
);
check(
  'CANARY: text already being typed is left alone',
  typedListMarker('- viec') === null && typedListMarker('ab- ') === null,
);
check(
  "CANARY: '-' with no space yet is left alone",
  typedListMarker('-') === null && typedListMarker('1.') === null,
);
check(
  'plain text is not a marker',
  ['', 'x ', '1 '].every((typed) => typedListMarker(typed) === null),
);

// ---------- 3. the DOM part (read from the source) ----------
const keyHandlers = editorSource.slice(editorSource.indexOf('Enter continues list / task lines'));
check('a Tab handler exists', /ev\.key !== 'Tab'/.test(keyHandlers));
check(
  'CANARY: Ctrl+Tab / Alt+Tab are left to the browser and the OS',
  /if \(ev\.ctrlKey \|\| ev\.metaKey \|\| ev\.altKey \|\| yieldKey\(ev\)\) return;/.test(keyHandlers),
);
check(
  'Tab gives way to the Vietnamese IME and to an open menu',
  /function yieldKey\(ev\)/.test(keyHandlers) &&
    /ev\.isComposing \|\| ev\.keyCode === 229/.test(keyHandlers) &&
    /popup \|\| document\.querySelector\('\.ts-pop'\)/.test(keyHandlers),
);
check(
  'CANARY: a sub-item is placed INSIDE its parent li, execCommand indent is not used',
  /nestedListIn\(prevItem, parentList\.tagName\)\.appendChild\(listItem\)/.test(keyHandlers) &&
    /owner\.appendChild\(nested\)/.test(keyHandlers) &&
    !/execCommand\(["']indent["']\)/.test(editorSource) &&
    !/execCommand\(["']outdent["']\)/.test(editorSource),
);
check(
  'Shift+Tab adopts the following items as children, in order',
  /var adopted = nestedListIn\(listItem, parentList\.tagName\);\s*while \(listItem\.nextSibling\) adopted\.appendChild\(listItem\.nextSibling\)/.test(
    keyHandlers,
  ),
);
check(
  'hand-made DOM edits fire input so the note counts as edited',
  /function markEdited\(richPane\)/.test(keyHandlers) &&
    /markEdited\(editCtx\.wys\)/.test(keyHandlers),
);
check(
  'typed markers count only in plain paragraphs, not inside li/code/quotes',
  /elem\.closest\('li,pre,code,blockquote'\)/.test(keyHandlers),
);
check(
  'a numbered list typed from a number other than 1 keeps that start',
  /setAttribute\('start'/.test(keyHandlers),
);
check('INDENT is 4 spaces', /var INDENT = ' {4}';/.test(editorSource));
// Render pane, Tab outside a list: nothing is inserted (non-breaking spaces would leak into the saved
// markdown), yet the key is still swallowed so focus stays in the editor.
const tabStart = keyHandlers.indexOf("ev.key !== 'Tab'");
const tabHandler = keyHandlers.slice(tabStart, keyHandlers.indexOf('},\n\t\t\ttrue,\n\t\t);', tabStart));
check(
  'CANARY: Tab outside a list inserts no non-breaking spaces',
  tabHandler.length > 0 &&
    !/\u00a0|\\u00a0|&nbsp;/i.test(tabHandler) &&
    !/insertText/.test(tabHandler.slice(tabHandler.indexOf('if (ev.shiftKey) return;'))),
);
check(
  'Tab outside a list still keeps focus in the editor',
  /if \(ev\.shiftKey\) return;[\s\S]*ev\.preventDefault\(\);\s*$/.test(tabHandler),
);
check('the em dash character is NOT used', !editorSource.includes('\u2014'));

console.log(failed.length ? '\nFAIL: ' + failed.length : '\nAll green');
process.exit(failed.length ? 1 : 0);
