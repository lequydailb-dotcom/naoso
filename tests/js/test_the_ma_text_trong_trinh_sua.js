/* A "TEXT code, 30 lines, click to view" card in the middle of a .md file could not be opened
   or read.

       node tests/js/test_the_ma_text_trong_trinh_sua.js

   The real report: such a card sat in the middle of AGENTS.md and clicking it did nothing.
   Two layers together made the content vanish:

     1. renderFence folds every long fence (24+ lines or 800+ characters) into an artifact
        card. That suits a chat bubble (less space, click to open the side panel), but in the
        EDITOR the fence is part of the open file, and the user needs to see and edit it there.
     2. The click handler checked `.nt-art` only AFTER the `trongTrinhSua()` early return,
        and `.note-editor` is entirely inside that guard, so in the editor the card was dead.

   The fix: the editor passes {trinhSua:true}, so a long fence stays a plain code block (the
   turndown rule jvcodewrap already turns it back into a ``` fence on save), and the `.nt-art`
   branch moved ABOVE the trongTrinhSua guard, so mermaid/svg/html cards still open their
   preview panel from the editor (the panel only shows, it is not a nested editor). */
const fs = require('fs');
const path = require('path');
const { mdToHtml } = require('../../dashboard/chat-render.js');

const repoRoot = path.join(__dirname, '..', '..');
const readSource = (relativePath) => fs.readFileSync(path.join(repoRoot, relativePath), 'utf8');
const chatRenderJs = readSource('dashboard/chat-render.js');
const consoleJs = readSource('dashboard/console.js');
const indexHtml = readSource('dashboard/index.html');

const failedNames = [];
// `detail` is printed only when the check fails, to show what was actually found.
function check(label, passed, detail) {
  const suffix = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failedNames.push(label);
}

// A fresh options object per call, the same way console.js passes it.
const renderInEditor = (markdown) => mdToHtml(markdown, null, { trinhSua: true });

const thirtyLines = [];
for (let n = 1; n <= 30; n++) thirtyLines.push('dong ' + n);
const longFence = '```text\n' + thirtyLines.join('\n') + '\n```';
const shortJsFence = '```js\nlet a=1;\n```';

// 1. In the editor a long fence must be readable where it is.
const editorHtml = renderInEditor(longFence);
check('trình sửa không gói fence dài vào thẻ artifact', editorHtml.indexOf('nt-art') === -1);
check('trình sửa vẽ ra khối code thật', editorHtml.indexOf('code-wrap') !== -1);
const visibleText = editorHtml.replace(/<[^>]+>/g, '');
const visibleLineCount = visibleText.trim().split('\n').length;
check('đọc được đủ 30 dòng chứ không phải một cái thẻ', visibleLineCount === 30, visibleLineCount);
check(
  'có cả dòng ở giữa và dòng cuối cùng',
  visibleText.includes('dong 17') && visibleText.includes('dong 30'),
);

// 2. In chat nothing changes: compact card, click to open the panel.
check('trong chat fence dài vẫn thành thẻ artifact', mdToHtml(longFence).indexOf('nt-art') !== -1);
check(
  'cờ trinhSua không lọt sang lần gọi kế tiếp (finally trả lại)',
  mdToHtml(longFence).indexOf('nt-art') !== -1,
);

// 3. mermaid/svg/html stay cards in the editor, because they have a real preview.
check(
  'mermaid trong trình sửa vẫn là thẻ xem trước',
  renderInEditor('```mermaid\ngraph TD;A-->B;\n```').indexOf('nt-art') !== -1,
);
check(
  'code ngắn là khối code ở cả chat lẫn trình sửa',
  mdToHtml(shortJsFence).indexOf('code-wrap') !== -1 &&
    renderInEditor(shortJsFence).indexOf('code-wrap') !== -1,
);

// 4. CANARY on the click handler order: `.nt-art` must come BEFORE the trongTrinhSua guard.
// This was the second layer of the bug; swapping them back kills the card in the editor again.
// The click handler's branches live in the CLICK_ROUTES array and run in written order.
const routesStart = chatRenderJs.indexOf('var CLICK_ROUTES = [');
const clickRoutes = chatRenderJs.slice(routesStart, chatRenderJs.indexOf('];', routesStart));
const cardBranchAt = clickRoutes.indexOf('openArtifactCard,');
const editorGuardAt = clickRoutes.indexOf('stopInsideEditor,');
check('tìm được cả hai mốc trong handler', cardBranchAt !== -1 && editorGuardAt !== -1);
check(
  'chốt đó đúng là dò khung sửa',
  /const stopInsideEditor = \(event\) => insideEditor\(event\.target\);/.test(chatRenderJs),
);
check(
  'CANARY: nhánh .nt-art nằm trên chốt trongTrinhSua',
  cardBranchAt < editorGuardAt,
  cardBranchAt + ' vs ' + editorGuardAt,
);
check(
  'mở thẻ xong thì return luôn, không chạy xuống nhánh bên dưới',
  /showArtifact\(cardEl\.dataset\.art\);\s*return true;\s*\};/.test(chatRenderJs) &&
    /CLICK_ROUTES\.some\(\(route\) => route\(event\)\)/.test(chatRenderJs),
);

// 5. console.js renders the editor in two places, and both must pass the flag. Missing the
// second one (srcToWys) brings the dead card back after Source then Edit. Each call is found
// and then searched for the flag, rather than pinning the whole argument text: an earlier
// version added `thuMuc` to the same object (so images resolve against the note's folder),
// and a verbatim match went red for no reason while `trinhSua: true` was still in both calls.
const editorRenderCalls = consoleJs.match(/mdToHtml\(ta\.value[^)]*\)/g) || [];
check(
  'cả hai lần trình sửa render đều truyền {trinhSua:true}',
  editorRenderCalls.length === 2 &&
    editorRenderCalls.every((call) => /trinhSua:\s*true/.test(call)),
  editorRenderCalls.join('  ||  '),
);
check(
  'không còn lời gọi mdToHtml(ta.value) trơn nào trong trình sửa',
  consoleJs.indexOf('mdToHtml(ta.value) ') === -1 &&
    consoleJs.indexOf('mdToHtml(ta.value);') === -1,
);

// 6. Saving must round-trip: turndown needs rules that turn blocks back into fences.
check(
  'turndown có luật jvcodewrap đổi khối code về fence ``` khi lưu',
  /addRule\(['"]jvcodewrap['"]/.test(consoleJs),
);
check(
  'turndown còn luật jvartifact cho thẻ mermaid/svg/html',
  /addRule\(['"]jvartifact['"]/.test(consoleJs),
);

// 7. Cache busting: read the ?v= number index.html loads each script with.
function scriptVersion(fileName) {
  const pattern = new RegExp(fileName.replace('.', '\\.') + '\\?v=(\\d+)');
  const found = indexHtml.match(pattern) || [];
  return Number(found[1] || 0);
}
const chatRenderVersion = scriptVersion('chat-render.js');
const consoleVersion = scriptVersion('console.js');
check('chat-render.js đã tăng ?v= (từ 10 trở lên)', chatRenderVersion >= 10, chatRenderVersion);
check('console.js đã tăng ?v= (từ 116 trở lên)', consoleVersion >= 116, consoleVersion);

console.log();
if (failedNames.length) {
  console.log('THAT BAI ' + failedNames.length + ': ' + failedNames.join(', '));
  process.exit(1);
}
console.log('OK - test_the_ma_text_trong_trinh_sua: mọi mục đều qua');
