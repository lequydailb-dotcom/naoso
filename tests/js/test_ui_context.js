/*
 * The [NGỮ CẢNH GIAO DIỆN: ...] block (dashboard/ui-context.js) and stripping it from bubbles.
 *
 *   node tests/js/test_ui_context.js
 *
 * From section 5 of the Voice V1 spec. The block is empty when there is nothing to say, the chat
 * and home pages do not count, a selection is cut at 600 characters, square brackets in the data
 * cannot break the block's edges, and app.js strips the block the same way it strips FILE ĐANG
 * MỞ. Forgetting that would start every user bubble with machine text.
 */
const fs = require('fs');
const path = require('path');
const uiContext = require('../../dashboard/ui-context.js');

const ROOT = path.join(__dirname, '..', '..');
const appSource = fs.readFileSync(path.join(ROOT, 'dashboard', 'app.js'), 'utf8');
const sessionsPy = fs.readFileSync(path.join(ROOT, 'server', 'sessions.py'), 'utf8');

const failures = [];
function check(label, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}`);
  if (!passed) failures.push(label);
}

const block = (fields) => uiContext.build(fields);
const wrapped = (inner) => `[NGỮ CẢNH GIAO DIỆN: ${inner}]`;

// Nothing worth saying gives an empty string.
check('no fields -> empty', block({}) === '');
check('chat page -> empty', block({ page: 'chat' }) === '');
check('home page -> empty', block({ page: 'home' }) === '');

// Each field on its own.
check('kanban page -> trang=', block({ page: 'kanban' }) === wrapped('trang=kanban'));
const withSelection = block({ page: 'files', selection: 'Doanh thu tháng 9 tăng 12%' });
check('a selection gives chọn=', withSelection.indexOf('chọn="Doanh thu tháng 9 tăng 12%"') > 0);
const longSelection = block({ selection: 'x'.repeat(700) });
check('a selection is cut at 600', longSelection.length < 640 && longSelection.indexOf('…') > 0);
const awkwardSelection = block({ selection: 'a [b] c\nd' });
check(
  'square brackets and newlines are replaced',
  awkwardSelection.indexOf('[b]') < 0 &&
    awkwardSelection.indexOf('\n') < 0 &&
    /^\[NGỮ CẢNH GIAO DIỆN: .*\]$/.test(awkwardSelection),
);
check(
  'an interruption gives ngắt_lời=',
  block({ interruptedAt: 'Doanh thu tháng này' }) === wrapped('ngắt_lời="Doanh thu tháng này"'),
);
check(
  'three parts are joined with semicolons',
  block({ page: 'kanban', selection: 'abc', interruptedAt: 'xyz' }) ===
    wrapped('trang=kanban; chọn="abc"; ngắt_lời="xyz"'),
);

// V3: the voice channel.
check('V3: voice -> kênh=giọng', block({ voice: true }) === wrapped('kênh=giọng'));
check('V3: voice false adds nothing', block({ voice: false }) === '');
check(
  'V3: kênh=giọng comes last, after ngắt_lời',
  block({ page: 'kanban', voice: true }) === wrapped('trang=kanban; kênh=giọng'),
);

// The consumers of the block.
check(
  'app.js strips the block from bubbles (CONTEXT_BLOCKS)',
  /CONTEXT_BLOCKS = \[[^\]]*'\[NGỮ CẢNH GIAO DIỆN:'/.test(appSource),
);
check(
  'app.js adds the block before sending, via NaotaUiContext.build',
  /NaotaUiContext\.build\(/.test(appSource),
);
check('sessions.py strips the block from titles', /_KHOI_NGU_CANH_UI/.test(sessionsPy));

if (failures.length) {
  console.log('\nFAIL:', failures.length, failures);
  process.exit(1);
}
console.log('\nOK - ui-context');
