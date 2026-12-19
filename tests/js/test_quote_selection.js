/*
 * Quoting a message while part of it is selected quotes only that part, in the main chat and in
 * the Team chat alike (one helper: NaotaActs.selectedIn in chat-acts.js).
 *
 *   node tests/js/test_quote_selection.js
 */
'use strict';
const fs = require('fs');
const path = require('path');

const DASHBOARD = path.join(__dirname, '..', '..', 'dashboard');
const { selectedIn } = require(path.join(DASHBOARD, 'chat-acts.js'));
const appSource = fs.readFileSync(path.join(DASHBOARD, 'app.js'), 'utf8');
const teamsSource = fs.readFileSync(path.join(DASHBOARD, 'teams.js'), 'utf8');

let failureCount = 0;
function check(label, passed, detail) {
  const note = passed || !detail ? '' : `  ${detail}`;
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}${note}`);
  if (!passed) failureCount++;
}

// A message element that contains one text node, plus a node from some other message.
const nodeInMessage = { id: 'in' };
const nodeElsewhere = { id: 'out' };
const message = { contains: (node) => node === nodeInMessage || node === message };

// A fake window whose current selection covers `text` under `anchor`.
function windowSelecting(text, anchor, collapsed = false) {
  const selection = {
    isCollapsed: collapsed,
    rangeCount: 1,
    toString: () => text,
    getRangeAt: () => ({ commonAncestorContainer: anchor }),
  };
  return { getSelection: () => selection };
}

check(
  'a selection inside the message gives its text, trimmed',
  selectedIn(message, windowSelecting('  ý hai \n', nodeInMessage)) === 'ý hai',
);
check(
  'a selection in another message gives nothing',
  selectedIn(message, windowSelecting('other', nodeElsewhere)) === '',
);
check(
  'a bare caret (collapsed selection) gives nothing',
  selectedIn(message, windowSelecting('x', nodeInMessage, true)) === '',
);
const noRanges = {
  getSelection: () => ({ isCollapsed: false, rangeCount: 0, toString: () => 'x' }),
};
check('a selection with no ranges gives nothing', selectedIn(message, noRanges) === '');
check(
  'no selection API at all gives nothing and does not throw',
  selectedIn(message, {}) === '' && selectedIn(message, { getSelection: () => null }) === '',
);
check(
  'no message element gives nothing',
  selectedIn(null, windowSelecting('x', nodeInMessage)) === '',
);

// Both chats are wired to the helper.
check(
  'the main chat quote calls the shared helper',
  /const selected = window\.NaotaActs\.selectedIn\(msgNode\);/.test(appSource) &&
    !/sel\.getRangeAt\(0\)\.commonAncestorContainer/.test(appSource) &&
    !/selection\.getRangeAt\(0\)\.commonAncestorContainer/.test(appSource),
);
const startReplyAt = teamsSource.indexOf('function beginReply');
check(
  'a Team reply reads the selection before the messages are redrawn',
  /state\.replyTo = replyTo\(msg, acts && acts\.selectedIn && node \? acts\.selectedIn\(node\) : ''\);/.test(
    teamsSource,
  ) &&
    teamsSource.indexOf('acts.selectedIn(node)') <
      teamsSource.indexOf('renderMessages(false);', startReplyAt),
);
check(
  'the Team quote and reply bar use the selected part when there is one',
  /preview: piece \? shortPiece\(160\) : plainPreview\(msg\.content, 160\)/.test(teamsSource) &&
    /quote: whoVal \+ ': ' \+ \(piece \|\| plainPreview\(msg\.content, 280\)\)/.test(teamsSource),
);

if (failureCount) {
  console.log(`\nFAIL - test_quote_selection: ${failureCount}`);
  process.exit(1);
}
console.log('\nOK - test_quote_selection');
