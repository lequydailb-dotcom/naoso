/* In the .md editor, Enter carries a task or list line on to the next line.

       node tests/js/test_enter_list_continuation.js

   The ask: pressing Enter while writing a task should start the next task straight away, without
   clicking the checkbox button for every line.

   Four spots can break WITHOUT any visible error, so each has a guard here:

     1. Pattern order. "- [ ] x" also fits the bullet pattern "- x"; testing bullets first turns
        Enter into a plain bullet and drops the checkbox.
     2. Empty line. With no way out of the list the user is trapped, every Enter adds another empty
        task. Enter on an empty task has to DELETE the marker.
     3. Ticked box. Carrying on from "- [x] done" must yield an unticked "- [ ] ", otherwise the new
        task starts life already done.
     4. Vietnamese IME. An Enter that commits IME text (isComposing) is not a line break; grabbing it
        eats characters while typing Vietnamese. */
const fs = require('fs');
const path = require('path');
const editorCmds = require('../../dashboard/editor-cmds.js');

const editorSource = fs.readFileSync(
  path.join(__dirname, '../../dashboard/editor-cmds.js'),
  'utf8',
);
const { parseListLine, continueList } = editorCmds;

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// ---------- 1. reading one line's marker ----------
check(
  'an unticked task is parsed',
  JSON.stringify(parseListLine('- [ ] mua sữa')) ===
    JSON.stringify({
      kind: 'task',
      indent: '',
      content: 'mua sữa',
      marker: '- [ ] ',
      next: '- [ ] ',
    }),
);
check('a ticked task is still a task', parseListLine('- [x] xong').kind === 'task');
check(
  'CANARY: carrying on from a ticked task gives an UNTICKED box',
  parseListLine('- [x] xong').next === '- [ ] ',
);
check(
  '* and + start tasks as well',
  parseListLine('* [ ] a').kind === 'task' && parseListLine('+ [ ] a').kind === 'task',
);
check(
  'CANARY: tasks are matched before bullets, never taken for a bullet',
  parseListLine('- [ ] a').kind !== 'ul',
);

const bulletLine = parseListLine('- việc');
check('bullet', bulletLine.kind === 'ul' && bulletLine.next === '- ');

// [label, line, expected next marker]
const nextMarkerCases = [
  ['numbered list counts up by one', '3. bước ba', '4. '],
  ['a 2)-style number keeps its mark', '2) hai', '3) '],
  ['numbers with more digits still count up', '9. chín', '10. '],
  ['a nested item keeps its indent', '    - con', '    - '],
];
for (const [label, line, expected] of nextMarkerCases) {
  check(label, parseListLine(line).next === expected);
}

// [label, line] for lines that are not list items at all
const notListCases = [
  ['plain text is not a list', 'chỉ là chữ'],
  ['an empty line is not a list', ''],
  ['a heading is not a list', '## Tiêu đề'],
  ['CANARY: a --- rule is not taken for a bullet', '---'],
];
for (const [label, line] of notListCases) check(label, parseListLine(line) === null);

check(
  'the nbsp used by the render pane still matches',
  parseListLine('-\u00a0[ ]\u00a0việc').kind === 'task',
);

// ---------- 2. Enter in the raw source pane: the edit it produces ----------
// Apply the returned edit to the text and mark the final caret with "|", so the result reads as is.
function pressEnter(text, caret) {
  const edit = continueList(text, caret);
  if (!edit) return null;
  const after = text.slice(0, edit.s) + edit.text + text.slice(edit.e);
  const newCaret = edit.s + edit.text.length;
  return after.slice(0, newCaret) + '|' + after.slice(newCaret);
}

// [label, text, caret, expected text with "|" at the caret]
const editCases = [
  ['Enter at the end of a task -> a new task', '- [ ] mua sữa', 13, '- [ ] mua sữa\n- [ ] |'],
  [
    'Enter inside a task -> the rest of the line moves into the new task',
    '- [ ] mua sữa',
    9,
    '- [ ] mua\n- [ ] | sữa',
  ],
  ['Enter at the end of a bullet -> a new bullet', '- việc', 6, '- việc\n- |'],
  ['Enter at the end of a numbered line -> the next number', '1. một', 6, '1. một\n2. |'],
  // A line holding only a marker: Enter DELETES the marker so the user leaves the list.
  ['Enter on an empty task -> marker deleted', '- [ ] ', 6, '|'],
  ['Enter on an empty bullet -> marker deleted', '- ', 2, '|'],
  [
    'deleting the marker leaves the other lines alone',
    '- [ ] a\n- [ ] \n- [ ] b',
    14,
    '- [ ] a\n|\n- [ ] b',
  ],
];
for (const [label, text, caret, expected] of editCases) {
  check(label, pressEnter(text, caret) === expected);
}

check('a plain line gets an ordinary Enter', continueList('chỉ là chữ', 5) === null);
check('empty text gets an ordinary Enter', continueList('', 0) === null);
check(
  'CANARY: a caret still inside the marker does not stack markers',
  continueList('- [ ] a', 3) === null,
);
check('a caret right after the marker continues', !!continueList('- [ ] a', 6));
check(
  'a nonsense caret position gives null',
  continueList('- [ ] a', null) === null && continueList('- [ ] a', 99) === null,
);

// Inside a code fence "- a" is code, not a list, so Enter must not extend it.
check('CANARY: no continuation inside a ``` fence', continueList('```\n- a\n```', 7) === null);
check('CANARY: no continuation inside a ~~~ fence', continueList('~~~\n- [ ] a\n~~~', 11) === null);
check('nor inside a fence that never closes', continueList('text\n```js\n1. a', 15) === null);
check(
  'lists after a closed fence continue again',
  pressEnter('```\ncode\n```\n- a', 16) === '```\ncode\n```\n- a\n- |',
);

// It is the caret's line that counts, not the file's first line.
check(
  "in a multi-line file the caret's own line is continued",
  pressEnter('# Ghi chú\n\n- [ ] một\n', 20) === '# Ghi chú\n\n- [ ] một\n- [ ] |\n',
);
check(
  'a nested item keeps its indent when continued',
  pressEnter('- [ ] cha\n    - [ ] con', 23) === '- [ ] cha\n    - [ ] con\n    - [ ] |',
);

// ---------- 3. the browser key handler (read from the source) ----------
const handlerStart = editorSource.indexOf('Enter continues list / task lines');
check('the DOM part has an Enter handler', handlerStart > 0);
const handler = editorSource.slice(handlerStart);
check(
  'CANARY: an Enter that commits Vietnamese IME text is not taken over',
  /ev\.isComposing \|\| ev\.keyCode === 229/.test(handler),
);
check(
  'Shift/Ctrl/Alt + Enter are left to the browser',
  /ev\.shiftKey \|\| ev\.ctrlKey \|\| ev\.metaKey \|\| ev\.altKey/.test(handler),
);
check(
  'with the "/" menu or the task suggestion menu open, Enter belongs to the menu',
  /if \(popup \|\| document\.querySelector\('\.ts-pop'\)\)/.test(handler),
);
check('a selection is not touched', /selectionStart !== sourceArea\.selectionEnd/.test(handler));
check(
  'works in both modes: raw source and render pane',
  /editCtx\.mode\(\) === 'source'/.test(handler) && /liAtCaret\(editCtx\.wys\)/.test(handler),
);
check(
  'render pane: an empty task exits the list',
  /liIsEmpty\(listItem\)\) \{\s*if \(exitList\(listItem\)\)/.test(handler),
);
check(
  'render pane: the new li receives a checkbox',
  /fillNewTask/.test(handler) && handler.includes("insertAdjacentHTML('afterbegin', CB_HTML)"),
);
check(
  'CANARY: the new li does not inherit the done strike-through',
  /classList\.remove\('task-done'\)/.test(handler),
);
// Enter at the START of a line: Chromium inserts the new line ABOVE and keeps the caret on the old one.
// Handling only the caret's li would leave the line above as a plain bullet.
check(
  'Enter at the start of a line: the new line ABOVE becomes a task as well',
  /var lineAbove = listItem\.previousElementSibling/.test(handler) && /addCheckbox\(lineAbove\)/.test(handler),
);
check(
  'textarea edits go through execCommand first so undo works',
  /document\.execCommand\('insertText', false, edit\.text\)/.test(handler),
);
check(
  'the fallback path still fires an input event',
  /dispatchEvent\(new Event\('input', \{ bubbles: true \}\)\)/.test(handler),
);
// The checkbox button and Enter use ONE li lookup, not two copies that drift apart.
check(
  'the checkbox button and Enter share one li lookup',
  /function liAtCaret\(richPane\)/.test(editorSource) && !/function liHienTai\(/.test(editorSource),
);
check('the em dash character is NOT used', !editorSource.includes('\u2014'));

console.log(failed.length ? '\nFAIL: ' + failed.length : '\nAll green');
process.exit(failed.length ? 1 : 0);
