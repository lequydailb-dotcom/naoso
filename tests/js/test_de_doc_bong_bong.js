/* A Naota chat bubble has to be easy to read, not a place to cram text.

       node tests/js/test_de_doc_bong_bong.js

   Reported on a long answer: the user wanted Naota's replies laid out more readably, with
   more line breaks, because they were hard to read.

   Three things together built that wall of text, and fixing only some of them still leaves
   it tiring:
     1. tight line spacing for a long block of prose;
     2. the gap between two PARAGRAPHS was about the same as between two LINES of one
        paragraph, so the eye could not tell where a paragraph ends;
     3. no cap on LINE LENGTH. On a wide screen a line ran past 100 characters, and at the end
        of each one the eye had to hunt for the start of the next. People feel this as
        fatigue without naming it, which makes it the easiest thing to undo by accident.

   The checks pin these values by how they RELATE, not by exact numbers: a new font size or a
   few pixels of tuning stays green. It only goes red when the relationship breaks
   (paragraphs run together, long lines return, line spacing drops back to tight). */
const fs = require('fs');
const path = require('path');

const styleCss = fs.readFileSync(path.join(__dirname, '../../dashboard/style.css'), 'utf8');

const failedNames = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failedNames.push(label);
}

const escapeForRegex = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

// Body of the rule whose selector is exactly `selector`. Anchoring on a preceding `}` or line
// start keeps ".x .y" and ".x:hover" rules from matching.
function ruleBody(selector) {
  const pattern = new RegExp('(^|\\})\\s*' + escapeForRegex(selector) + '\\s*\\{([^}]*)\\}', 'm');
  const found = styleCss.match(pattern);
  return found ? found[2] : '';
}

// First numeric value of `property` inside that rule, or NaN when it is not set.
function numericValue(selector, property) {
  const found = ruleBody(selector).match(new RegExp(property + '\\s*:\\s*([\\d.]+)'));
  return found ? parseFloat(found[1]) : NaN;
}

const BUBBLE = '.msg-naota .bubble';

// 1. Line spacing. Vietnamese stacks diacritics, so prose needs more room than the default.
const lineHeight = numericValue(BUBBLE, 'line-height');
check('bong bóng Naota có khai báo line-height', !isNaN(lineHeight));
check('line-height đủ thoáng cho văn dài (từ 1.7 trở lên)', lineHeight >= 1.7);

// 2. Paragraphs must stand apart.
const fontSize = numericValue(BUBBLE, 'font-size');
const paragraphMargin = numericValue(BUBBLE + ' p', 'margin');
check('có khai báo khoảng cách giữa các đoạn', !isNaN(paragraphMargin));
// The (collapsed) margin between paragraphs has to exceed the white space between two lines
// of one paragraph, i.e. the leading (line-height - 1) * font size. Otherwise it is one block.
const lineLeading = (lineHeight - 1) * fontSize;
check(
  'khoảng cách giữa đoạn lớn hơn khoảng cách giữa dòng, mắt tách được đoạn',
  paragraphMargin > lineLeading,
);
check(
  'đoạn đầu và đoạn cuối không có lề thừa trong bong bóng',
  /margin-top:\s*0/.test(ruleBody('.msg-naota .bubble p:first-child')) &&
    /margin-bottom:\s*0/.test(ruleBody('.msg-naota .bubble p:last-child')),
);

// 3. Cap on line length.
const lineCap = ruleBody(BUBBLE).match(/max-width:\s*(\d+)ch/);
check("bong bóng giới hạn độ dài dòng bằng đơn vị 'ch' (theo chữ, không theo pixel)", !!lineCap);
if (lineCap) {
  const capInCh = parseInt(lineCap[1], 10);
  // Replies should use the empty space on the right, so the cap was raised from 72ch to
  // 100ch. 100ch is roughly 120 letters of Vietnamese prose, where reading starts to tire.
  check('giới hạn nằm trong vùng dễ đọc (60 tới 100 ch)', capInCh >= 60 && capInCh <= 100);
}
// The cap sits on the BUBBLE, not on each paragraph: capping paragraphs would leave the bubble
// background at full width with an empty strip on the right that looks like a layout bug.
check(
  'khối mã vẫn cuộn ngang nên giới hạn không ép mã',
  /\.code-block[^{]*\{[^}]*overflow-x:\s*auto/.test(styleCss) ||
    /overflow-x:\s*auto[^}]*white-space:\s*pre/.test(styleCss),
);

// 4. Lists and quotes need room too.
const listItemMargin = numericValue(BUBBLE + ' li', 'margin');
check('các mục danh sách có khoảng cách', !isNaN(listItemMargin) && listItemMargin >= 4);
const listMargin = numericValue(BUBBLE + ' ul', 'margin');
check('danh sách tách khỏi đoạn văn xung quanh', !isNaN(listMargin) && listMargin >= 8);
// A NESTED list belongs to its parent item, so it is tighter; spacing it like a paragraph
// breaks the reading flow. The rule is declared for a selector group (ul ul, ul ol, ol ol,
// ol ul), so the whole group has to be matched.
const nestedListRule =
  (styleCss.match(/\.msg-naota \.bubble ul ul,[\s\S]*?\{([^}]*)\}/) || [])[1] || '';
const nestedListMargin = parseFloat((nestedListRule.match(/margin:\s*([\d.]+)/) || [])[1]);
check(
  'danh sách lồng sát hơn danh sách ngoài',
  !isNaN(nestedListMargin) && nestedListMargin < listMargin,
);
const quoteMargin = numericValue(BUBBLE + ' blockquote', 'margin');
check(
  'trích dẫn tách khỏi phần văn quanh nó',
  !isNaN(quoteMargin) && quoteMargin >= paragraphMargin,
);

// 5. Headings: more space ABOVE than BELOW, since a heading belongs to the paragraph after it.
const headingRule =
  ruleBody(
    '.msg-naota .bubble h1, .msg-naota .bubble h2,\n.msg-naota .bubble h4, .msg-naota .bubble h5, .msg-naota .bubble h6',
  ) ||
  (styleCss.match(/\.msg-naota \.bubble h1,[\s\S]*?\{([^}]*)\}/) || [])[1] ||
  '';
const headingMargins = headingRule.match(/margin:\s*(\d+)px\s+0\s+(\d+)px/);
check('tiêu đề có lề trên và lề dưới riêng', !!headingMargins);
if (headingMargins) {
  const [, marginAbove, marginBelow] = headingMargins;
  check(
    'tiêu đề gần đoạn phía sau hơn đoạn phía trước',
    parseInt(marginAbove, 10) > parseInt(marginBelow, 10),
  );
}
check(
  'tiêu đề nằm đầu bong bóng thì không có lề trên',
  /h1:first-child|h3:first-child/.test(styleCss) && /margin-top:\s*0/.test(styleCss),
);

if (failedNames.length) {
  console.log('\nFAIL - test_de_doc_bong_bong: ' + failedNames.length + ' lỗi');
  process.exit(1);
}
console.log('\nOK - test_de_doc_bong_bong: mọi mục đều qua');
