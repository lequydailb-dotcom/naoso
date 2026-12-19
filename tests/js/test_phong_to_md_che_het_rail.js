/* "Phóng to" in the .md editor must cover the WHOLE screen, the left rail included.

       node tests/js/test_phong_to_md_che_het_rail.js

   The real bug: the title "AGENTS.md - Vault Schema" showed up as "ENTS.md - Vault Schema",
   because the rail was drawn over the left edge. A classic CSS trap:

     .note-editor.ne-full { position: fixed; inset: 0; z-index: 1000 }   looks like enough
     .cview               { position: fixed; ...    ; z-index: 40   }   but this one creates
                                                                         a STACKING CONTEXT

   The editor lives INSIDE .cview (Chat page, Files page), so its z-index of 1000 only counts
   within .cview. Against the rail (z-index 60, at the root level) the whole .cview group is
   still below, so the editor box spans the full screen but the rail paints over it and eats
   the text on the left. The fix: while maximised, raise the .cview stacking context itself
   above the rail.

   The order to keep, checked with the REAL numbers parsed from the CSS rather than hardcoded:
     rail  <  maximised layer  <  artifact panel / notices / modals
   The right side matters as much: mermaid/svg/html cards can be clicked inside the editor,
   so their preview panel must still rise above a maximised editor. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const readSource = (relativePath) => fs.readFileSync(path.join(repoRoot, relativePath), 'utf8');
const styleCss = readSource('dashboard/style.css');
const consoleCss = readSource('dashboard/console.css');
const consoleJs = readSource('dashboard/console.js');
const indexHtml = readSource('dashboard/index.html');

const failedNames = [];
// `detail` is printed only when the check fails.
function check(label, passed, detail) {
  const suffix = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failedNames.push(label);
}

// z-index inside the first rule that starts with `selector`, or null when absent.
function zIndexOf(css, selector) {
  const start = css.indexOf(selector);
  if (start === -1) return null;
  const body = css.slice(start, css.indexOf('}', start));
  const found = body.match(/z-index:\s*(\d+)/);
  return found ? Number(found[1]) : null;
}

// The ?v= number index.html loads `fileName` with, or 0 when it is missing.
function scriptVersion(fileName) {
  const pattern = new RegExp(fileName.replace('.', '\\.') + '\\?v=(\\d+)');
  return Number((indexHtml.match(pattern) || [])[1] || 0);
}

// Line numbers (1-based) that change the ne-full class without calling _neSyncFull on that
// line or one of the next two.
function linesTogglingWithoutSync(source) {
  const lines = source.split('\n');
  const unsynced = [];
  lines.forEach((line, index) => {
    if (!/classList\.(remove|toggle|add)\(['"]ne-full['"]\)/.test(line)) return;
    const nearbyLines = [line, lines[index + 1] || '', lines[index + 2] || ''].join('\n');
    if (nearbyLines.indexOf('_neSyncFull') === -1) unsynced.push(index + 1);
  });
  return unsynced;
}

// ---- 1. The fix itself is present ----
check(
  'có luật nâng .cview lên khi đang phóng to',
  /body\.ne-full-on \.cview \{[^}]*z-index:\s*\d+/.test(styleCss),
);
check(
  'trình sửa phóng to vẫn phủ cả màn hình (position:fixed và inset:0)',
  /\.note-editor\.ne-full \{[^}]*position:\s*fixed[^}]*inset:\s*0/.test(styleCss),
);

// ---- 2. Layer order: rail < maximised < panel/notices/modals ----
const layers = {
  zRail: zIndexOf(consoleCss, '.rail {'),
  zFull: zIndexOf(styleCss, 'body.ne-full-on .cview'),
  zPanel: zIndexOf(styleCss, '.nt-artpanel {'),
  zCview: zIndexOf(consoleCss, '.cview {'),
};
const { zRail, zFull, zPanel, zCview } = layers;
check(
  'đọc ra được đủ bốn con số',
  Object.values(layers).every((value) => typeof value === 'number'),
  JSON.stringify(layers),
);
check('CANARY: .cview có z-index nên tự tạo stacking context (gốc của lỗi)', zCview > 0, zCview);
check('lớp phóng to nằm trên rail, chữ không còn bị lẹm', zFull > zRail, zFull + ' > ' + zRail);
check(
  'lớp phóng to vẫn nằm dưới panel artifact (thẻ mermaid trong trình sửa vẫn xem được)',
  zFull < zPanel,
  zFull + ' < ' + zPanel,
);
check(
  'việc nâng có tác dụng thật (cao hơn mức bình thường của .cview)',
  zFull > zCview,
  zFull + ' > ' + zCview,
);

// ---- 3. The body class is derived from the real DOM, on every path ----
check('có hàm _neSyncFull', consoleJs.indexOf('function _neSyncFull()') !== -1);
check(
  'trạng thái suy ra từ DOM thật (không hidden và đang có lớp ne-full)',
  /_neSyncFull\(\)[\s\S]{0,320}!editor\.hidden && editor\.classList\.contains\(['"]ne-full['"]\)/.test(
    consoleJs,
  ),
);
const unsyncedLines = linesTogglingWithoutSync(consoleJs);
check(
  'chỗ nào đổi lớp ne-full cũng gọi _neSyncFull ngay sau',
  unsyncedLines.length === 0,
  'dòng ' + unsyncedLines.join(', '),
);
check(
  'rời trang lúc đang phóng to cũng dọn lớp, .cview không bị treo trên rail',
  /_neSlot = null;[\s\S]{0,240}_neSyncFull\(\);/.test(consoleJs),
);

// ---- 4. Cache busting ----
const styleVersion = scriptVersion('style.css');
const consoleVersion = scriptVersion('console.js');
check('style.css đã tăng ?v= (từ 69 trở lên)', styleVersion >= 69, styleVersion);
check('console.js đã tăng ?v= (từ 117 trở lên)', consoleVersion >= 117, consoleVersion);

console.log();
if (failedNames.length) {
  console.log('THAT BAI ' + failedNames.length + ': ' + failedNames.join(', '));
  process.exit(1);
}
console.log('OK - test_phong_to_md_che_het_rail: mọi mục đều qua');
