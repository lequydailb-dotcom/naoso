/* Unit test for the NAOTA_ASK block parser in dashboard/chat-ask.js.

       node tests/js/test_chat_ask.js

   extract() is a pure function, so no browser is needed. One last case draws a chip through
   render() against a tiny fake document. */
const { extract, render } = require('../../dashboard/chat-ask.js');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// Wraps a JSON payload in the HTML comment the model emits at the end of an answer.
function askComment(payload) {
  return '<!-- NAOTA_ASK: ' + payload + ' -->';
}

// A one-question block whose single option carries the given label.
function singleOption(label) {
  return askComment('{"question":"Chon?","options":[{"label":"' + label + '"}]}');
}

function firstLabel(parsed) {
  return parsed.ask.options[0].label;
}

// A well-formed block: the visible text loses the comment and every field is read back.
const validReply =
  'Doanh thu hom nay 250k.\n\n' +
  askComment(
    '{"question":"Xem ky nao?","header":"Ky","options":[{"label":"Tuan nay","desc":"7 ngay"},{"label":"Thang nay","desc":"Tu mung 1"}]}',
  );
let parsed = extract(validReply);
check('valid block: comment removed from the text', parsed.clean === 'Doanh thu hom nay 250k.');
check('valid block: question read', parsed.ask && parsed.ask.question === 'Xem ky nao?');
check('valid block: header read', parsed.ask && parsed.ask.header === 'Ky');
check(
  'valid block: both options read',
  parsed.ask &&
    parsed.ask.options.length === 2 &&
    parsed.ask.options[0].label === 'Tuan nay' &&
    parsed.ask.options[1].desc === 'Tu mung 1',
);

// Plain answers pass through untouched.
const plainReply = 'Chi la cau tra loi binh thuong.';
parsed = extract(plainReply);
check('no block: ask is null', parsed.ask === null);
check('no block: text unchanged', parsed.clean === plainReply);

// Broken JSON must not swallow the answer, yet the junk comment still has to go.
parsed = extract('Cau tra loi that.\n\n' + askComment('{"question": broken json here'));
check('broken json: ask is null', parsed.ask === null);
check('broken json: answer kept', parsed.clean === 'Cau tra loi that.');
check('broken json: junk never reaches the screen', parsed.clean.indexOf('NAOTA_ASK') === -1);

// Six options are trimmed to the first four; a missing desc becomes an empty string.
const sixOptions = ['a', 'b', 'c', 'd', 'e', 'f'].map((name) => '{"label":"' + name + '"}');
parsed = extract(askComment('{"question":"Chon?","options":[' + sixOptions.join(',') + ']}'));
check('too many options: trimmed to 4', parsed.ask && parsed.ask.options.length === 4);
check(
  'too many options: the first four survive',
  parsed.ask && parsed.ask.options[3].label === 'd',
);
check('missing desc: becomes empty string', parsed.ask && parsed.ask.options[0].desc === '');

// No options, or no question, counts as no block at all.
parsed = extract('Text.\n' + askComment('{"question":"Chon?","options":[]}'));
check('empty options: ask is null', parsed.ask === null);
check('empty options: comment still removed', parsed.clean === 'Text.');
parsed = extract(askComment('{"options":[{"label":"a"}]}'));
check('missing question: ask is null', parsed.ask === null);

// The block may sit in the middle of the answer, not only at the end.
parsed = extract('Dau bai.\n' + singleOption('a') + '\nCuoi bai.');
check('mid-answer block: ask still read', parsed.ask && parsed.ask.question === 'Chon?');
check('mid-answer block: both halves rejoined', parsed.clean === 'Dau bai.\n\nCuoi bai.');

// A NAOTA_METRICS comment next to it belongs to another parser and must stay in place.
const metricsComment = '<!-- NAOTA_METRICS: [{"label":"Doanh thu","value":"250k"}] -->';
parsed = extract('Bao cao.\n' + metricsComment + '\n' + singleOption('a'));
check('with metrics: ask read', parsed.ask && parsed.ask.question === 'Chon?');
check('with metrics: metrics comment left alone', parsed.clean.indexOf('NAOTA_METRICS') !== -1);

parsed = extract(null);
check('null input: does not throw', parsed.ask === null && parsed.clean === '');

// Labels are capped at 40 characters inside extract() itself, so the chip shows exactly the
// text that gets sent. A past bug drew one string and sent another once a label passed 40.
const oversized = 'a'.repeat(300);
parsed = extract(singleOption(oversized));
check('long label: at most 40 characters', parsed.ask && firstLabel(parsed).length <= 40);
check(
  'long label: 39 characters plus the ellipsis',
  parsed.ask && firstLabel(parsed) === 'a'.repeat(39) + '…',
);
check(
  'long label: the full 300 characters are gone (sent text equals shown text)',
  parsed.ask && firstLabel(parsed) !== oversized,
);

// A short label is kept as is, with no ellipsis added.
const brief = 'Tuan nay';
parsed = extract(singleOption(brief));
check('short label: unchanged', parsed.ask && firstLabel(parsed) === brief);
check('short label: no ellipsis', parsed.ask && firstLabel(parsed).indexOf('…') === -1);

// Exactly 40 characters is still within the limit. cut() once compared with the wrong
// operator and trimmed a label that fit.
const atLimit = 'b'.repeat(40);
parsed = extract(singleOption(atLimit));
check('40-character label: unchanged', parsed.ask && firstLabel(parsed) === atLimit);
check('40-character label: no ellipsis', parsed.ask && firstLabel(parsed).indexOf('…') === -1);

// render() must put label and description in separate spans and escape the description.
const realDocument = global.document;
global.document = { createElement: () => ({}) };
const chipHost = { querySelector: () => null, appendChild: () => {} };
const chip = render(
  chipHost,
  { question: 'Chọn?', options: [{ label: 'Có', desc: 'Gửi ngay <script>' }] },
  true,
);
check(
  'chip draws label and description as two parts',
  chip.innerHTML.includes('<span class="nt-ask-chip-label">Có</span>') &&
    chip.innerHTML.includes('<span class="nt-ask-chip-desc">Gửi ngay &lt;script&gt;</span>'),
);
global.document = realDocument;

if (failed.length) {
  console.log('\nFAIL - ' + failed.length + ' check(s): ' + failed.join(', '));
  process.exit(1);
}
console.log('\nOK - test_chat_ask: everything passed');
