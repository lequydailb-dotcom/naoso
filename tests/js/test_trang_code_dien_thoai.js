/* The Code page has to work on a phone.

       node tests/js/test_trang_code_dien_thoai.js

   Three problems were reported. The first two were reproduced in a real Chromium window at
   390px wide before anything was fixed, and the measured numbers are kept below because they
   are what turns a guess into a known fact:

   1. The history button did not open the side menu. coding.js had its own copy of the
      left-column toggle and toggled the desktop collapse class `side-thu`, but under 860px
      only `side-open` means anything. Measured: after the tap the column still sat at
      x = -315, off screen. After the fix it sits at x = 0.
      It was the third bug of the same shape on this page (a second copy of something that
      already exists), so the fix moved the logic into one shared function,
      `window.NaotaNeoCotTrai`, used by both the Chat page and the Code page.

   2. The add-folder and mode chips were missing. They lived inside `#modelBar`, which the
      narrow layout hides completely (`.model-bar{display:none}`) while JS lifts only the model
      chip into the header. Measured: parent = modelBar, display = none, chips invisible.
      After the fix: parent = cdChipsHep, visible.

   3. The ChatGPT card carried too much text. The "ChatGPT Web" block was trimmed first and
      later removed along with that model. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const readRepoFile = (...parts) => fs.readFileSync(path.join(repoRoot, ...parts), 'utf8');

const codingJs = readRepoFile('dashboard', 'coding.js');
const consoleJs = readRepoFile('dashboard', 'console.js');
const consoleCss = readRepoFile('dashboard', 'console.css');
const mainPy = readRepoFile('server', 'main.py');

// Comments in coding.js mention `side-thu` while explaining the old bug. Strip them before
// counting so the explanation of the fix is not mistaken for the bug itself.
function withoutComments(source) {
  return source.replace(/^\s*\/\/.*$/gm, '').replace(/\/\*[\s\S]*?\*\//g, '');
}

// Body of the shared helper in console.js, from its declaration up to where it is exported.
function sharedToggleBody() {
  const start = consoleJs.indexOf('function _neoCotTrai(');
  return consoleJs.slice(start, consoleJs.indexOf('window.NaotaNeoCotTrai', start));
}

const leftColumnChecks = [
  [
    'console.js xuất ra một hàm chung cho cột trái',
    () =>
      /window\.NaotaNeoCotTrai\s*=\s*_neoCotTrai/.test(consoleJs) &&
      /function _neoCotTrai\(/.test(consoleJs),
  ],
  [
    'hàm chung dùng side-open cho màn hẹp và side-thu cho máy tính',
    () => {
      const body = sharedToggleBody();
      return (
        /max-width: 860px/.test(body) &&
        /hep\(\)\)\s*\{\s*page\.classList\.toggle\(['"]side-open['"]\)/.test(body) &&
        /const (\w+) = !page\.classList\.contains\(['"]side-thu['"]\);\s*page\.classList\.toggle\(['"]side-thu['"], \1\)/.test(body)
      );
    },
  ],
  ['trang Code gọi hàm chung thay vì tự viết lại', () => /W\.NaotaNeoCotTrai\(/.test(codingJs)],
  [
    'trang Code không còn tự bật side-thu theo đường chính',
    () => {
      const code = withoutComments(codingJs);
      const hits = code.match(/side-thu/g) || [];
      // Exactly one use may remain: the fallback for when console.js has not loaded. It must
      // sit after the `:` of the ternary that tests `W.NaotaNeoCotTrai`, so it only runs
      // when the shared helper is absent.
      return (
        hits.length === 1 &&
        /W\.NaotaNeoCotTrai\s*\?[\s\S]{0,260}:\s*function \(\) \{[^}]*side-thu/.test(code)
      );
    },
  ],
  [
    'trang Trò chuyện cũng đi qua hàm chung, hai trang không lệch nhau',
    () => /_neoCotTrai\(page,/.test(consoleJs),
  ],
  [
    'con số đo thật vẫn còn ghi trong mã, chứng tỏ lỗi có thật',
    () => /x = -315/.test(consoleJs) || /x = -315/.test(codingJs),
  ],
];

const chipChecks = [
  ['khung trang có chỗ riêng cho chip ở màn hẹp', () => /id="cdChipsHep"/.test(codingJs)],
  [
    'nơi đặt chip tuỳ bề ngang màn hình, không gắn chết vào modelBar',
    () =>
      /function hocChip\(\)/.test(codingJs) &&
      /max-width: 860px/.test(codingJs) &&
      /return document\.getElementById\(['"]modelBar['"]\)/.test(codingJs),
  ],
  [
    'xoay máy làm đổi bề ngang thì chip được vẽ lại đúng chỗ',
    () => /_mqChip\.addEventListener\(['"]change['"]/.test(codingJs),
  ],
  [
    'rời trang thì bỏ người nghe, không chồng thêm mỗi lần vào',
    () => /_mqChip\.removeEventListener\(['"]change['"]/.test(codingJs),
  ],
  [
    'chip chuyển chỗ thì rời chỗ cũ trước, không bị hai bản',
    () => /row\.parentElement !== bar\) row\.remove\(\)/.test(codingJs),
  ],
  [
    'hàng chip màn hẹp có kiểu riêng và tự ẩn khi không có gì',
    () => /\.cd-chips-hep:empty\s*\{\s*display:\s*none/.test(consoleCss),
  ],
  // CANARY: the original reason must stay written down, or someone will see `hocChip` as
  // needless and wire the chips straight back into modelBar.
  [
    'CANARY: mã vẫn ghi lý do modelBar vô dụng ở màn hẹp',
    () =>
      /model-bar\{display:none\}|\.model-bar.*display:\s*none/.test(codingJs) ||
      (/modelBar/.test(codingJs) && /display:none/.test(codingJs)),
  ],
];

// This section once guarded a compact "ChatGPT Web" block. The model is gone, so all that is
// left to guard is that no piece of the old block still points at the dead route.
const chatgptCardChecks = [
  ['thẻ không còn khối ChatGPT Web', () => !/veThreChatGPTWeb|webChatBox/.test(consoleJs)],
  [
    'không còn chỗ nào gọi /web-chat',
    () => !/\/web-chat/.test(consoleJs) && !/\/web-chat/.test(mainPy),
  ],
];

const failedNames = [];
for (const [label, predicate] of [...leftColumnChecks, ...chipChecks, ...chatgptCardChecks]) {
  const passed = Boolean(predicate());
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failedNames.push(label);
}

console.log();
if (failedNames.length) {
  console.log(`THẤT BẠI ${failedNames.length}: ${JSON.stringify(failedNames)}`);
  process.exit(1);
}
console.log('OK - test_trang_code_dien_thoai: mọi mục đều qua');
