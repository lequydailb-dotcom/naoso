/* Two things that break on a PHONE while the desktop looks fine.

       node tests/js/test_nhat_ky_va_thu_muc_mobile.js

   They are unrelated:

   1. The "Thư mục" tab on the Chat page showed a blank area: no error, no message. The tab
      does not build its own tree; it BORROWS the main screen's .hud-left node, and
      console.css hides .hud-left entirely on phones. The hiding rule travelled with the node.
      That is the price of borrowing a node: every CSS rule attached to it comes along.

   2. The changelog page printed raw "**Bấm vào link...**", asterisks and backticks around
      every file name included. CHANGELOG.md is markdown, but the page printed it through
      esc(). On a narrow screen there were more symbols than words. */
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const readDashboard = (name) => fs.readFileSync(path.join(dashboardDir, name), 'utf8');
const styleCss = readDashboard('style.css');
const consoleCss = readDashboard('console.css');
const consoleJs = readDashboard('console.js');

const failedNames = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failedNames.push(label);
}

// Same escaping as the page's own esc(), so the extracted function runs as it does there.
function escapeHtml(value) {
  return String(value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

// ---- 1. The folder tab must show up on a phone ----

// The bug only exists because console.css hides .hud-left on narrow screens. If that rule is
// ever removed the checks below stop meaning anything, so guard the premise as well.
check(
  'điều kiện gốc: console.css vẫn ẩn .hud-left ở màn hẹp',
  /\.hud-left \{ display: none;/.test(consoleCss),
);

const borrowedPaneRule = /\.cside-pane > \.hud-left \{([^}]*)\}/.exec(styleCss);
check('tìm ra luật cho panel Vault khi node bị mượn', !!borrowedPaneRule);
check(
  'CANARY: node mượn được bật hiện lại, không thì cả tab trắng trơn',
  !!borrowedPaneRule && /display:\s*flex/.test(borrowedPaneRule[1]),
);
// Two classes beat the single-class rule inside the media query, with no !important needed.
// Drop it to one class and the hiding rule wins again: a blank tab, and the code looks fine.
check(
  'CANARY: bộ chọn dùng hai lớp để thắng luật một lớp trong media query',
  /\.cside-pane > \.hud-left/.test(styleCss),
);
// An inactive pane must still be display:none, or the folder tree drops under the chat list.
check('pane không được chọn vẫn bị ẩn', /\.cside-pane \{ display: none;/.test(styleCss));

// ---- 2. The changelog must render markdown, not raw symbols ----

// Pull the real function out of console.js and run it: what matters is its OUTPUT, not how
// its source happens to read.
const inlineSource = /function _clInline\(\w+\) \{[\s\S]*?\n\t\}/.exec(consoleJs);
check('tách được hàm dựng một dòng nhật ký', !!inlineSource);
const renderInline = inlineSource
  ? new Function('esc', 'return (' + inlineSource[0] + ')')(escapeHtml)
  : null;

if (renderInline) {
  const expectedOutputs = [
    [
      'CANARY: **đậm** thành thẻ strong, không còn dấu sao',
      '**Bấm vào link** thì mở',
      '<strong>Bấm vào link</strong> thì mở',
    ],
    [
      'CANARY: `mã` thành thẻ code, không còn dấu huyền',
      'ghi `LLM%20Wiki.md` vào',
      'ghi <code>LLM%20Wiki.md</code> vào',
    ],
    // An asterisk INSIDE inline code is a real asterisk, not a bold marker.
    ['dấu sao bên trong đoạn mã được giữ nguyên', '`a ** b`', '<code>a ** b</code>'],
    // esc() runs BEFORE any tag is built, so nothing can inject HTML into the page, even if
    // CHANGELOG.md is edited carelessly.
    [
      'CANARY: HTML trong nhật ký bị vô hiệu',
      '<script>x</script> **đậm**',
      '&lt;script&gt;x&lt;/script&gt; <strong>đậm</strong>',
    ],
    [
      'dòng không có ký hiệu gì thì để nguyên',
      'chỉ là một câu bình thường',
      'chỉ là một câu bình thường',
    ],
  ];
  for (const [label, input, expected] of expectedOutputs) {
    check(label, renderInline(input) === expected);
  }
  check(
    'chuỗi rỗng hay null không làm vỡ hàm',
    renderInline(null) === '' && renderInline('') === '',
  );
}

// Both places that print changelog lines must go through this function: the changelog page
// AND the "Bản mới có gì" block in the update card. Whichever one is missed still shows symbols.
check(
  'CANARY: trang Nhật ký đi qua hàm dựng',
  /\((\w+)\.items \|\| \[\]\)\.map\(\(?(\w+)\)? => `<li>\$\{_clInline\(\2\)\}<\/li>`\)/.test(consoleJs),
);
check(
  "CANARY: khối 'Bản mới có gì' cũng đi qua hàm dựng",
  /\$\{(\w+)\.map\(\(?(\w+)\)? => `<li>\$\{_clInline\(\2\)\}<\/li>`\)/.test(consoleJs),
);
check(
  'không còn chỗ nào in dòng nhật ký bằng esc trơn',
  !/<li>\$\{esc\(\w+\)\}<\/li>/.test(consoleJs),
);

// Long paths inside code must be able to wrap: a reading page that scrolls sideways is
// broken on a phone.
check('đoạn mã dài được ngắt dòng', /\.cl-sec li code[^}]*overflow-wrap:anywhere/.test(consoleJs));

console.log('');
if (failedNames.length) {
  console.log('THẤT BẠI ' + failedNames.length + ': ' + failedNames.join(', '));
  process.exit(1);
}
console.log('OK - test_nhat_ky_va_thu_muc_mobile: mọi mục đều qua');
