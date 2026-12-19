/*
 * Quoting an earlier answer in the chat (dashboard/chat-quote.js).
 *
 *   node tests/js/test_chat_quote.js
 *
 * Asking a follow-up about an answer far up the chat used to mean retyping it. The Quote button
 * puts that passage above the input, and the sent question starts with it as "> ..." lines.
 */
const quote = require('../../dashboard/chat-quote.js');

const failures = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : `  [${detail}]`;
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}${note}`);
  if (!passed) failures.push(label);
}

// The minimal HTML escaping the bubble renderer hands to utextHtml.
const ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;' };
const escapeHtml = (text) => String(text).replace(/[&<>]/g, (ch) => ESCAPES[ch]);

// 1. Formatting the quoted passage.
check(
  "every line starts with '> '",
  quote.dinhDang('dòng một\ndòng hai') === '> dòng một\n> dòng hai',
);
check('a blank line stays inside the quote block', quote.dinhDang('a\n\nb') === '> a\n>\n> b');
check('blank text quotes nothing', quote.dinhDang('   ') === '');
const longText = 'chữ '.repeat(800);
const longQuote = quote.dinhDang(longText);
check(
  'an overlong passage is cut and marked with …',
  longQuote.length < longText.length && longQuote.endsWith('…'),
  longQuote.length,
);
check('the cut stays within the limit', longQuote.length <= quote.TOI_DA + 10, longQuote.length);

// 2. Joining the quote and the question.
const joined = quote.ghep('Giá sỉ là 45k một chai.', 'Vậy lấy 100 chai thì sao?');
check(
  'the quote comes first, a blank line before the question',
  joined === '> Giá sỉ là 45k một chai.\n\nVậy lấy 100 chai thì sao?',
  JSON.stringify(joined),
);
check('with no quote the question is unchanged', quote.ghep('', 'hỏi') === 'hỏi');

// 3. Splitting it again to draw the bubble or reopen the conversation.
const split = quote.tach(joined);
check('the quote is recovered', split.quote === 'Giá sỉ là 45k một chai.', split.quote);
check(
  'the question is recovered',
  split.rest === 'Vậy lấy 100 chai thì sao?',
  JSON.stringify(split.rest),
);
const unquoted = quote.tach('chào');
check(
  'a message without a quote keeps all its text as rest',
  unquoted.quote === '' && unquoted.rest === 'chào',
);
const multiParagraph = quote.tach(quote.ghep('a\n\nb', 'hỏi'));
check(
  'a quote of several paragraphs comes back whole',
  multiParagraph.quote === 'a\n\nb' && multiParagraph.rest === 'hỏi',
  JSON.stringify(multiParagraph),
);

// 4. Bubble HTML: a quote block, and everything escaped.
const bubble = quote.utextHtml('> <b>trích</b>\n\ncâu <i>hỏi</i>', escapeHtml);
check(
  'the bubble opens with a uquote block',
  bubble.indexOf('<span class="uquote" role="button" tabindex="0"') === 0,
  bubble,
);
check(
  'the block is clickable: a translatable tooltip, and the quoted text inside it',
  bubble.indexOf('data-i18n-title="cact.quote_jump"') > 0 &&
    /<span class="uquote"[^>]*>&lt;b&gt;trích&lt;\/b&gt;<\/span>/.test(bubble),
  bubble,
);
check('CANARY: the quoted text is escaped', bubble.indexOf('&lt;b&gt;trích&lt;/b&gt;') > 0, bubble);
check('CANARY: the question is escaped', bubble.indexOf('câu &lt;i&gt;hỏi&lt;/i&gt;') > 0, bubble);
check(
  'a plain message is only escaped, no block added',
  quote.utextHtml('x < y', escapeHtml) === 'x &lt; y',
);

// 5. The one-line preview on the chip.
check('the preview collapses to one line', quote.xemTruoc('a\n\nb   c') === 'a b c');
const markdownPreview = quote.xemTruoc('Giá **45k**\n\n- Từ 100 chai: `5%`');
check(
  'the preview drops markdown marks',
  markdownPreview === 'Giá 45k Từ 100 chai: 5%',
  markdownPreview,
);
check('a long preview is cut', quote.xemTruoc('x'.repeat(200)).length === 90);

console.log();
if (failures.length) {
  console.log(`ĐỎ ${failures.length} mục: ${failures.join(', ')}`);
  process.exit(1);
}
console.log('Tất cả xanh.');
