/* Opening a .md note, editing it and pressing Save must not damage the file.

       node tests/js/test_luu_md_khong_hong.js

   A real report: some attached .md files could no longer be read. Opened up, the top of
   such a file looked like this:

       * * *
       status: active
       priority: high
       * * *
       ## 1\. Tóm tắt sản phẩm

   Nobody wrote the file that way. It is what one save through the WYSIWYG editor leaves
   behind, because saving goes markdown -> HTML (mdToHtml) -> markdown (turndown), and that
   trip leaked in two places, both real data loss:

     1. The `---...---` frontmatter fell under the markdown "--- is a horizontal rule" rule,
        so turndown wrote it back as `* * *`. From then on the file had no frontmatter:
        type, status and created became loose lines of text that Naota, dataview and
        Obsidian all failed to read.
     2. Turndown escapes a leading "1." as "1\.". mdToHtml did not understand markdown
        escapes, so the next render showed the backslash as text, and turndown escaped that
        backslash again: "1\\.", then "1\\\.". Every edit added one more layer of dirt.

   What can be measured without a browser is pinned here: mdToHtml must lift the frontmatter
   into its own block kept verbatim, must drop escape backslashes, and console.js must carry a
   turndown rule that writes the frontmatter back unchanged. (The full round trip needs
   turndown; it was measured by hand in Chromium before the fix landed: after three saves in
   a row the content did not change by a single character.) */
const fs = require('fs');
const path = require('path');
const { mdToHtml } = require('../../dashboard/chat-render.js');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const consoleJs = fs.readFileSync(path.join(dashboardDir, 'console.js'), 'utf8');
const styleCss = fs.readFileSync(path.join(dashboardDir, 'style.css'), 'utf8');

const failedNames = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failedNames.push(label);
}
const contains = (haystack, needle) => haystack.indexOf(needle) !== -1;

function frontmatterChecks() {
  const frontmatter = '---\nstatus: active\npriority: high\n---\n';
  const noteHtml = mdToHtml(frontmatter + '\n# Tiêu đề\n\nNội dung.\n');

  check(
    'frontmatter thành một khối riêng chứ không phải <hr>',
    contains(noteHtml, 'class="nt-fm"'),
  );
  check(
    'CANARY: frontmatter không còn rơi vào luật đường kẻ ngang',
    !contains(noteHtml.slice(0, noteHtml.indexOf('Tiêu đề')), '<hr>'),
  );
  check(
    'khối frontmatter bị khoá, không sửa nhầm được',
    contains(noteHtml, 'contenteditable="false"'),
  );
  const stored = /data-fm="([^"]*)"/.exec(noteHtml);
  check(
    'giữ nguyên văn khối gốc để lưu ra đúng từng ký tự',
    !!stored && decodeURIComponent(stored[1]) === frontmatter,
  );
  check('phần thân sau frontmatter vẫn render như thường', contains(noteHtml, '<h1>Tiêu đề</h1>'));

  // Only a block at the very TOP of the file is frontmatter; `---` mid-document is still a rule.
  const ruleHtml = mdToHtml('Đoạn một.\n\n---\n\nĐoạn hai.');
  check(
    '--- giữa bài vẫn là đường kẻ ngang',
    contains(ruleHtml, '<hr>') && !contains(ruleHtml, 'nt-fm'),
  );

  // No closing marker (a reply still streaming, say) means it is not frontmatter yet.
  check(
    'thiếu dấu đóng thì không coi là frontmatter',
    !contains(mdToHtml('---\nstatus: active\n'), 'nt-fm'),
  );
}

function escapeChecks() {
  const emphasis = '**đậm** và *nghiêng*';
  check(
    "bỏ dấu thoát của turndown: '1\\.' hiện thành '1.'",
    contains(mdToHtml('## 1\\. Tóm tắt'), '<h2>1. Tóm tắt</h2>'),
  );
  check(
    "bỏ dấu thoát: '\\*' hiện thành dấu sao, không thành chữ nghiêng",
    contains(mdToHtml('2 \\* 3 = 6'), '2 * 3 = 6'),
  );
  check(
    "đoạn văn mở đầu bằng '\\-' không bị coi là danh sách",
    !contains(mdToHtml('\\- không phải gạch đầu dòng'), '<li>'),
  );
  check(
    'in đậm và in nghiêng thật vẫn chạy (bỏ dấu thoát phải chạy sau)',
    contains(mdToHtml(emphasis), '<strong>đậm</strong>') &&
      contains(mdToHtml(emphasis), '<em>nghiêng</em>'),
  );
  check(
    'CANARY: dấu gạch chéo bên trong code không bị đụng tới',
    contains(mdToHtml('Chạy `find . -name \\*.md` nhé'), '\\*.md'),
  );
}

function saveRuleChecks() {
  check(
    'console.js có luật turndown cho frontmatter',
    /addRule\(['"]jvfrontmatter['"]/.test(consoleJs),
  );
  check(
    'luật đó lấy lại data-fm, không dựng lại từ chữ đang hiện',
    /jvfrontmatter[\s\S]{0,320}getAttribute\(['"]data-fm['"]\)/.test(consoleJs),
  );
  check(
    'luật đó đứng cùng nhóm với các luật khứ hồi khác (dataview, code)',
    consoleJs.search(/addRule\(['"]jvfrontmatter['"]/) >= 0 &&
      consoleJs.search(/addRule\(['"]jvfrontmatter['"]/) <
        consoleJs.search(/addRule\(['"]jvcodewrap['"]/),
  );
  check(
    'khối frontmatter có kiểu dáng riêng',
    /\.nt-fm\b/.test(styleCss) && /\.nt-fm .nt-fm-body/.test(styleCss),
  );
}

// 1. Frontmatter: its own block, verbatim, not editable.
frontmatterChecks();
// 2. Markdown escapes: dropped, so repeated saves stay still.
escapeChecks();
// 3. The way back: turndown must restore the frontmatter exactly.
saveRuleChecks();

console.log();
if (failedNames.length) {
  console.log(failedNames.length + ' test HỎNG: ' + failedNames.join(', '));
  process.exit(1);
}
console.log('OK - test_luu_md_khong_hong: mọi mục đều qua');
