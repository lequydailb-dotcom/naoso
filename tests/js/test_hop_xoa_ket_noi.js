/* Màn "xoá kết nối" phải mặc vỏ hộp .pkm một cột, không mượn lưới hai cột của bộ chọn model.

       node tests/js/test_hop_xoa_ket_noi.js

   Anh Vương chê: hộp xoá kết nối xấu, lề và khoảng đệm lệch, dù đã có sẵn một mẫu hộp được
   thiết kế cho việc này mà không ai dùng.

   Mẫu đó là `.pkm` trong console.css, vỏ dựng cho việc cài và gỡ gói ở trang Kho, có cả
   `.pkm-mat` để liệt kê những gì sẽ mất. Màn xoá kết nối thì vẫn nằm trong `.mp-body`, tức
   lưới `260px 1fr` của bộ chọn model. Một màn đọc từ trên xuống bị ép vào lưới hai cột nên danh
   sách trôi sang phải, ô tích lạc chỗ, khoảng cách thì theo một bố cục khác hẳn.

   Các nhóm kiểm dưới đây: đã sang vỏ .pkm, không lùi về .mp-body, vỏ được bổ sung những mảnh
   còn thiếu, và bấm ra nền thì đóng hộp. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const readDashboard = (name) => fs.readFileSync(path.join(repoRoot, 'dashboard', name), 'utf8');
const readDictionary = (lang) => JSON.parse(readDashboard(path.join('i18n', lang + '.json')));

const consoleJs = readDashboard('console.js');
const consoleCss = readDashboard('console.css');
const viDict = readDictionary('vi');
const enDict = readDictionary('en');

const failed = [];
function check(label, passed, detail) {
  const extra = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + extra);
  if (!passed) failed.push(label);
}

// Chỉ soi bên trong openPurgeModal, không quét cả console.js.
const purgeFn = (consoleJs.match(/async function openPurgeModal\([\s\S]*?\n\t\}\n/) || [''])[0];

// Bản đã bỏ dòng chú thích. Chú thích trong hàm có nhắc tên lớp cũ để giải thích lý do bỏ, nên
// các phép canary phải soi bản này, không thì chính câu giải thích làm canary đỏ.
const purgeCode = purgeFn
  .split('\n')
  .filter((line) => !line.trim().startsWith('//'))
  .join('\n');

function checkPkmShell() {
  check('tìm thấy thân openPurgeModal', purgeFn.length > 500, purgeFn.length);
  check('connModal có tham số pkm', /function connModal\(markup, maxw, pickerModal\)/.test(consoleJs));
  const overlayClass = /'mp-overlay open' \+ \(pickerModal \? ' pkm-lop' : ''\)/.test(consoleJs);
  const boxClass = /'<div class="mp-box' \+\s*\(pickerModal \? ' pkm' : ''\)/.test(consoleJs);
  check('lớp phủ và hộp cùng nhận lớp pkm', overlayClass && boxClass);
  check(
    'hộp xoá kết nối được mở với pkm bật',
    /,\s*560,\s*true,?\s*\)|,\s*0,\s*true,?\s*\)/.test(purgeFn),
    purgeFn.slice(0, 400),
  );
  const headPatterns = [/class="pkm-dau"/, /class="pkm-ico"/, /class="pkm-phu"/];
  check(
    'phần đầu có đủ icon, tên và dòng phụ kiểu pkm',
    headPatterns.every((pattern) => pattern.test(consoleJs)),
  );
  check('thân hộp là một cột .pkm-than', /class="pkm-than"/.test(purgeFn));
  check('danh sách những gì sẽ mất dùng .pkm-mat có sẵn', /class="pkm-mat"/.test(purgeFn));
  check('danh sách đó nằm trong khung cảnh báo đỏ', /class="pkm-canh do"/.test(purgeFn));
  check('chờ máy chủ trả lời thì hiện vòng quay .pkm-quay', /class="pkm-quay"/.test(purgeFn));
}

// Hai dấu hiệu của bố cục cũ: thấy lại cái nào thì hộp lại vụn như trước.
function checkOldLayoutGone() {
  check(
    'CANARY: hết .mp-body (lưới hai cột của bộ chọn model)',
    !/mp-body/.test(purgeCode),
    purgeCode.match(/.{0,60}mp-body.{0,40}/) || '',
  );
  check(
    'CANARY: hết khoảng cách viết bằng style nội tuyến',
    !/style="margin/.test(purgeCode),
    (purgeCode.match(/style="margin[^"]*"/g) || []).join(' | '),
  );
}

function checkFooter() {
  check(
    'chân hộp gắn vào .mp-box, không nằm trong phần cuộn',
    /function pgChan\(box, markup\)[\s\S]{0,400}box\.appendChild\(node\)/.test(consoleJs),
  );
  check(
    'gọi pgChan nhiều lần vẫn chỉ có một chân',
    /function pgChan\([\s\S]{0,300}querySelector\('\.pkm-chan'\)[\s\S]{0,60}remove\(\)/.test(
      consoleJs,
    ),
  );
  // Trước kia đọc hỏng hay kết nối đang bận thì hộp chỉ in một dòng chữ rồi đứng im, muốn ra
  // phải bấm Esc.
  check(
    'đường cụt cũng có nút đóng',
    /function cut\(tone, text\)[\s\S]{0,400}pgChan\(\s*hop,/.test(purgeFn),
  );
  const redExit = /cut\('do',/.test(purgeFn);
  const yellowExit = /cut\('vang',/.test(purgeFn);
  check('cả hai đường cụt đỏ và vàng đều gọi cut', redExit && yellowExit);
}

function checkAuditToggle() {
  check('ô giữ nhật ký thành hàng gạt .pkm-gat', /class="pkm-gat"/.test(purgeFn));
  check('CANARY: không còn ô checkbox trần', !/type="checkbox"/.test(purgeCode));
  check(
    'giá trị gửi đi lấy từ aria-pressed',
    /purge_audit: !!\(gat && gat\.getAttribute\('aria-pressed'\) === 'true'\)/.test(purgeFn),
  );
  const auditNote = viDict['cs.cn_pg_audit_note'];
  check(
    'dòng giải thích nói mặc định là giữ nhật ký',
    /mặc định giữ lại/.test(auditNote || ''),
    auditNote,
  );
}

function checkOutsideClick() {
  check(
    'bấm đúng lớp phủ thì hộp đóng',
    /modal\.onclick = pickerModal\s*\?\s*\(ev\) => \{\s*if \(ev\.target === modal\) closeConnModal\(\);\s*\}\s*:\s*null;/.test(
      consoleJs,
    ),
  );
  // Chỉ hộp pkm mới vậy. Các hộp khác của khu kết nối là chỗ dán khoá API: lỡ tay bấm ra nền mà
  // mất chữ đang dán thì còn khó chịu hơn phải bấm nút X.
  check(
    'hộp thường bấm ra nền KHÔNG đóng (giữ khoá API đang dán)',
    /modal\.onclick = pickerModal\s*\?/.test(consoleJs) && /: null;/.test(consoleJs),
  );
  check(
    'closeConnModal gỡ tay bắt onclick',
    /function closeConnModal\(\)[\s\S]{0,500}modal\.onclick = null;/.test(consoleJs),
  );
  // Bề ngang hộp pkm do CSS lo, kể cả dạng tờ trượt trên điện thoại. Style nội tuyến thắng media
  // query nên nếu nhét max-width vào thì trên điện thoại hộp vẫn rộng như máy tính.
  check('pkm không kèm max-width nội tuyến', /\(pickerModal \? '"' : '" style="max-width:/.test(consoleJs));
}

function checkAddedPieces() {
  check('CSS có kiểu cho ô icon .pkm-ico', /\.pkm-ico \{/.test(consoleCss));
  check('CSS có lớp chữ mờ .pkm-nhe', /\.pkm-nhe \{/.test(consoleCss));
  check(
    'pgPhu ghép tên kết nối với tên dịch vụ, thân hộp không nhắc lại',
    /function pgPhu\(label, dichVu\)/.test(consoleJs) && !/pkm-mota/.test(purgeFn),
  );
  for (const key of ['cs.cn_pg_warn_head']) {
    check('khoá ' + key + ' có trong cả vi lẫn en', !!viDict[key] && !!enDict[key]);
  }
  // Dòng đã bỏ thì khoá dịch của nó cũng phải đi, kẻo từ điển đầy chữ không ai dùng.
  check(
    'khoá cs.cn_pg_about của dòng đã bỏ không còn trong từ điển',
    !('cs.cn_pg_about' in viDict) && !('cs.cn_pg_about' in enDict),
  );
}

checkPkmShell();
checkOldLayoutGone();
checkFooter();
checkAuditToggle();
checkOutsideClick();
checkAddedPieces();

if (failed.length) {
  console.log(`\nFAIL ${failed.length} muc: ` + failed.join(', '));
  process.exit(1);
}
console.log('\nOK - test_hop_xoa_ket_noi: tat ca pass');
