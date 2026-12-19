/* Khung chat tải tin dần, và phân trang ở trang Kỹ năng.

       node tests/js/test_chat_tai_dan.js

   Hai chuyện ở chung một file vì là một bài: danh sách dài thì đừng đổ ra hết một lần.

   Khung chat có ba chỗ dễ sai, và sai chỗ nào cũng không có báo lỗi:

   1. Chèn tin cũ lên trên mà không chặn cuộn: appendUserMessage/appendNaotaMessage quen tay gọi
      scrollBottom, nên chèn xong là màn hình trượt thẳng xuống đáy. Người đang đọc giữa cuộc bị
      kéo đi mà không biết vì sao.

   2. Giữ vị trí cuộn phải tính theo ĐÁY khung (scrollHeight - scrollTop), không theo scrollTop.
      Phần mới chèn nằm phía trên, nên scrollTop cũ đã trỏ sang chỗ khác.

   3. Mồi tải tin chỉ được chèn khi còn tin cũ. `.transcript:empty::after` là câu mời "Nói hoặc gõ
      để bắt đầu"; có một node con nằm thường trực thì câu đó lặng lẽ biến mất. app.js đã ghi đúng
      bẫy này cho #newMsgBtn, chat-marks.js cũng vậy.

   Phần trang Kỹ năng canh chuyện chép khối: repo có sẵn pager() dùng chung cho nhật ký loop,
   trang Tự học và trang Tiết kiệm. Viết thêm bản thứ hai cho Kỹ năng thì lần sửa đầu đã lệch. */
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const readDashboard = (file) => fs.readFileSync(path.join(dashboardDir, file), 'utf8');
const appSrc = readDashboard('app.js');
const consoleSrc = readDashboard('console.js');
const studioSrc = readDashboard('studio.js');
const styleSrc = readDashboard('style.css');
const viStrings = JSON.parse(readDashboard('i18n/vi.json'));
const enStrings = JSON.parse(readDashboard('i18n/en.json'));

const failures = [];
const check = (label, passed) => {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failures.push(label);
};
const appHas = (pattern) => pattern.test(appSrc);
const appContains = (text) => appSrc.indexOf(text) !== -1;

// ===== A. Khung chat chỉ dựng phần đuôi cuộc trò chuyện =====
check(
  'mở hội thoại cũ có kèm limit, không kéo về cả cuộc',
  appHas(/\/sessions\/\$\{encodeURIComponent\(sessId\)\}\?limit=\$\{MSGS_PER_PAGE\}/),
);
check('số tin mỗi lượt là một hằng số', appHas(/const MSGS_PER_PAGE = \d+;/));
check(
  'dựng xong vẫn cuộn xuống đáy',
  appHas(
    /stickToBottom\(true\);\s*\n\s*pinBottom\(token\);\s*\n\s*syncBusyUi\(\);\s*\n\s*if \(isUpdate\) return;\s*\n\s*announceSessions\('open'\);/,
  ),
);
// Đặt scrollTop một lần là chưa đủ: thanh mốc hội thoại chèn vào làm lề phải hiện ra, bong bóng
// xuống dòng, ảnh tải xong lại đẩy chiều cao. Đo trên cuộc 120 tin: mở xong còn cách đáy 174px,
// câu trả lời mới nhất bị cắt. Vì thế phải ghim đáy thêm một quãng ngắn.
check(
  'ghim đáy qua vài nhịp vẽ, vì khung còn cao lên sau khi mở',
  appHas(/function pinBottom\(token, holdMs\)/) && appHas(/requestAnimationFrame\(beat\)/),
);
check(
  'người dùng tự cuộn là nhả ghim ngay',
  appHas(/addEventListener\('wheel', releaseHold/) && appHas(/addEventListener\('touchmove', releaseHold/),
);
check(
  'đổi sang hội thoại khác cũng nhả ghim',
  appHas(/if \(quit \|\| token !== openCounter\)/),
);
// Con trỏ lấy từ tin đầu của khúc đang hiện, tức tin cũ nhất trên màn hình.
check(
  'nhớ con trỏ (ts, id) của tin cũ nhất đang hiện',
  appHas(/ts: list\[0\]\.ts,\s*id: list\[0\]\.id,\s*con: !!session\.has_more/),
);

// ===== B. Cuộn lên đầu thì tải tiếp =====
check('có hàm tải khúc tin cũ hơn', appHas(/async function loadEarlierMsgs\(\)/));
check(
  'gọi đường /messages kèm cặp con trỏ',
  appContains('/messages?limit=') && appContains('before_ts=') && appContains('before_id='),
);
check(
  'IntersectionObserver tự tải khi cuộn chạm đầu khung',
  appHas(/new IntersectionObserver\(/) && appHas(/root: chatArea/),
);
check(
  'trình duyệt không có IntersectionObserver thì còn nút bấm tay',
  appHas(/typeof IntersectionObserver !== 'function'/),
);
// Bẫy số 1.
check(
  'có cờ chặn cuộn trong lúc chèn tin cũ',
  appHas(/let olderAnchor = null,\s*insertingOlder = false(,\s*buildingBatch = false)?;/),
);
// Dựng cả cuộc (lúc mở, lúc F5) cũng giữ cuộn, rồi cuộn một lần: một lần layout thay vì mỗi bong
// bóng một lần.
check(
  'dựng cả cuộc chat chỉ cuộn một lần ở cuối',
  appHas(/buildingBatch = true;\s*\n\s*try \{\s*outsideAlpine\(\(\) =>\s*list\.forEach\(/) &&
    appHas(/finally \{\s*buildingBatch = false;\s*\}/),
);

// scrollBottom đi qua chat-scroll.js; khi suspended() báo đang chèn tin cũ thì nó không cuộn.
// Chạy thật: lúc đang chèn thì scrollTop đứng yên, chèn xong thì xuống đáy.
const chatScroll = require(path.join(dashboardDir, 'chat-scroll.js'));
const fakeArea = {
  scrollHeight: 2000,
  clientHeight: 400,
  scrollTop: 100,
  addEventListener() {},
  querySelector: () => null,
};
const fakeNewMsgButton = {
  parentNode: null,
  classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
  setAttribute() {},
  addEventListener() {},
};
let insertingOlder = true;
const scroller = chatScroll.attach(fakeArea, {
  button: fakeNewMsgButton,
  win: {},
  suspended: () => insertingOlder,
});
scroller.toBottom(true);
const stayedPut = fakeArea.scrollTop === 100;
insertingOlder = false;
scroller.toBottom(true);
check(
  'scrollBottom bỏ qua khi đang chèn tin cũ',
  appHas(/suspended: \(\) => insertingOlder( \|\| buildingBatch)?,/) &&
    appHas(/function stickToBottom\(forced\) \{\s*scrollCtl\.toBottom\(forced\);\s*\}/) &&
    stayedPut &&
    fakeArea.scrollTop === 2000,
);
check(
  'chatAppend chèn trước cái neo nếu có neo',
  appHas(/chatArea\.insertBefore\(elm, olderAnchor \|\| newMsgButton\)/),
);
// Bẫy số 2.
check(
  'giữ vị trí cuộn tính theo đáy khung, không theo scrollTop',
  appHas(/const distFromBottom = chatArea\.scrollHeight - chatArea\.scrollTop;/) &&
    appHas(/chatArea\.scrollTop = chatArea\.scrollHeight - distFromBottom;/),
);
check(
  'đặt lại vị trí cuộn sau khi dựng lại mồi, không phải trước',
  appContains(
    'showOlderPrompt();\n\t\tchatArea.scrollTop = chatArea.scrollHeight - distFromBottom;',
  ),
);
// Đổi phiên giữa chừng thì khúc tin vừa về thuộc cuộc khác.
check(
  'khúc tin về muộn sau khi đổi phiên thì bỏ',
  appHas(/oldestMsgEl !== snap \|\| snap\.sid !== activeSid/),
);
check(
  'không cho hai lượt tải chồng lên nhau',
  appHas(/if \(!snap \|\| !snap\.con \|\| snap\.dangTai\) return;/),
);
// Bẫy số 3.
check('chỉ chèn mồi khi còn tin cũ', appHas(/if \(!oldestMsgEl \|\| !oldestMsgEl\.con\) return;/));
check('mở hội thoại mới thì dọn mồi và con trỏ', appHas(/oldestMsgEl = null;\s*removeOlderPrompt\(\);/));
// Neo theo bong bóng đầu tiên, không theo firstChild: đầu khung còn có những thứ dán sẵn (thanh
// mốc hội thoại) cần đứng đầu, chen lên trước là đẩy chúng khỏi chỗ.
check(
  'mồi neo vào bong bóng đầu tiên, không phải firstChild',
  appHas(/function chatTop\(\)/) &&
    appHas(/return chatArea\.querySelector\('\.msg'\);/) &&
    !appHas(/chatTop[\s\S]{0,200}chatArea\.firstChild/),
);

// ===== C. Qua được F5 =====
check(
  'con trỏ tin cũ được lưu vào localStorage',
  appHas(/tinCu: oldestMsgEl && chatLog\.length <= 200/),
);
check('khôi phục phiên thì dựng lại mồi', appHas(/oldestMsgEl = str\.tinCu && activeSid/));

// ===== D. Chữ hiển thị và CSS =====
for (const key of ['app.older_load', 'app.older_loading']) {
  check('chuỗi ' + key + ' có ở cả vi và en', !!viStrings[key] && !!enStrings[key]);
}
check('chuỗi tiếng Việt có dấu', /[ăâêôơưđáàảãạ]/i.test(viStrings['app.older_load']));
check(
  'có CSS cho mồi tải tin cũ',
  styleSrc.indexOf('.older-seed') !== -1 && styleSrc.indexOf('.older-btn') !== -1,
);

// ===== E. Trang Kỹ năng phân trang bằng chính pager() sẵn có =====
check(
  'console.js đưa pager ra cho module khác dùng',
  /window\.NaotaPager = pager;/.test(consoleSrc),
);
check('pager nhận cả Node lẫn chuỗi HTML', /if \((\w+) && \1\.nodeType\)/.test(consoleSrc));
check(
  'trang Kỹ năng gọi pager chung, không tự viết bản khác',
  /window\.NaotaPager\(holder, shown, SKILLS_PER_PAGE, cardsFor[,)]/.test(studioSrc),
);
// Bật/tắt skill ở trang 3 từng nhảy về trang 1 vì pager giữ số trang trong biến cục bộ. Giờ
// trang Kỹ năng truyền trang đang xem vào và nhận lại mỗi khi lật.
check(
  'trang Kỹ năng nhớ trang đang xem thông qua pager',
  /page: skillView\.page,\s*onPage: \(page\) => \{\s*skillView\.page = page;\s*\}/.test(studioSrc),
);
check('số skill mỗi trang là một hằng số', /const SKILLS_PER_PAGE = \d+;/.test(studioSrc));
check(
  'thẻ skill là hàm riêng để trang nào cũng dựng lại được',
  /function skillCard\(skill\) \{/.test(studioSrc) &&
    /for \(const skill of slice\) fragment\.appendChild\(skillCard\(skill\)\)/.test(studioSrc),
);
// Chọn tất cả phải lấy cả danh sách đang lọc chứ không chỉ trang đang hiện. Bài học đã ghi ở
// test_chon_skill_va_phan_trang.js: lọc xong mà đọc trạng thái từ DOM là mất tick.
check(
  'Chọn tất cả vẫn lấy cả danh sách đang lọc, không chỉ trang đang hiện',
  /const slugs = exportableSlugs\(visibleSkills\(\)\);/.test(studioSrc) &&
    /skills\.filter\(\(skill\) => !skill\.system\)\.map\(\(skill\) => skill\.slug\)/.test(studioSrc),
);
check(
  'lật trang thì tick được lấy lại từ Set',
  /box\.checked = picked\[kind\]\.has\(slug\);/.test(studioSrc),
);
check(
  'hàng phân trang trong danh sách skill căn giữa',
  /\.sk2-list \.nt-pager\{justify-content:center\}/.test(studioSrc),
);

console.log('');
if (failures.length) {
  console.log('ĐỎ ' + failures.length + ' mục');
  process.exit(1);
}
console.log('Tất cả xanh.');
