/* A markdown link into the vault whose path is percent-encoded must still open the right file.

       node tests/js/test_link_ma_hoa_phan_tram.js

   Real report: in `AGENTS.md` the links "LLM Wiki" and "Bullet Journal số hoá" did nothing when
   clicked. No error, no notice, not even a red line in the console. The first fix only turned
   those two links into [[wikilink]]s; the bug lived in the dashboard, so it came straight back
   with the next markdown link.

   Root cause: a markdown link target is URL-like. Obsidian, VS Code and AI tools all write
   "07%20-%20Wiki/LLM%20Wiki.md" rather than bare spaces, while the real name on disk has no
   %20. Without decoding, the dashboard asked the server for a folder called "07%20-%20Wiki".

   Images were worse: fileUrl() encoded a second time, giving "%2520". The server decodes once,
   gets "%20" back, still misses, and the image shows as a grey box.

   Two sides must hold together, so both are checked:
   1. a VAULT path is decoded, because it goes straight to a file name on disk;
   2. an EXTERNAL URL is never decoded: "%E1%BB%87" in a Wikipedia link is part of the address. */
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const readDashboard = (...parts) => fs.readFileSync(path.join(dashboardDir, ...parts), 'utf8');

const { mdToHtml } = require(path.join(dashboardDir, 'chat-render.js'));
const renderSource = readDashboard('chat-render.js');
const consoleSource = readDashboard('console.js');
// UI wording now lives in the i18n dictionary, so a literal in the .js proves nothing. A check
// on wording needs both halves: the UI calls the right key, and vi.json holds the right text.
const viStrings = JSON.parse(readDashboard('i18n', 'vi.json'));

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// The click handler opens whatever data-vault-path says (chat-render.js: openBrainFile), so that is
// the attribute inspected. href only serves Ctrl+click deep links; a wrong href does not kill a
// normal click.
function clickTarget(markdown) {
  const found = /data-vault-path="([^"]*)"/.exec(mdToHtml(markdown));
  return found ? found[1] : null;
}

// ---- 1. The two links from the report ----
check(
  'CANARY: link có %20 mở đúng tên file thật',
  clickTarget('[LLM Wiki](07%20-%20Wiki/obsidian-system/LLM%20Wiki.md)') ===
    '07 - Wiki/obsidian-system/LLM Wiki.md',
);
check(
  'CANARY: chữ tiếng Việt mã hoá cũng ra đúng',
  clickTarget('[BuJo](07%20-%20Wiki/C%C3%A2u%20l%E1%BB%87nh.md)') === '07 - Wiki/Câu lệnh.md',
);

// ---- 2. Paths that already worked keep working ----
check(
  'đường dẫn khoảng trắng trần giữ nguyên',
  clickTarget('[x](07 - Wiki/LLM Wiki.md)') === '07 - Wiki/LLM Wiki.md',
);
// decodeURIComponent throws on "100%.md" (%.m is not %hh). The % is a real character of the file
// name, so the failure is caught and the path kept as written.
check(
  'tên file có dấu % thật không bị nuốt',
  clickTarget('[x](bao-cao/100%.md)') === 'bao-cao/100%.md',
);
// "+" is legal in a file name. decodeQueryPart() turns it into a space because query strings work
// that way; applying that rule to a path breaks every file with a plus sign.
check(
  'CANARY: dấu + trong tên file KHÔNG thành khoảng trắng',
  clickTarget('[x](ghi-chu/a+b.md)') === 'ghi-chu/a+b.md',
);

// ---- 3. External URLs keep their encoding ----
const externalHtml = mdToHtml('[VN](https://vi.wikipedia.org/wiki/Vi%E1%BB%87t_Nam)');
check(
  'CANARY: URL ngoài giữ nguyên phần trăm',
  externalHtml.includes('https://vi.wikipedia.org/wiki/Vi%E1%BB%87t_Nam'),
);
check('URL ngoài không bị biến thành link vault', !externalHtml.includes('data-vault-path'));

// ---- 4. Images are encoded exactly once ----
// %2520 means encoded twice: the server decodes to "%20", finds nothing, grey box.
const imageHtml = mdToHtml('![a](attachments/a%20b.png)');
check('CANARY: ảnh không bị mã hoá chồng (%2520)', !imageHtml.includes('%2520'));
check('ảnh gửi lên server đúng một lớp mã hoá', /path=attachments%2Fa%20b\.png/.test(imageHtml));
check(
  'ảnh giữ tên thật ở data-vault-path',
  /data-vault-path="attachments\/a b\.png"/.test(imageHtml),
);

// ---- 5. A missed click has to say so ----
// Missing files and binary files used to share one branch, which told the user "this file type
// cannot be shown, download it". For a broken link that is false and offers a download of
// nothing, so people blamed the file type instead of the link.
check('có nhánh riêng cho file không tìm thấy', /_neRenderMissing/.test(consoleSource));
const isMdAt = consoleSource.indexOf("const isMarkdown = ext === '.md'");
check(
  "CANARY: 404 đi nhánh riêng, không rơi vào 'hãy tải về'",
  /res\.status === 404.*_neRenderMissing/s.test(consoleSource.slice(isMdAt - 900, isMdAt)),
);
check(
  'báo lỗi in ra ĐƯỜNG DẪN đã thử (để còn sửa được link)',
  /cs\.ne_miss_a[^\n]*<code>\$\{esc\(relPath\)\}/.test(consoleSource) &&
    viStrings['cs.ne_miss_a'].includes('Link trỏ tới'),
);
check(
  'file nhị phân / quá to VẪN mời tải về',
  /_neRenderDownload\(bodyEl, acts, rel, entry\)/.test(consoleSource),
);

// ---- 6. A wikilink stuck in the busy state is dead ----
// nt-wl-busy blocks every later click, so one uncaught error kills that link until the whole
// message is redrawn: the "sometimes the next file will not open" symptom.
const wikilinkBlock = renderSource.slice(
  renderSource.indexOf('const followWikilink = ('),
  renderSource.indexOf('const openBrainFile = ('),
);
check('bóc được khối followWikilink', wikilinkBlock.length > 200);
check(
  'CANARY: wkResolve hỏng thì gỡ lớp bận ra',
  /\.catch\(\(\) => \{[\s\S]*nt-wl-busy/.test(wikilinkBlock),
);

console.log('');
if (failed.length) {
  console.log('THẤT BẠI ' + failed.length + ': ' + failed.join(', '));
  process.exit(1);
}
console.log('OK - test_link_ma_hoa_phan_tram: tất cả pass');
