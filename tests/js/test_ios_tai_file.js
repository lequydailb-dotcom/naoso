/* iPhone: bấm tải file KHÔNG được thay cả app bằng trang xem file.

       node tests/js/test_ios_tai_file.js

   Lỗi đã gặp: app cài ra màn hình chính iPhone, bấm "Tải ảnh PNG" trong chat thì
   cả app biến thành trang "Open in Preview / More..." của iOS, không có nút Back, không còn
   đường về Naota. Nguyên nhân: link tải (<a download>, /files/raw, /files/zip) đi trong CÙNG
   cửa sổ; máy tính và Android thì tải xuống, iOS thì mở trang xem file thay cho app.

   Test này khoá: (1) nhận diện đúng mọi kiểu link tải và không nhận nhầm link thường, (2) nhận
   diện iPhone/iPad (kể cả iPad khai mình là Mac), (3) bộ chặn thật sự được gắn ở pha capture
   và không bao giờ để link tải đi trong cùng cửa sổ trên iOS. Phần chạy thật trên trình duyệt
   đã kiểm tay bằng Chromium giả lập iPhone (xem mô tả PR).

   KHÔNG dùng ký tự em dash. */
const fs = require('fs');
const path = require('path');
const ROOT = path.resolve(__dirname, '..', '..');
const fails = [];
function check(name, cond, extra) {
  console.log(
    (cond ? 'ok   ' : 'FAIL ') + name + (cond || extra === undefined ? '' : '  [' + extra + ']'),
  );
  if (!cond) fails.push(name);
}

global.window = { location: { href: 'https://naota.example/', origin: 'https://naota.example' } };
// Node 22 có sẵn `navigator` CHỈ ĐỌC: gán thẳng không ăn, phải định nghĩa lại.
const datNav = (v) =>
  Object.defineProperty(globalThis, 'navigator', { value: v, configurable: true, writable: true });
datNav({ userAgent: '', platform: '', maxTouchPoints: 0 });
const CR = require(path.join(ROOT, 'dashboard', 'chat-render.js'));
const src = fs.readFileSync(path.join(ROOT, 'dashboard', 'chat-render.js'), 'utf8');

const a = (href, download) => ({
  getAttribute: (k) =>
    k === 'href' ? href : k === 'download' ? (download == null ? null : download) : null,
  hasAttribute: (k) => k === 'download' && download != null,
});

// ---- 1. Nhận diện link tải ----
for (const [href, dl, mong, ten] of [
  ['/files/raw?brain=brain&path=a.png&dl=1', '', true, 'link tải ảnh trong chat (<a download>)'],
  [
    '/files/raw?brain=brain&path=a.docx',
    null,
    true,
    'link /files/raw không có thuộc tính download',
  ],
  ['/files/zip?brain=brain&path=exports', null, true, 'tải cả thư mục (trang Tệp tin)'],
  ['/upload/raw?name=x.pdf', null, true, 'file vừa dán vào chat'],
  ['https://naota.example/files/raw?path=x.png', null, true, 'URL đầy đủ cùng origin'],
  ['blob:https://naota.example/123', 'code.html', true, 'tải khối code (blob)'],
  ['#open=wiki%2Fa.md', null, false, 'link mở trình sửa trong app'],
  ['https://google.com/files/raw?x=1', null, false, 'link ngoài trùng đường dẫn'],
  ['/files/list?path=x', null, false, 'API liệt kê file, không phải tải'],
  ['blob:https://naota.example/9', null, false, 'blob không có download (ảnh xem trước)'],
])
  check(
    (mong ? 'nhận là link tải: ' : 'KHÔNG nhận nhầm: ') + ten,
    CR.laLinkTaiFile(a(href, dl)) === mong,
  );

// ---- 2. Nhận diện iOS ----
const thu = (ua, platform, tp) => {
  datNav({ userAgent: ua, platform, maxTouchPoints: tp });
  return CR.laIOS();
};
check('iPhone là iOS', thu('Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)', 'iPhone', 5));
check(
  'iPad khai mình là Mac vẫn là iOS',
  thu('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)', 'MacIntel', 5),
);
check(
  'Mac thật không phải iOS',
  !thu('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)', 'MacIntel', 0),
);
check(
  'Android không phải iOS (giữ tải thẳng như cũ)',
  !thu('Mozilla/5.0 (Linux; Android 14)', 'Linux armv8l', 5),
);

// ---- 3. Bộ chặn được gắn đúng chỗ, đúng pha ----
const chan = src.slice(
  src.indexOf('const appleDownload = (event) => {'),
  src.indexOf('const taskBoxClicked'),
);
check('có bộ chặn tải file trên iPhone', chan.length > 500);
check(
  'gắn ở pha CAPTURE (chạy trước mọi handler khác)',
  /document\.addEventListener\('click', appleDownload, true\);/.test(src),
);
check(
  'chỉ chạy trên iOS',
  /if \(!isAppleMobile\(\) \|\| event\.defaultPrevented \|\| !isPlainClick\(event\)\) return;/.test(
    chan,
  ),
);
check('chặn điều hướng trong cùng cửa sổ', /event\.preventDefault\(\);/.test(chan));
check('ảnh trong chat mở lightbox ngay trong app', /openOverlay\(viewUrl, fileName\)/.test(chan));
check(
  'file còn lại mở ở CỬA SỔ MỚI (iOS có nút Xong)',
  /window\.open\([\s\S]{0,160}?'_blank'\);/.test(chan),
);
check(
  'blob đi qua bảng chia sẻ của iOS',
  /shareBlob\(url/.test(chan) && /navigator\.share\(\{ files:/.test(src),
);
check(
  'không nhận cú bấm đã có người xử lý (ảnh -> lightbox)',
  /event\.defaultPrevented/.test(chan),
);

const vi = JSON.parse(fs.readFileSync(path.join(ROOT, 'dashboard/i18n/vi.json'), 'utf8'));
const en = JSON.parse(fs.readFileSync(path.join(ROOT, 'dashboard/i18n/en.json'), 'utf8'));
check(
  'câu báo lỗi có đủ hai thứ tiếng',
  !!vi['crender.ios_dl_fail'] && !!en['crender.ios_dl_fail'],
);
// (ghi nhận: bấm Tải về trong khung xem ảnh trên iPhone chỉ mở một trang mới). Ảnh lưu vào máy qua
// bảng chia sẻ của iOS ("Lưu hình ảnh"); bảng đó phải mở ngay trong cú bấm, nên ảnh được tải sẵn khi hiện lên.
const taiVe = src.slice(
  src.indexOf('const downloadShown = () =>'),
  src.indexOf('const downloadShown = () =>') + 900,
);
check(
  'iPhone: bấm Tải về mở bảng chia sẻ với ảnh đã tải sẵn (có nút Lưu hình ảnh)',
  /if \(isAppleMobile\(\) && preparedFile && preparedFile\.url === shownUrl && navigator\.share\)/.test(
    taiVe,
  ) && /navigator\.share\(\{ files: \[file\] \}\)/.test(taiVe),
);
check(
  'bảng chia sẻ gọi NGAY trong cú bấm, không đợi mạng',
  taiVe.indexOf('navigator.share') < taiVe.indexOf('createElement') &&
    !/fetch\(/.test(taiVe.slice(0, taiVe.indexOf('navigator.share'))),
);
check(
  'tự đóng bảng chia sẻ thì thôi; lỗi khác thì mở ảnh ở cửa sổ mới như cũ',
  /problem\.name === 'AbortError'\) return;/.test(taiVe) &&
    /window\.open\(viewUrl, '_blank'\)/.test(taiVe),
);
check(
  'ảnh đang xem được tải sẵn thành File, chỉ trên iOS, bỏ khi đã sang ảnh khác',
  /prepareShareFile\(shownUrl, shownName\);/.test(src) &&
    /url &&\s*isAppleMobile\(\) &&/.test(src) &&
    /if \(shownUrl !== url \|\| !data \|\| !data\.size\) return;/.test(src) &&
    /credentials: 'same-origin'/.test(src),
);
check(
  'đóng khung xem thì bỏ ảnh đã tải sẵn',
  /stepGallery = null;\s*preparedFile = null;/.test(src),
);
check(
  'tên file lưu luôn có đuôi ảnh',
  CR.lightboxFileName('bao-gia.png', 'image/png') === 'bao-gia.png' &&
    CR.lightboxFileName('raw', 'image/jpeg') === 'raw.jpg' &&
    CR.lightboxFileName('anh', 'image/webp') === 'anh.webp' &&
    CR.lightboxFileName('', '') === 'anh.jpg' &&
    CR.lightboxFileName('x.jpg?v=2', 'image/jpeg') === 'x.jpg',
);

console.log(fails.length ? '\nFAIL: ' + fails.join(', ') : '\nTat ca OK');
process.exit(fails.length ? 1 : 0);
