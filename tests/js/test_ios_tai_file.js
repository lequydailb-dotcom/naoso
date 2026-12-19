/* Trên iPhone, bấm tải một file không được biến cả app thành trang xem file của iOS.

       node tests/js/test_ios_tai_file.js

   Đã gặp: app được thêm ra màn hình chính iPhone, trong chat bấm "Tải ảnh PNG" thì toàn bộ app
   bị thay bằng trang "Open in Preview / More..." của iOS, không có nút Back, không quay lại
   Naota được. Lý do: link tải (<a download>, /files/raw, /files/zip) mở ngay trong cửa sổ hiện
   tại; máy tính và Android sẽ tải xuống, còn iOS lại mở trang xem file đè lên app.

   File này giữ chặt ba điều:
     1. nhận ra đúng mọi kiểu link tải, không nhận lầm link bình thường;
     2. nhận ra iPhone và iPad, kể cả iPad tự khai là Mac;
     3. bộ chặn được gắn ở pha capture và trên iOS không bao giờ để link tải mở trong cùng cửa sổ.
   Phần chạy trên trình duyệt thật đã kiểm bằng tay với Chromium giả lập iPhone (ghi trong PR).

   Không dùng ký tự gạch dài trong file. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');
const chatRenderPath = path.join(repoRoot, 'dashboard', 'chat-render.js');

const failures = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failures.push(label);
}

// Node 22 đã có sẵn `navigator` ở chế độ chỉ đọc, gán thường không có tác dụng nên phải
// định nghĩa lại thuộc tính.
function setNavigator(value) {
  Object.defineProperty(globalThis, 'navigator', { value, configurable: true, writable: true });
}
global.window = { location: { href: 'https://naota.example/', origin: 'https://naota.example' } };
setNavigator({ userAgent: '', platform: '', maxTouchPoints: 0 });
const chatRender = require(chatRenderPath);
const chatRenderSource = fs.readFileSync(chatRenderPath, 'utf8');

// Thẻ <a> giả chỉ đủ hai hàm mà laLinkTaiFile dùng. download = null nghĩa là không có thuộc tính.
function fakeAnchor(href, download) {
  const attributes = { href, download: download == null ? null : download };
  return {
    getAttribute: (name) => (Object.hasOwn(attributes, name) ? attributes[name] : null),
    hasAttribute: (name) => name === 'download' && download != null,
  };
}

// Phần 1: phân biệt link tải với link thường. [href, download, có phải link tải, mô tả]
const linkCases = [
  ['/files/raw?brain=brain&path=a.png&dl=1', '', true, 'link tải ảnh trong chat (<a download>)'],
  [
    '/files/raw?brain=brain&path=a.docx',
    null,
    true,
    'link /files/raw không có thuộc tính download',
  ],
  ['/files/zip?brain=brain&path=exports', null, true, 'tải nguyên thư mục (trang Tệp tin)'],
  ['/upload/raw?name=x.pdf', null, true, 'file vừa dán vào khung chat'],
  ['https://naota.example/files/raw?path=x.png', null, true, 'URL đầy đủ, cùng origin'],
  ['blob:https://naota.example/123', 'code.html', true, 'tải một khối code (blob)'],
  ['#open=wiki%2Fa.md', null, false, 'link mở trình sửa trong app'],
  ['https://google.com/files/raw?x=1', null, false, 'link ngoài có đường dẫn trùng'],
  ['/files/list?path=x', null, false, 'API liệt kê file, không phải tải'],
  ['blob:https://naota.example/9', null, false, 'blob không có download (ảnh xem trước)'],
];
for (const [href, download, isDownload, description] of linkCases) {
  const prefix = isDownload ? 'nhận là link tải: ' : 'không nhận lầm: ';
  check(prefix + description, chatRender.laLinkTaiFile(fakeAnchor(href, download)) === isDownload);
}

// Phần 2: nhận diện iOS theo user agent, platform và số điểm chạm.
function detectsIos(userAgent, platform, maxTouchPoints) {
  setNavigator({ userAgent, platform, maxTouchPoints });
  return chatRender.laIOS();
}
const MAC_UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)';
check(
  'iPhone được tính là iOS',
  detectsIos('Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)', 'iPhone', 5),
);
check('iPad tự khai là Mac vẫn được tính là iOS', detectsIos(MAC_UA, 'MacIntel', 5));
check('Mac thật không phải iOS', !detectsIos(MAC_UA, 'MacIntel', 0));
check(
  'Android không phải iOS (vẫn tải thẳng như trước)',
  !detectsIos('Mozilla/5.0 (Linux; Android 14)', 'Linux armv8l', 5),
);

// Phần 3: bộ chặn nằm đúng chỗ và gắn đúng pha.
const guardBlock = chatRenderSource.slice(
  chatRenderSource.indexOf('const appleDownload = (event) => {'),
  chatRenderSource.indexOf('const taskBoxClicked'),
);
check('chat-render.js có bộ chặn tải file cho iPhone', guardBlock.length > 500);
check(
  'gắn ở pha CAPTURE, chạy trước các handler khác',
  /document\.addEventListener\('click', appleDownload, true\);/.test(chatRenderSource),
);
const guardPatterns = [
  [
    'chỉ hoạt động trên iOS',
    /if \(!isAppleMobile\(\) \|\| event\.defaultPrevented \|\| !isPlainClick\(event\)\) return;/,
  ],
  ['chặn việc mở trong cùng cửa sổ', /event\.preventDefault\(\);/],
  ['ảnh trong chat mở bằng lightbox ngay trong app', /openOverlay\(viewUrl, fileName\)/],
  ['các file khác mở ở CỬA SỔ MỚI (iOS có nút Xong)', /window\.open\([\s\S]{0,160}?'_blank'\);/],
];
for (const [label, pattern] of guardPatterns) check(label, pattern.test(guardBlock));
check(
  'blob được chuyển qua bảng chia sẻ của iOS',
  /shareBlob\(url/.test(guardBlock) && /navigator\.share\(\{ files:/.test(chatRenderSource),
);
check(
  'bỏ qua cú bấm đã có handler khác xử lý (ảnh đi lightbox)',
  /event\.defaultPrevented/.test(guardBlock),
);

const readDictionary = (lang) =>
  JSON.parse(fs.readFileSync(path.join(repoRoot, 'dashboard/i18n/' + lang + '.json'), 'utf8'));
const viStrings = readDictionary('vi');
const enStrings = readDictionary('en');
check(
  'câu báo lỗi có cả tiếng Việt và tiếng Anh',
  !!viStrings['crender.ios_dl_fail'] && !!enStrings['crender.ios_dl_fail'],
);

// Ghi nhận: trên iPhone, bấm Tải về trong khung xem ảnh chỉ mở ra một trang mới. Muốn lưu ảnh
// vào máy phải qua bảng chia sẻ của iOS ("Lưu hình ảnh"), và bảng đó phải mở ngay trong cú bấm,
// vì vậy ảnh được tải trước lúc hiện lên.
const saveStart = chatRenderSource.indexOf('const downloadShown = () =>');
const saveHandler = chatRenderSource.slice(saveStart, saveStart + 900);
check(
  'iPhone: bấm Tải về mở bảng chia sẻ với ảnh đã tải sẵn (có nút Lưu hình ảnh)',
  /if \(isAppleMobile\(\) && preparedFile && preparedFile\.url === shownUrl && navigator\.share\)/.test(
    saveHandler,
  ) && /navigator\.share\(\{ files: \[file\] \}\)/.test(saveHandler),
);
const shareIndex = saveHandler.indexOf('navigator.share');
check(
  'bảng chia sẻ được gọi ngay trong cú bấm, không chờ mạng',
  shareIndex < saveHandler.indexOf('createElement') &&
    !/fetch\(/.test(saveHandler.slice(0, shareIndex)),
);
check(
  'người dùng tự đóng bảng thì dừng; lỗi khác thì mở ảnh ở cửa sổ mới như trước',
  /problem\.name === 'AbortError'\) return;/.test(saveHandler) &&
    /window\.open\(viewUrl, '_blank'\)/.test(saveHandler),
);
check(
  'ảnh đang xem được tải trước thành File, chỉ trên iOS, bỏ đi khi đã chuyển ảnh khác',
  /prepareShareFile\(shownUrl, shownName\);/.test(chatRenderSource) &&
    /url &&\s*isAppleMobile\(\) &&/.test(chatRenderSource) &&
    /if \(shownUrl !== url \|\| !data \|\| !data\.size\) return;/.test(chatRenderSource) &&
    /credentials: 'same-origin'/.test(chatRenderSource),
);
check(
  'đóng khung xem thì xoá ảnh đã tải sẵn',
  /stepGallery = null;\s*preparedFile = null;/.test(chatRenderSource),
);

// [tên gốc, kiểu MIME, tên file mong đợi]
const fileNameCases = [
  ['bao-gia.png', 'image/png', 'bao-gia.png'],
  ['raw', 'image/jpeg', 'raw.jpg'],
  ['anh', 'image/webp', 'anh.webp'],
  ['', '', 'anh.jpg'],
  ['x.jpg?v=2', 'image/jpeg', 'x.jpg'],
];
check(
  'tên file lưu ra luôn có đuôi ảnh',
  fileNameCases.every(
    ([name, mime, expected]) => chatRender.lightboxFileName(name, mime) === expected,
  ),
);

console.log(failures.length ? '\nFAIL: ' + failures.join(', ') : '\nTat ca OK');
process.exit(failures.length ? 1 : 0);
