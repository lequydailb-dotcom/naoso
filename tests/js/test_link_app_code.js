/* Đường dẫn tới mã của chính app Naota không được vẽ thành link file trong Brain.
   Run: node tests/js/test_link_app_code.js

   Bối cảnh: bản Docker đặt Naota ở /app còn các bộ não ở /brains. Khi AI đọc mã nguồn app rồi trích
   lại kiểu `/app/server/engine.py:3126`, khung chat từng biến nó thành link Brain
   (data-vault-path="app/server/engine.py", chú thích "Open to edit"). Bấm vào thì Brain báo không
   thấy file, còn link markdown tới /app/... mở tab mới ra trang 404.

   Bây giờ: những đường dẫn đó hiện thành code kèm ghi chú "mã app Naota, nằm ngoài Brain", bấm không
   đi đâu cả. Đường dẫn đầy đủ nằm ngoài bộ não mà trang này không mở được (VPS, tên miền, Docker)
   cũng chỉ là code thường. Link trỏ vào bộ não vẫn chạy như cũ, và trình sửa ghi chú giữ nguyên link
   markdown để lưu ghi chú không làm đổi chữ. */
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const dashboardFile = (...parts) => path.join(repoRoot, 'dashboard', ...parts);

// Bộ não mặc định "brain" ứng với thư mục "Brain Default" trên đĩa.
global.currentBrainPath = () => 'brain';
const { mdToHtml } = require(dashboardFile('chat-render.js'));
const viStrings = require(dashboardFile('i18n', 'vi.json'));
const enStrings = require(dashboardFile('i18n', 'en.json'));

const failedLabels = [];
function check(label, passed, detail) {
  const suffix = passed || detail == null ? '' : '  [' + String(detail).slice(0, 300) + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failedLabels.push(label);
}

function linkedVaultPath(html) {
  const found = /data-vault-path="([^"]*)"/.exec(html);
  return found ? found[1] : null;
}

const appCodeNote = viStrings['crender.app_code'];

// Một đoạn được coi là mã app khi: không có link Brain, không có thẻ <a>, mang lớp nt-appcode,
// hiện đúng đường dẫn và ghi chú nằm trong title.
function renderAsAppCode(markdown, visibleText) {
  const html = mdToHtml(markdown);
  const looksRight =
    linkedVaultPath(html) === null &&
    !/<a\b/.test(html) &&
    /class="nt-appcode"/.test(html) &&
    html.includes('>' + visibleText + '</code>') &&
    !!appCodeNote &&
    html.includes('title="' + appCodeNote);
  return { looksRight, html };
}

check(
  'both vi and en carry the crender.app_code string',
  !!viStrings['crender.app_code'] && !!enStrings['crender.app_code'],
);

// Phần 1: các dạng AI hay viết khi trích mã app. extra (nếu có) là điều kiện thêm trên html.
const appCodeCases = [
  {
    label: 'inline path with a line number renders as app code',
    markdown: '`/app/server/engine.py:3126`',
    visible: '/app/server/engine.py:3126',
  },
  {
    label: 'CANARY: plain inline /app/server/engine.py gets no Brain link',
    markdown: '`/app/server/engine.py`',
    visible: '/app/server/engine.py',
  },
  {
    label: 'inline file:///app/... gets no Brain link',
    markdown: '`file:///app/server/engine.py`',
    visible: 'file:///app/server/engine.py',
  },
  {
    label: 'markdown link into /app/... shows the path, no tab to a 404',
    markdown: '[engine.py:3126](/app/server/engine.py:3126)',
    visible: '/app/server/engine.py:3126',
    extra: (html) => html.includes('engine.py:3126 <code'),
  },
  {
    label: 'file:///app/... link ending in #L keeps the line and is no Brain link',
    markdown: '[engine.py](file:///app/server/engine.py#L3126)',
    visible: '/app/server/engine.py#L3126',
  },
  {
    label: 'link text equal to the path is printed only once',
    markdown: '[/app/server/engine.py](/app/server/engine.py)',
    visible: '/app/server/engine.py',
    extra: (html) => html.split('/app/server/engine.py').length === 3,
  },
];
for (const { label, markdown, visible, extra } of appCodeCases) {
  const { looksRight, html } = renderAsAppCode(markdown, visible);
  check(label, extra ? looksRight && extra(html) : looksRight, html);
}

const escapedHtml = mdToHtml('[x](file:///app/a%26b%22.py)');
check(
  'decoded path is HTML-escaped in both tooltip and text',
  /nt-appcode/.test(escapedHtml) &&
    escapedHtml.includes('/app/a&amp;b&quot;.py') &&
    !escapedHtml.includes('a&b"'),
  escapedHtml,
);

// Phần 2: chạy trong Node nên không có `location`, tức là không phải máy của chủ. Đường dẫn đầy
// đủ ngoài bộ não khi đó không mở được, phải ở dạng code thường.
const outsideInline = mdToHtml('`/home/u/shop-app/server/engine.py`');
check(
  'not on the owner machine: inline full path outside the brain is plain code',
  outsideInline.includes('<code>/home/u/shop-app/server/engine.py</code>') &&
    linkedVaultPath(outsideInline) === null &&
    !/<a\b/.test(outsideInline),
  outsideInline,
);
const outsideFileLink = mdToHtml('[engine.py](file:///home/u/shop-app/server/engine.py)');
check(
  'not on the owner machine: file:// link outside the brain is no Brain link',
  linkedVaultPath(outsideFileLink) === null &&
    !/<a\b/.test(outsideFileLink) &&
    outsideFileLink.includes('<code>/home/u/shop-app/server/engine.py</code>'),
  outsideFileLink,
);

// Phần 3: link vào bộ não phải giữ nguyên hành vi cũ.
const brainLinkCases = [
  [
    'relative app/... still counts as a Brain path (a brain may own such a folder)',
    '[x](app/server/engine.py)',
    'app/server/engine.py',
  ],
  [
    '/brains/<brain>/... still opens the file in the Brain',
    '[x](/brains/Brain%20Default/wiki/a.md)',
    'wiki/a.md',
  ],
  [
    'file:///brains/<brain>/... still opens the file in the Brain',
    '[x](file:///brains/Brain%20Default/wiki/a.md)',
    'wiki/a.md',
  ],
  [
    'full path that lands inside the brain still opens the Brain file',
    '`/home/u/brains/Brain Default/wiki/a.md`',
    'wiki/a.md',
  ],
  ['inline vault path is still linked', '`Naota/loops/x.md`', 'Naota/loops/x.md'],
];
for (const [label, markdown, expectedPath] of brainLinkCases) {
  check(label, linkedVaultPath(mdToHtml(markdown)) === expectedPath);
}

// Phần 4: trong trình sửa ghi chú link phải còn là link, để turndown ghi ngược ra y như cũ.
const editorOptions = { trinhSua: true };
const editorCases = [
  [
    'note editor keeps a /app/... link as a link',
    '[engine.py](/app/server/engine.py)',
    /<a href="\/app\/server\/engine\.py"/,
  ],
  [
    'note editor keeps a full-path link as a link',
    '[x](/Users/a/Documents/x.html)',
    /<a href="\/Users\/a\/Documents\/x\.html"/,
  ],
];
for (const [label, markdown, anchorPattern] of editorCases) {
  const html = mdToHtml(markdown, null, editorOptions);
  check(label, anchorPattern.test(html), html);
}

if (failedLabels.length) {
  console.log('\nFAIL - ' + failedLabels.length + ' check(s)');
  process.exit(1);
}
console.log('\nOK - test_link_app_code: all pass');
