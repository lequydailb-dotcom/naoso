/* Bấm ảnh trong chat phải MỞ XEM PHÓNG TO, không phải tải file về.

       node tests/js/test_lightbox_anh.js

   Ghi nhận: "trên web chat khi yêu cầu tạo hình sau khi có hình bấm vào tự động
   download file chứ ko có mở zoom lên kiểu như trên chatgpt... Thêm chức năng view (default),
   và download".

   Bệnh: imgHtml bọc ảnh vault trong <a download href=...&dl=1>, nên bấm một cái là file rơi
   xuống máy; muốn xem cho rõ thì phải mở file vừa tải. Trớ trêu là CSS .chat-img đã để
   cursor:zoom-in từ lâu - con trỏ hứa phóng to mà hành vi lại là tải về.

   Hành vi đã đo trong app THẬT bằng Chromium (16 phép thử: bấm mở lightbox và KHÔNG tải file,
   nút Tải về tải đúng tên, bấm ảnh đổi qua lại vừa-màn/cỡ-thật, Esc và bấm nền đen đóng, bấm
   thanh công cụ không đóng nhầm, Ctrl+bấm vẫn mở tab mới). CI chỉ có node nên test này khoá
   phần hợp đồng: HTML sinh ra và các mảnh logic/CSS mà trình duyệt cần. */
const fs = require('fs');
const path = require('path');

global.currentBrainPath = () => 'brains/B';
const { mdToHtml } = require('../../dashboard/chat-render.js');
const SRC = fs.readFileSync(path.join(__dirname, '../../dashboard/chat-render.js'), 'utf8');
const CSS = fs.readFileSync(path.join(__dirname, '../../dashboard/style.css'), 'utf8');
// chu tieng Viet cua giao dien da doi vao tu dien i18n, nen kiem mot chuoi
// literal trong .js khong con dung. Cach kiem gio phai du HAI VE: file giao dien goi DUNG
// khoa, va khoa do trong vi.json mang DUNG cau can co.
const VI = JSON.parse(
  fs.readFileSync(path.join(__dirname, '../../dashboard/i18n/vi.json'), 'utf8'),
);

let fails = [];
function check(name, cond, them) {
  console.log((cond ? 'ok   ' : 'FAIL ') + name + (them && !cond ? '  [' + them + ']' : ''));
  if (!cond) fails.push(name);
}

// ---- 1. Ảnh trong vault: link XEM, không phải link TẢI ----
const h = mdToHtml('![ảnh sản phẩm](attachments/a.png)');
check('ảnh vault bọc trong a.nt-img-link', /<a class="nt-img-link"/.test(h), h.slice(0, 90));
check(
  'CANARY: KHÔNG còn thuộc tính download trên link ảnh',
  !/<a[^>]*\sdownload[^>]*>\s*<img/.test(h),
  h,
);
check('CANARY: KHÔNG còn dl=1 trên link ảnh', !/dl=1/.test(h), h);
check('CANARY: không còn dùng class tải file cho ảnh', !/nt-fdownload[^>]*>\s*<img/.test(h), h);
check('giữ đường dẫn vault để lấy tên file', /data-vault-path="attachments\/a\.png"/.test(h), h);
check(
  'href trỏ thẳng ảnh (Ctrl+bấm mở tab mới được)',
  /href="\/files\/raw\?brain=[^"]*path=attachments%2Fa\.png"/.test(h),
  h,
);
check('có title gợi ý hành vi', /title="Bấm để xem phóng to"/.test(h), h);

// ---- 2. Ảnh wikilink và ảnh ngoài cũng vào lightbox ----
// Yêu cầu: "phần ảnh thì cũng nên như vậy cho phù hợp" -> mọi ảnh trong chat cùng một hành vi.
check('ảnh ![[...]] cũng vào lightbox', /nt-img-link/.test(mdToHtml('![[attachments/b.png]]')));
const ngoai = mdToHtml('![x](https://e.com/a.png)');
check('ảnh URL ngoài cũng vào lightbox', /nt-img-link/.test(ngoai), ngoai);
check('ảnh ngoài không bịa data-vault-path', !/data-vault-path/.test(ngoai), ngoai);

// ---- 3. File KHÔNG phải ảnh vẫn giữ nguyên hành vi tải về ----
const pdf = mdToHtml('[Báo cáo.pdf](exports/bc.pdf)');
check('CANARY: link file thường VẪN là tải về', /nt-fdownload/.test(pdf) && /dl=1/.test(pdf), pdf);
check('link file thường không bị biến thành link ảnh', !/nt-img-link/.test(pdf), pdf);

// ---- 4. Lightbox có đủ ba việc: xem, tải, đóng ----
check('có hàm mở lightbox', /const openOverlay = \(/.test(SRC));
check('có hàm đóng lightbox', /const closeOverlay = \(/.test(SRC));
check(
  'có nút Tải về',
  /data-lb="\$\{action\}"/.test(SRC) &&
    /lightboxButton\('tai', 'crender\.lb_dl_title', 'download'\)/.test(SRC) &&
    SRC.includes('common.download') &&
    VI['common.download'].includes('Tải về'),
);
check('có nút mở tab mới', /lightboxButton\('tab', /.test(SRC));
check('có nút đóng', /lightboxButton\('dong', /.test(SRC));
check(
  'Esc đóng lightbox',
  /overlay && event\.key === 'Escape'\) \{\s*event\.preventDefault\(\);\s*closeOverlay\(\);/.test(
    SRC,
  ),
);
// Nút Tải về phải đi đường dl=1 của server: đường đó ép tải kèm ĐÚNG tên file (cả tên tiếng
// Việt). Chỉ đặt thuộc tính download trên link cross-origin là trình duyệt bỏ qua tên.
check('nút Tải về dùng đường dl=1 của server', /shownUrl \+ '&dl=1'/.test(SRC));

// ---- 5. Hai chỗ dễ làm hỏng ----
// Tên file do người dùng đặt -> phải đi textContent, nối vào innerHTML là mở đường HTML lạ.
check(
  'CANARY: tên file đặt bằng textContent, không nối vào innerHTML',
  /querySelector\('\.nt-lb-ten'\)\.textContent = /.test(SRC) && !/nt-lb-ten">\$\{/.test(SRC),
);
// Ctrl/Cmd/giữa chuột phải để trình duyệt tự xử -> mở ảnh gốc ra tab mới như mọi link khác.
check(
  'CANARY: Ctrl/Cmd/Shift/giữa chuột KHÔNG bị nuốt',
  /event\.ctrlKey \|\| event\.metaKey \|\| event\.shiftKey \|\| event\.altKey \|\| event\.button > 0/.test(
    SRC,
  ) && /if \(!link \|\| !isPlainClick\(event\)\) return;/.test(SRC),
);
// Đang soạn note thì bấm ảnh là để sửa, không phải để xem.
check(
  'không bung lightbox khi đang soạn trong editor',
  /contenteditable="true"\], \.jvfe-modal, \.note-editor/.test(SRC),
);
// Module còn phải require được dưới node -> mọi thứ chạm `window` phải nằm trong khối có DOM.
check(
  'CANARY: gán window.NaotaLightbox nằm TRONG khối kiểm tra DOM',
  SRC.indexOf('window.NaotaLightbox') > SRC.indexOf("if (typeof document !== 'undefined')"),
);

// ---- 6. CSS ----
function than(sel) {
  const re = new RegExp(sel.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '\\s*\\{[^}]*\\}');
  const m = CSS.match(re);
  return m ? m[0] : '';
}
check(
  'lớp phủ toàn màn hình',
  /position:\s*fixed/.test(than('.nt-lb')) && /inset:\s*0/.test(than('.nt-lb')),
);
check('lớp phủ nằm trên mọi thứ', /z-index:\s*[45]\d{3}/.test(than('.nt-lb')), than('.nt-lb'));
check(
  'ảnh mặc định vừa màn',
  /max-width:\s*100%/.test(than('.nt-lb-img')) && /max-height:\s*100%/.test(than('.nt-lb-img')),
);
check('có chế độ xem cỡ thật', /max-width:\s*none/.test(than('.nt-lb.that .nt-lb-img')));
check(
  'cỡ thật: ảnh nhỏ hơn khung vẫn nằm giữa, không dạt sang trái',
  /margin:\s*auto/.test(than('.nt-lb.that .nt-lb-img')),
  than('.nt-lb.that .nt-lb-img'),
);
check('khoá cuộn nền khi đang xem', /overflow:\s*hidden/.test(than('body.nt-lb-open')));
check('khung ảnh cuộn được khi xem cỡ thật', /overflow:\s*auto/.test(than('.nt-lb-khung')));
check('con trỏ zoom-in trên ảnh chat vẫn đúng nghĩa', /cursor:\s*zoom-in/.test(than('.chat-img')));

// ---- 6. Trên điện thoại phải THOÁT RA ĐƯỢC (lỗi đã gặp chụp) ----
// Bệnh: lớp phủ nằm sát inset:0 nên trên máy có tai thỏ, đồng hồ và vạch pin của hệ điều hành
// đè lên đúng chỗ nút X; mà vuốt cạnh trái để Back thì lớp phủ không nghe, nên không còn đường
// nào ra. Hai vế phải cùng có mặt thì mới hết bẫy.
check(
  'lớp phủ chừa vùng an toàn phía trên (nút X không chui dưới thanh trạng thái)',
  /padding:\s*env\(safe-area-inset-top/.test(than('.nt-lb')),
  than('.nt-lb'),
);
check(
  'chừa cả bốn cạnh (máy xoay ngang thì tai thỏ sang bên hông)',
  /safe-area-inset-right/.test(than('.nt-lb')) &&
    /safe-area-inset-bottom/.test(than('.nt-lb')) &&
    /safe-area-inset-left/.test(than('.nt-lb')),
  than('.nt-lb'),
);
check(
  'CANARY: trang vẫn khai viewport-fit=cover, thiếu là env() trả 0 và vùng an toàn thành vô nghĩa',
  /viewport-fit=cover/.test(
    fs.readFileSync(path.join(__dirname, '../../dashboard/index.html'), 'utf8'),
  ),
);
check(
  'mở ảnh chèn một bước lịch sử để nút Back có chỗ lui về',
  /history\.pushState\(\{\s*jvlb/.test(SRC),
  'không thấy pushState trong moLightbox',
);
check('nghe popstate để cử vuốt cạnh / nút Back đóng được ảnh', /popstate/.test(SRC));
check(
  'popstate KHÔNG gọi back() lần nữa (bước vừa gỡ chính là bước mình chèn)',
  /pushedHistory = false;[^]{0,200}closeOverlay\(\)/.test(SRC),
  'thiếu cờ chặn back() kép',
);
check(
  'đóng bằng X/Esc/nền đen cũng nhả bước lịch sử (khỏi phải bấm Back một cái vô nghĩa)',
  /if \(!pushedHistory\) return;\s*pushedHistory = false;[^]{0,60}history\.back\(\)/.test(SRC),
  'dongLightbox không nhả bước lịch sử',
);
// Mở ảnh thứ hai khi đang xem ảnh thứ nhất: phải GIỮ bước lịch sử cũ, không back-rồi-push.
// Nếu không, popstate chậm chân sinh ra sau đó sẽ đóng đúng cái ảnh vừa mở.
check(
  'thay ảnh này bằng ảnh khác thì không đụng vào lịch sử',
  /const removeOverlay = \(/.test(SRC) &&
    /const openOverlay = \([^)]*\) => \{\s*\n\s*removeOverlay\(\);/.test(SRC),
  'moLightbox phải gọi _goLopPhu, không gọi dongLightbox',
);

if (fails.length) {
  console.log('\nFAIL - test_lightbox_anh: ' + fails.length + ' lỗi: ' + fails.join(', '));
  process.exit(1);
}
console.log('\nOK - test_lightbox_anh: tất cả pass');
