/* Nhãn engine+model ở đỉnh khung chat đã được gỡ, cùng toàn bộ phần mã chỉ sống để nuôi nó.

       node tests/js/test_bo_badge_engine.js

   Anh Vương thấy dòng đó thừa vì dưới ô chat đã có thanh model, và muốn lấy chỗ cho tính năng
   sắp ra.

   Chỉ xoá thẻ HTML thì còn sót cả chuỗi chạy không: refreshEngineBadge() vẫn gọi /settings mỗi
   lần đổi model để ghi vào node đã mất, MutationObserver vẫn canh một node null, trang Trò
   chuyện vẫn giữ ô phản chiếu trống. Test này bắt phải dọn sạch hết.

   Có điều thông tin không được mất. Nhãn cũ cho biết engine+model máy chủ đã thật sự dùng, còn
   thanh model chỉ cho biết model đang chọn trong cài đặt. Bình thường hai cái trùng nhau, nhưng
   lệch đúng lúc quan trọng: model chính quá tải và Naota chuyển sang model dự phòng. Vì vậy
   thông tin đó chuyển xuống dòng nhỏ dưới mỗi câu trả lời, cạnh mức token. Chỗ mới còn đúng
   hơn, vì nhãn cũ chỉ nói về lượt cuối nên cuộn lên những tin cũ là thấy sai. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const fromDashboard = (...parts) =>
  fs.readFileSync(path.join(repoRoot, 'dashboard', ...parts), 'utf8');

const indexHtml = fromDashboard('index.html');
const appJs = fromDashboard('app.js');
const consoleJs = fromDashboard('console.js');
const pickerJs = fromDashboard('model-picker.js');
const viDict = JSON.parse(fromDashboard('i18n', 'vi.json'));
const enDict = JSON.parse(fromDashboard('i18n', 'en.json'));

const failed = [];
function check(label, passed, detail) {
  const extra = !passed && detail ? '  [' + detail + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + extra);
  if (!passed) failed.push(label);
}

const firstMatch = (text, pattern) => (text.match(pattern) || [])[0];

// Phần 1: thẻ HTML và CSS của nhãn không còn.
check('index.html hết #engineBadge', !/engineBadge/.test(indexHtml));
check('style.css hết .engine-badge', !/\.engine-badge/.test(fromDashboard('style.css')));
check('console.css hết luật riêng của nhãn', !/engine-badge/.test(fromDashboard('console.css')));

// Phần 2: chuỗi cập nhật nhãn bị gỡ trọn.
// Không có ENGINE_LABEL ở đây: đó là bảng tên provider mà dòng nhỏ dưới mỗi tin đang dùng.
// Mất bảng thì dòng đó hiện id thô kiểu "anthropic-cli".
for (const name of ['setEngineBadge', 'refreshEngineBadge', '_mainProviderModel']) {
  check('app.js hết ' + name, !new RegExp('\\b' + name + '\\b').test(appJs));
}
check(
  'không file nào còn gọi refreshEngineBadge qua window',
  !/refreshEngineBadge/.test(consoleJs) && !/refreshEngineBadge/.test(pickerJs),
);

// Phần 3: ô phản chiếu ở trang Trò chuyện và observer canh nó.
check('console.js hết #cpEngine', !/cpEngine/.test(consoleJs));
check('console.js hết CSS .cp-engine', !/\.cp-engine\b/.test(consoleJs));
// Observer canh một node đã xoá không báo lỗi, chỉ không bao giờ chạy; người đọc sau lại tưởng
// nhãn vẫn được đồng bộ.
check('không còn MutationObserver canh nhãn', !/_chatEngObs/.test(consoleJs));
// Tiêu đề tĩnh "Trò chuyện với Naota" cũng đã gỡ khỏi thanh; chỗ đó nay thuộc chip project
// (xem tests/js/test_khung_project.js).
check('thanh trang Trò chuyện không còn tiêu đề tĩnh', !/cp-title/.test(consoleJs));

// Phần 4: từ điển không giữ khoá không ai dùng.
check('vi.json hết khoá chat.engine_badge', viDict['chat.engine_badge'] === undefined);
check('en.json hết khoá chat.engine_badge', enDict['chat.engine_badge'] === undefined);

// Phần 5: thanh model là lý do gỡ nhãn, nên nó phải còn và trang Trò chuyện vẫn dùng nó.
check('index.html còn thanh model', /id="modelBar"/.test(indexHtml));
check(
  'trang Trò chuyện vẫn mượn thanh model',
  /CHAT_NODE_IDS = \[[^\]]*['"]modelBar['"]/.test(consoleJs),
  firstMatch(consoleJs, /CHAT_NODE_IDS = \[[^\]]*\]/),
);

// Phần 6: engine+model thật chuyển xuống dòng nhỏ dưới mỗi tin.
const ctxLine = (appJs.match(/function drawContextLine[\s\S]*?\n\}/) || [''])[0];
check('có hàm drawContextLine', ctxLine.length > 200);
check('dòng nhỏ có engine', /pkt\.engine/.test(ctxLine), ctxLine.slice(0, 120));
check('dòng nhỏ có model, rút gọn cho vừa', /shortModelName\(pkt\.model\)/.test(ctxLine), ctxLine);
check(
  'tên provider lấy từ bảng, không in id thô',
  /ENGINE_LABEL\[pkt\.engine\] \|\| pkt\.engine/.test(ctxLine),
  ctxLine,
);
check('app.js còn bảng ENGINE_LABEL', /const ENGINE_LABEL = \{/.test(appJs));
// Dòng nhỏ bị rút gọn, nên tên model đầy đủ chỉ còn ở tooltip. Câu tooltip nằm trong từ điển,
// nên kiểm cả hai: app.js gọi đúng khoá và nối tên model đầy đủ, vi.json giữ đúng câu.
check(
  'tooltip nói đây là model thật đã chạy, kèm tên đầy đủ',
  /window\.t\('app\.ctx_engine'/.test(ctxLine) &&
    /': ' \+ pkt\.model/.test(ctxLine) &&
    (viDict['app.ctx_engine'] || '').includes('Model THẬT đã chạy lượt này'),
  ctxLine,
);
// Engine và ctx_path tới từ hai chỗ khác nhau trong payload. Điều kiện cũ `!data.ctx_path`
// làm mất luôn phần engine khi payload thiếu ctx_path.
check(
  'thiếu ctx_path mà có engine thì dòng vẫn hiện',
  /!\(pkt\.ctx_path \|\| pkt\.engine\)/.test(ctxLine),
  ctxLine.slice(0, 260),
);
// Lớp "saved" tô màu tiết kiệm token; không có ctx_path mà vẫn tô là báo sai.
check(
  'không có ctx_path thì không tô lớp saved',
  /pkt\.ctx_path && !existing \? ' saved' : ''/.test(ctxLine),
  ctxLine,
);

// Phần 7: số phiên bản trong index.html tăng để trình duyệt lấy file mới.
check(
  'index.html tăng số phiên bản app.js',
  /app\.js\?v=(99|\d{3,})/.test(indexHtml),
  firstMatch(indexHtml, /app\.js\?v=\d+/),
);
check(
  'index.html tăng số phiên bản console.js',
  /console\.js\?v=(12[4-9]|1[3-9]\d|[2-9]\d\d)/.test(indexHtml),
  firstMatch(indexHtml, /console\.js\?v=\d+/),
);

console.log();
if (failed.length) {
  console.log('FAIL ' + failed.length + ': ' + failed.join('; '));
  process.exit(1);
}
console.log('Tất cả xanh.');
