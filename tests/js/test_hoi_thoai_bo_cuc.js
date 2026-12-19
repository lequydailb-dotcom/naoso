/* Bố cục trang Chatbot: phần đầu gọn, khung làm việc chiếm hết chiều cao màn hình.
   Run: node tests/js/test_hoi_thoai_bo_cuc.js

   Phản ánh của chủ: phía trên trống nhiều quá nên khung làm việc bị đẩy xuống, còn bốn thẻ số liệu
   đầu Hòm thư thì không cần (muốn thống kê thì làm tab riêng). Gốc lỗi: `.ht-body` đặt cao
   `calc(100vh - 300px)`, nhưng phần nằm trên nó (tiêu đề, phụ đề, tab, bốn thẻ, hàng lọc, dòng đếm)
   thật ra cao gần 390px, thế là cả trang phải cuộn.

   File này giữ chặt mấy chỗ dễ hỏng mà không ai để ý:
   - Lớp `cview-hoi-thoai` gắn trên #cview, phần tử này không bị clone như cviewBody. Vì thế lớp
     phải được bật hoặc tắt ở MỖI lần đổi trang; chỉ bật thì các trang sau mất đầu trang, tắt ở chỗ
     khác thì lần quay lại thiếu.
   - Không đặt chiều cao cứng nữa: vùng làm việc lấp chỗ bằng flex, không quay về
     `calc(100vh - N)`.
   - Đầu danh sách nằm trong cột danh sách nhưng NGOÀI ô cuộn `.ht-list`, vì JS viết đè nội dung ô
     đó mỗi lần vẽ lại; đặt bên trong là bị xoá.
   - Trên điện thoại, mở một hội thoại phải ẩn cả cột, không riêng danh sách.
   - Huy hiệu số trên tab vẫn còn và số liệu vẫn được tải (lọc nhanh cần), chỉ bỏ phần vẽ thẻ. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const readRepoFile = (relative) => fs.readFileSync(path.join(repoRoot, relative), 'utf8');
const conversationsJs = readRepoFile('dashboard/conversations.js');
const consoleJs = readRepoFile('dashboard/console.js');
const consoleCss = readRepoFile('dashboard/console.css');
const viDict = JSON.parse(readRepoFile('dashboard/i18n/vi.json'));
const enDict = JSON.parse(readRepoFile('dashboard/i18n/en.json'));

let failedLabels = [];
function check(label, passed, detail) {
  const suffix = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failedLabels.push(label);
}

const cssHas = (pattern) => pattern.test(consoleCss);
const jsHas = (pattern) => pattern.test(conversationsJs);

// Phần A: bốn thẻ số liệu đã gỡ, nhưng dữ liệu đằng sau vẫn được dùng.
check(
  'no .ht-stats box and no veStats function remain',
  !jsHas(/ht-stats/) && !jsHas(/function veStats/) && !jsHas(/veStats\(/),
);
check('stat-card CSS is gone', !cssHas(/\.ht-stats\b/) && !cssHas(/\.ht-stat\b/));
const removedStatKeys = ['ht.st_tong', 'ht.st_hom_nay', 'ht.st_chua_doc', 'ht.st_can_nguoi'];
check(
  'the four stat-card strings are dropped from vi and en',
  removedStatKeys.every((key) => !(key in viDict) && !(key in enDict)),
);
// Chatbot v5: số trên tab là số cuộc chat CẦN CHỦ (who_counts của server), không phải số chưa đọc.
check(
  "Conversations tab badge shows the 'Needs you' count",
  jsHas(
    /var needsWork =\s*tab === 'inbox' && _whoCounts\s*\? _whoCounts\.you_total != null\s*\? _whoCounts\.you_total\s*: _whoCounts\.you\s*: 0;/,
  ) && jsHas(/'<span class="ht-badge" title="'/),
);
check(
  'counts are still loaded (who_counts feeds quick filters and the badge)',
  jsHas(/_whoCounts = data\.who_counts/) && jsHas(/_stats = /),
);

// Phần B: tiêu đề nằm chung hàng với tab, đầu trang chung bị ẩn.
check(
  'title and tabs share one .ht-top row',
  jsHas(/<div class="ht-top">/) &&
    jsHas(/<div class="ht-title">/) &&
    conversationsJs.indexOf('class="ht-title"') < conversationsJs.indexOf('class="ht-tabs"'),
);
check(
  'title comes from the page dictionary (page.conversations.label)',
  jsHas(/window\.t\('page\.conversations\.label'\)/) &&
    viDict['page.conversations.label'] === 'Chatbot',
);
check(
  'shared page header is hidden on this page',
  cssHas(/\.cview\.cview-hoi-thoai \.cview-head \{ display: none; \}/),
);
const toggleCall = /\.classList\.toggle\(['"]cview-hoi-thoai['"]/;
const chatBranch = /if \((\w+) === ['"]chat['"]\)\s*return renderChat\(\w+\);/;
check(
  'CANARY: renderPage toggles cview-hoi-thoai on every call, before branching by page',
  /(\w+)\.classList\.toggle\(['"]cview-hoi-thoai['"], (\w+) === ['"]conversations['"] \|\| \2 === ['"]chatbots['"]\)/.test(
    consoleJs,
  ) &&
    consoleJs.search(toggleCall) < consoleJs.search(chatBranch) &&
    consoleJs.search(chatBranch) > 0,
);
check(
  'page body does not scroll (each tab scrolls itself) and padding is tighter',
  cssHas(/\.cview\.cview-hoi-thoai \.cview-body \{ padding: 10px 20px 14px; overflow: hidden;/) &&
    cssHas(/\.ht-tab-body \{[^}]*overflow-y: auto/),
);

// Phần C: vùng làm việc lấp đầy chỗ trống.
check(
  'CANARY: the fixed calc(100vh - 300px) height is gone',
  !cssHas(/height: calc\(100vh - 300px\)/),
);
check(
  'work area fills with flex and keeps a low floor',
  cssHas(/\.ht-body \{ display: flex; gap: 12px; flex: 1 1 auto; min-height: 260px; \}/),
);
check(
  'list and message pane each scroll on their own',
  cssHas(/\.ht-list \{ flex: 1 1 auto; min-height: 0; width: 100%; overflow: auto;/) &&
    cssHas(/\.ht-msgs \{[^}]*overflow: auto/),
);

// Phần D: đầu danh sách ở trong cột, nằm trước ô cuộn chứ không ở trong nó.
const listColumnHead = (conversationsJs.match(
  /<div class="ht-listcol">' \+[\s\S]*?<div class="ht-list">/,
) || [''])[0];
check(
  'list head (search, who dropdown, picker, chips) sits in the column, ahead of .ht-list',
  [/ib-lhead/, /ib-picker/, /ib-whobtn/, /ib-activef/].every((part) => part.test(listColumnHead)),
);
check(
  'CANARY: list head is NOT inside .ht-list (JS rewrites that box on every redraw)',
  !jsHas(/<div class="ht-list">[^']*ib-lhead/),
);
check(
  'list column has a fixed width on wide screens',
  cssHas(
    /\.ht-listcol \{ width: 320px; flex: none; min-height: 0; display: flex; flex-direction: column;/,
  ),
);

// Phần E: điện thoại.
check(
  'CANARY: on a phone an open thread hides the whole column, head and list',
  cssHas(/\.ht-wrap\.thread-on \.ht-listcol \{ display: none; \}/) &&
    cssHas(/\.ht-wrap\.thread-on \.ht-list \{ display: none; \}/),
);
check(
  'phone: list column goes full width, page padding is tighter',
  cssHas(/\.ht-listcol \{ width: 100%; \}/) &&
    cssHas(/\.cview\.cview-hoi-thoai \.cview-body \{ padding: 8px 14px 10px; \}/),
);

const longDash = String.fromCharCode(0x2014);
check(
  'this test file contains no long dash',
  fs.readFileSync(__filename, 'utf8').indexOf(longDash) < 0,
);

if (failedLabels.length) {
  console.log('\nĐỎ: ' + failedLabels.length + ': ' + failedLabels.join(' | '));
  process.exit(1);
}
console.log('\nOK: bố cục trang Chatbot');
