/* Nút Lùi / Tiến giữa các note trong trình sửa của Naota.

       node tests/js/test_lui_tien_note.js

   Đọc wiki là đi theo [[wikilink]], mỗi lần bấm là rời note đang đọc. Trước khi có hai nút này,
   muốn quay lại phải tự mò file cũ trong cây thư mục, nên bấm link nào cũng như đi một chiều.

   Ba chỗ dưới đây hỏng mà không ai hay, nên phải canh:

     1. Cắt nhánh phía trước. Đang ở giữa vệt mà mở note mới thì các bước phía trước phải bỏ,
        giống trình duyệt. Không bỏ thì bấm Tiến đưa người ta sang một nhánh họ đã rời, không
        hiểu vì sao lại tới đó.
     2. Chữ chưa lưu. Rời file khi chưa lưu là mất bài mà không có lời nào báo. Có Lùi/Tiến thì
        rời file xảy ra thường hơn nhiều. Lưu mà hỏng thì phải đứng yên, đi tiếp là vứt bài.
     3. Vệt trỏ tới file đã đổi tên, đã xoá hay thuộc brain cũ: bấm Lùi rơi vào đường dẫn chết.

   Luật đi vệt nằm trong hàm thuần `_neVetMoi`, nên test cắt hàm đó ra khỏi console.js và chạy
   thật trong vm, khỏi dựng DOM. Phần còn lại dò thẳng mã nguồn. */
const fs = require('fs');
const path = require('path');
const vm = require('node:vm');

const repoRoot = path.join(__dirname, '..', '..');
const readDashboard = (file) => fs.readFileSync(path.join(repoRoot, 'dashboard', file), 'utf8');
const consoleSrc = readDashboard('console.js');
const styleSrc = readDashboard('style.css');
const indexSrc = readDashboard('index.html');

const failures = [];
const check = (label, passed) => {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failures.push(label);
};

// Lấy đoạn console.js từ chữ mở đầu `from` tới ngay trước chữ mở đầu `to`.
const between = (from, to) => consoleSrc.slice(consoleSrc.indexOf(from), consoleSrc.indexOf(to));

// ===== 1. Luật đi vệt: chạy chính hàm trong console.js =====
const trailFnStart = consoleSrc.indexOf('function _neVetMoi(');
const trailFnEnd = consoleSrc.indexOf('\n\t}', trailFnStart);
check('cắt được hàm luật đi vệt ra khỏi console.js', trailFnStart > 0 && trailFnEnd > trailFnStart);
const nextTrail = vm.runInNewContext(
  consoleSrc.slice(trailFnStart, trailFnEnd + 3) + '; _neVetMoi',
  {},
);

const noteAt = (rel) => ({ rel, name: rel.split('/').pop(), ext: '.md' });
const visit = (state, rel, cap) => nextTrail(state.lichSu, state.viTri, noteAt(rel), cap || 50);
const relsOf = (state) => state.lichSu.map((step) => step.rel).join(',');

let trail = visit({ lichSu: [], viTri: -1 }, 'a.md');
check(
  'mở note đầu tiên: vệt một bước, đang đứng ở đó',
  trail.lichSu.length === 1 && trail.viTri === 0,
);

trail = visit(visit(trail, 'b.md'), 'c.md');
check(
  'mở thêm hai note: vệt a,b,c, đứng ở c',
  relsOf(trail) === 'a.md,b.md,c.md' && trail.viTri === 2,
);

// Bấm lại đúng file đang mở (chẳng hạn bấm nó trong cây) không được thêm bước.
trail = visit(trail, 'c.md');
check('mở lại file đang đứng: không thêm bước', trail.lichSu.length === 3 && trail.viTri === 2);

// Lùi về đầu rồi mở note mới: b và c phía trước phải bị bỏ.
trail.viTri = 0;
trail = visit(trail, 'z.md');
check(
  'CANARY: lùi rồi mở note mới thì nhánh phía trước bị cắt',
  relsOf(trail) === 'a.md,z.md' && trail.viTri === 1,
);

// Lùi rồi mở lại chính note đang đứng: rơi vào luật "không thêm bước", nhánh trước còn nguyên.
const revisit = visit(
  { lichSu: [noteAt('a.md'), noteAt('b.md'), noteAt('c.md')], viTri: 1 },
  'b.md',
);
check(
  'lùi rồi mở lại chính note đó: nhánh phía trước giữ nguyên',
  revisit.lichSu.length === 3 && revisit.viTri === 1,
);

// Có trần: vệt để quay về chỗ vừa đọc, không phải nhật ký cả phiên.
let cappedTrail = { lichSu: [], viTri: -1 };
for (let step = 0; step < 8; step++) cappedTrail = visit(cappedTrail, `n${step}.md`, 3);
check('vượt trần: bỏ bớt bước cũ, giữ đúng số bước', cappedTrail.lichSu.length === 3);
check(
  'vượt trần: giữ lại các bước gần nhất',
  relsOf(cappedTrail) === 'n5.md,n6.md,n7.md' && cappedTrail.viTri === 2,
);

// Bước có đường dẫn rỗng không được chen vào vệt.
const emptyStep = nextTrail([noteAt('a.md')], 0, { rel: '' }, 50);
check('bước rỗng bị bỏ qua', emptyStep.lichSu.length === 1 && emptyStep.viTri === 0);

// ===== 2. Nút: hết đường thì mờ đi chứ không biến mất, tooltip nói tên file sẽ tới =====
check('thanh tiêu đề có khung riêng cho Lùi/Tiến', indexSrc.indexOf('id="neNav"') > 0);
check(
  'Lùi/Tiến nằm trước tên file, như vị trí trên trình duyệt',
  indexSrc.indexOf('id="neNav"') < indexSrc.indexOf('id="neTitle"'),
);

const drawButtons = between('function _neVeNutLui()', 'async function _neDiLichSu(');
check('hết đường thì làm mờ nút, không gỡ nút', drawButtons.indexOf('btn.disabled = !target') >= 0);
check(
  "tooltip nói tên file sẽ tới, không chỉ chữ 'Lùi'",
  /\$\{label\}: \$\{target\.name\}/.test(drawButtons),
);
check('nút mờ vẫn giải thích được vì sao không bấm được', drawButtons.indexOf('khiTrong') >= 0);
check(
  'có aria-label cho trình đọc màn hình',
  drawButtons.indexOf("setAttribute('aria-label'") >= 0,
);
check(
  'CSS chỉ làm mờ nút disabled, không ẩn',
  styleSrc.indexOf('.ne-nav button:disabled { opacity') >= 0 &&
    styleSrc.indexOf('.ne-nav button:disabled { display: none') < 0,
);

// ===== 3. Phím tắt và hai nút bên hông chuột =====
check('Alt+← để lùi', /ev\.altKey && ev\.key === 'ArrowLeft'.*_neDiLichSu\(-1\)/s.test(consoleSrc));
check('Alt+→ để tiến', /ev\.altKey && ev\.key === 'ArrowRight'.*_neDiLichSu\(1\)/s.test(consoleSrc));
// Phải chặn từ mousedown thì trình duyệt mới thôi lùi cả trang (lùi trang dashboard là mất luôn
// hội thoại đang mở).
check(
  'nút hông chuột: chặn trình duyệt lùi trang ngay ở mousedown',
  /addEventListener\('mousedown'[\s\S]{0,200}preventDefault/.test(consoleSrc),
);
check(
  'nút hông chuột: đi vệt ở sự kiện auxclick',
  /addEventListener\('auxclick'[\s\S]{0,300}_neDiLichSu\(-1\)/.test(consoleSrc),
);

// ===== 4. Không làm mất chữ đang gõ =====
const openNoteAt = consoleSrc.indexOf('async function openNote(');
const openNoteHead = consoleSrc.slice(openNoteAt, openNoteAt + 1400);
check('rời file đang sửa thì lưu trước đã', openNoteHead.indexOf('_neCoSuaChua()') > 0);
check(
  'CANARY: lưu hỏng thì đứng lại, không mở file mới',
  /_neSaveFn\(\)\) === false\) return/.test(openNoteHead),
);
const stepTrail = between('async function _neDiLichSu(', 'async function openNote(');
check('Lùi/Tiến cũng lưu trước khi rời file', stepTrail.indexOf('_neCoSuaChua()') > 0);
check(
  'lưu hỏng thì con trỏ vệt không nhích',
  stepTrail.indexOf('=== false) return') < stepTrail.indexOf('_neViTri += step'),
);

// Mốc để so "có sửa gì chưa" phải là bản đã đi qua markdown một vòng. Bản WYSIWYG đổi ngược ra
// markdown luôn lệch vài chỗ so với file trên đĩa, nên so với chữ thô thì chỉ mở ra đọc rồi đi
// cũng bị coi là có sửa, và Naota lặng lẽ ghi đè định dạng của file.
check(
  "mốc 'đã sửa chưa' lấy từ khung soạn, không lấy chữ thô",
  /_neGocText = _neLayNoiDung\(\)/.test(consoleSrc),
);
check('lưu xong thì dời mốc, rời file không lưu lần hai', /const write = async \(text, opt\)[\s\S]{0,700}_neGocText = text;/.test(consoleSrc));
check(
  'hàm lưu trả true/false để chỗ gọi tự quyết',
  /return true;[\s\S]{0,400}return false;\n\t{3}\};/.test(consoleSrc),
);

// ===== 5. Vệt không trỏ vào file đã mất =====
const renameFn = between('async function _neRenameCur(', 'async function _neDeleteCur(');
check(
  'đổi tên file thì vệt đổi theo',
  /_neLichSu\.forEach\(\((\w+)\) => \{\s*if \(\1\.rel === relPath\)/.test(renameFn),
);
const deleteFn = between('async function _neDeleteCur(', 'function _neCommonBtns(');
check(
  'xoá file thì gỡ khỏi vệt',
  /_neLichSu\.filter\(\((\w+)\) => \1\.rel !== relPath\)/.test(deleteFn),
);
check(
  'xoá file thì con trỏ vệt kéo về chỗ còn hợp lệ',
  deleteFn.indexOf('_neViTri = Math.min(') >= 0,
);
check(
  'đổi brain thì xoá trắng vệt (bước nào cũng của brain cũ)',
  /NaotaPin\.clear\(\);[\s\S]{0,300}_neLichSu = \[\];\s*_neViTri = -1;/.test(consoleSrc),
);

// Đóng trình sửa vẫn giữ vệt: đóng ra chat về note đó rồi mở lại là chuyện hay gặp.
const closeFn = between('function closeNote()', 'async function _neRenameCur(');
check('đóng trình sửa không xoá vệt', closeFn.indexOf('_neLichSu = []') < 0);

// ===== 6. Esc: trình sửa nhường cho ô nhập đang có con trỏ =====
// Trình sửa bắt phím ở document với capture, nên nó cướp Esc của cả trang. Từ lúc trang Cộng sự
// chứa trình sửa, bấm Esc để xoá ô tìm bên trái lại đóng mất file. Ô nhập ngoài trình sửa được
// nhường; ô nằm trong trình sửa thì Esc vẫn đóng như cũ.
{
  const detectStart = consoleSrc.indexOf('function _neOTextNgoai(');
  const detectEnd = consoleSrc.indexOf('\n\t}', detectStart);
  check('cắt được hàm nhận ô nhập ra khỏi console.js', detectStart > 0 && detectEnd > detectStart);
  const escSandbox = { _neTrongEditor: (el) => !!(el && el.trongEditor) };
  vm.createContext(escSandbox);
  vm.runInContext(consoleSrc.slice(detectStart, detectEnd + 3), escSandbox);
  const yieldsEsc = escSandbox._neOTextNgoai;

  // Chỉ nhường cho ô tự khai `data-esc`, không nhường cho mọi ô nhập.
  const fakeField = (tagName, attrs, extra) =>
    Object.assign(
      { tagName, hasAttribute: (name) => (attrs || []).indexOf(name) >= 0 },
      extra || {},
    );
  check('input có data-esc: nhường Esc', yieldsEsc(fakeField('INPUT', ['data-esc'])) === true);
  check(
    'textarea có data-esc: nhường Esc',
    yieldsEsc(fakeField('TEXTAREA', ['data-esc'])) === true,
  );
  // Ô chat là textarea, trang Trò chuyện tự đặt con trỏ vào đó và nó không tự xử Esc. Nhường cho
  // nó thì Esc chết đúng ở chỗ người dùng đứng nhiều nhất.
  check(
    'CANARY: textarea không khai gì (ô chat) không giữ Esc',
    yieldsEsc(fakeField('TEXTAREA', [])) === false,
  );
  check('input không khai gì: Esc vẫn đóng trình sửa', yieldsEsc(fakeField('INPUT', [])) === false);
  check(
    'con trỏ không ở ô nhập nào: Esc vẫn đóng trình sửa',
    yieldsEsc(fakeField('DIV', [])) === false && yieldsEsc(null) === false,
  );
  check(
    'CANARY: ô có data-esc mà nằm trong trình sửa thì Esc vẫn đóng',
    yieldsEsc(fakeField('TEXTAREA', ['data-esc'], { trongEditor: true })) === false,
  );

  // Hai ô thật đang mang dấu này, còn ô chat thì không được mang.
  check('ô tìm cộng sự có data-esc', /id="wsSearch" data-esc/.test(readDashboard('workspace.js')));
  check('ô lọc cây Vault có data-esc', /id="vaultSearch"[^>]*\sdata-esc/.test(indexSrc));
  check(
    'CANARY: ô chat không có data-esc',
    /<textarea[^>]*id="chatInput"[^>]*>/.test(indexSrc) &&
      !/id="chatInput"[^>]*\sdata-esc/.test(indexSrc),
  );
  const keyHandler = between('function _neKeyHandler(', 'function _neOTextNgoai(');
  check(
    'nhánh Esc hỏi hàm đó trước khi đóng file',
    /_neOTextNgoai\(ev\.target\)\) return;[\s\S]{0,120}closeNote\(\)/.test(keyHandler),
  );
}

if (failures.length) {
  console.error(`\nFAIL - test_lui_tien_note: ${failures.length} lỗi`);
  process.exit(1);
}
console.log('\nOK - test_lui_tien_note: tất cả pass');
