/* Hòm thư tải dần: danh sách theo trang, khung tin tải 40 tin mới nhất và kéo lên để xem thêm.

       node tests/js/test_hoi_thoai_tai_dan.js

   Ghi nhận: "cơ chế tải lùi những tin gần nhất, lướt lên cùng thì tải thêm để đỡ lag máy người xem tin". Trước đó nhịp 5 giây tải lại 200 tin rồi
   vẽ lại toàn bộ khung (kéo người đang đọc tin cũ về đầu mỗi khi có tin mới), và danh sách cố định 60 dòng, hiện "60+" mà không tải thêm được.

   Những chỗ hỏng lặng lẽ mà file này khoá lại (cùng các bẫy đã ghi ở test_chat_tai_dan.js cho khung chat chính):

   1. GIỮ CHỖ ĐANG ĐỌC KHI CHÈN TIN CŨ LÊN ĐẦU. Phải đo theo ĐÁY khung (scrollHeight - scrollTop), không theo scrollTop: phần chèn nằm phía trên nên scrollTop
      cũ trỏ vào một chỗ khác hẳn.
   2. NHỊP CHỈ HỎI TIN MỚI HƠN TIN CUỐI, rồi CHÈN vào cuối. Vẽ lại cả khung thì mất chỗ đọc và tốn máy. Hai lượt hỏi chồng nhau không được chèn trùng một tin.
   3. PHẦN ĐẦU KHUNG VẪN PHẢI CẬP NHẬT khi thứ nó phụ thuộc đổi (chế độ Tự động/Tôi trả lời, bot chạy hay tắt, lý do bot im, tin cuối do ai gửi), và
      người gọi ép được bằng `_dauVetTin = ""`. Nếu không nút "Trả lời giúp tin này" kẹt ở trạng thái cũ.
   4. KHÔNG TỰ TẢI HẾT KHI KHUNG ĐANG ẨN. Chiều cao 0 (khung ẩn, chưa đo) thì "chưa đủ cao để cuộn" luôn đúng và vòng tự tải kéo về cả nghìn tin.
   5. DÙNG SỰ KIỆN CUỘN, KHÔNG DÙNG IntersectionObserver: callback của nó bị trình duyệt hoãn khi khung không được vẽ, sự kiện cuộn thì luôn tới.
*/
const fs = require('fs');
const path = require('path');
const root = path.join(__dirname, '..', '..');
const read = (p) => fs.readFileSync(path.join(root, p), 'utf8');
const CV = read('dashboard/conversations.js');
const CSS = read('dashboard/console.css');
const SRV = read('server/routes/conversations.py');
const VI = JSON.parse(read('dashboard/i18n/vi.json'));
const EN = JSON.parse(read('dashboard/i18n/en.json'));

let fails = [];
function check(name, cond, extra) {
  console.log(
    (cond ? 'ok   ' : 'FAIL ') + name + (cond || extra === undefined ? '' : '  [' + extra + ']'),
  );
  if (!cond) fails.push(name);
}

// ---- 1. danh sách theo trang ----
check(
  'trang 40 dòng, nhịp làm mới tối đa 200 dòng đầu',
  /var LIST_PAGE = 40;/.test(CV) && /var MAX_TICK_ROWS = 200;/.test(CV),
);
check(
  'một hàm dựng URL dùng chung cho trang đầu và trang kế (cùng bộ lọc, tìm kiếm, tài khoản)',
  /function listUrl\(count, skip\)/.test(CV) &&
    /'&offset=' \+ skip/.test(CV) &&
    /listUrl\(rowCount, 0\)/.test(CV) &&
    /listUrl\(LIST_PAGE, _items\.length\)/.test(CV),
);
check(
  'nhịp hỏi lại đúng số dòng người dùng đã tải, phần sâu hơn giữ nguyên',
  /var rowCount = quiet \? Math\.min\(MAX_TICK_ROWS, LIST_PAGE \* _listPages\) : LIST_PAGE;/.test(
    CV,
  ) &&
    /var tail = quiet \? _items\.slice\(rowCount\) : \[\];/.test(CV) &&
    /_items = head\.concat\(tail\);/.test(CV),
);
check(
  'đổi bộ lọc hoặc gõ tìm (không phải nhịp) thì về trang đầu và cuộn lên đầu',
  /if \(!quiet\) \{\s*_listPages = 1;\s*listEl\.scrollTop = 0;\s*\}/.test(CV),
);
check(
  'tải trang kế không hiện trùng dòng (có hội thoại mới chen lên đầu làm dòng bị đẩy qua trang)',
  /_items\.forEach\(function \(conv\) \{\s*seen\[conv\.id\] = true;\s*\}\)/.test(CV) &&
    /added\.filter\(function \(conv\) \{\s*return !seen\[conv\.id\];\s*\}\)/.test(CV),
);
check(
  'chỉ một lượt tải trang kế chạy một lúc',
  /if \(_listLoading \|\| !_listHasMore \|\| !_host\) return;/.test(CV),
);
check(
  'nút Xem thêm ở cuối khi còn trang sau',
  /<div class="ht-more"><button type="button" class="s-btn-ghost ht-more-b">/.test(CV) &&
    /_listHasMore\s*\? '<div class="ht-more">/.test(CV),
);
check(
  'CANARY: tự tải bằng SỰ KIỆN CUỘN gần đáy, KHÔNG dùng IntersectionObserver',
  /listEl\.onscroll = function \(\) \{\s*if \(_listHasMore && listEl\.scrollHeight - listEl\.scrollTop - listEl\.clientHeight < 240\)\s*loadMore\(\);\s*\};/.test(
    CV,
  ) && !/new IntersectionObserver/.test(CV),
);
check(
  'CANARY: tự lấp đầy chỉ khi khung ĐÃ ĐO ĐƯỢC (clientHeight > 0)',
  /_listHasMore && listEl\.clientHeight > 0 && listEl\.scrollHeight <= listEl\.clientHeight \+ 40/.test(
    CV,
  ),
);
check(
  'còn trang sau thì có nút Xem thêm ở cuối danh sách, không còn mốc cứng 60+',
  /_listHasMore\s*\? '<div class="ht-more">/.test(CV) && !/LIST_PAGE \+ ["']\+["']/.test(CV),
);

// ---- 2. khung tin: 40 tin mới nhất, nhịp chỉ hỏi phần mới ----
check(
  'mở hội thoại lấy 40 tin mới nhất (không còn limit=200 cho mọi nhịp)',
  /var MSG_PAGE = 40;/.test(CV) &&
    /'limit=' \+ MSG_PAGE/.test(CV) &&
    !/messages\?limit=200["']/.test(CV),
);
check(
  'CANARY: đã có tin thì nhịp chỉ hỏi tin MỚI hơn tin cuối (after=)',
  /'after=' \+ _msgs\[_msgs\.length - 1\]\.id \+ '&limit=200'/.test(CV),
);
check(
  'hai lượt hỏi chồng nhau không chèn trùng: chỉ nhận tin mới hơn tin cuối THẬT lúc ghép',
  /var lastId = _msgs\.length \? _msgs\[_msgs\.length - 1\]\.id : 0;/.test(CV) &&
    /filter\(function \(msg\) \{\s*return msg\.id > lastId;\s*\}\)/.test(CV),
);
check(
  'mở hội thoại khác thì bỏ hết tin cũ trong bộ nhớ và tải lại từ tin mới nhất',
  /_msgs = \[\];\s*_olderLeft = false;\s*_olderLoading = false;\s*_headSig = '';/.test(CV),
);
check(
  'CANARY: chỉ vẽ lại phần đầu khung khi chữ ký đổi, hoặc bị ép bằng _threadSig = ""',
  /if \(firstLoad \|\| !_threadSig \|\| metaNow !== _headSig \|\| !threadEl\.querySelector\('\.ht-msgs'\)\)/.test(
    CV,
  ) && /if \(incoming\.length && !privOn\(_conv\)\) appendMessages\(incoming\);/.test(CV),
);
check(
  'chữ ký gồm mọi thứ phần đầu khung phụ thuộc (chế độ, bot chạy, lý do im, tin cuối do ai gửi)',
  /function metaSig\(\)/.test(CV) &&
    /conv\.mode,\s*conv\.bot_id,\s*conv\.bot_name/.test(CV) &&
    /_silence,\s*_running,\s*lastMsg\.sender_type/.test(CV),
);
check(
  "chèn tin mới trước dòng 'Bot im', và chỉ trượt theo khi người đọc đang ở đáy",
  /silentLine\.insertAdjacentHTML\('beforebegin', markup\)/.test(CV) &&
    /var atBottom = msgsEl\.scrollHeight - msgsEl\.scrollTop - msgsEl\.clientHeight < 80;\s*\n\s*var markup = incoming\.map\(renderMessage\)/.test(
      CV,
    ) &&
    /if \(atBottom\) msgsEl\.scrollTop = msgsEl\.scrollHeight;/.test(CV),
);
check(
  'vẽ lại cả khung khi cần thì giữ nguyên chỗ đang đọc (đo theo đáy), không kéo về đầu',
  /var fromBottom = scroller \? scroller\.scrollHeight - scroller\.scrollTop : 0;/.test(CV) &&
    /else if \(scroller\) msgsEl\.scrollTop = msgsEl\.scrollHeight - fromBottom;/.test(CV),
);

// ---- 3. kéo lên tải tin cũ ----
check(
  'kéo gần đầu khung hoặc bấm nút thì tải 40 tin cũ hơn theo con trỏ before',
  /msgsEl\.onscroll = function \(\) \{\s*if \(_olderLeft && msgsEl\.scrollTop < 120\) loadOlder\(\);\s*\};/.test(
    CV,
  ) &&
    /'\/messages\?before=' \+ _msgs\[0\]\.id \+ '&limit=' \+ MSG_PAGE/.test(CV) &&
    /class="ht-older"/.test(CV),
);
check(
  'CANARY: chèn tin cũ lên đầu rồi giữ chỗ bằng cách đo theo ĐÁY khung',
  /var fromBottom = msgsNow\.scrollHeight - msgsNow\.scrollTop;/.test(CV) &&
    /msgsNow\.scrollTop = msgsNow\.scrollHeight - fromBottom;/.test(CV) &&
    /insertAdjacentHTML\(\s*'afterbegin',\s*olderBtnHtml\(\) \+ older\.map\(renderMessage\)\.join\(''\),?\s*\)/.test(
      CV,
    ),
);
check(
  'chỉ một lượt tải tin cũ chạy một lúc, và bỏ kết quả nếu đã sang hội thoại khác',
  /if \(_olderLoading \|\| !_olderLeft \|\| !_chon \|\| !_msgs\.length \|\| !_host\) return;/.test(
    CV,
  ) &&
    /if \(_chon !== convId \|\| privOn\(_conv\)\) \{\s*_olderLoading = false;\s*return;\s*\}/.test(
      CV,
    ),
);
check(
  'tin còn ngắn chưa cuộn được thì tải tiếp, nhưng CANARY: chỉ khi khung đã đo được',
  /_olderLeft && msgsEl\.clientHeight > 0 && msgsEl\.scrollHeight <= msgsEl\.clientHeight \+ 40\)\s*loadOlder\(\)/.test(
    CV,
  ) &&
    /hasMore =\s*_olderLeft &&\s*msgsNow\.clientHeight > 0 &&\s*msgsNow\.scrollHeight <= msgsNow\.clientHeight \+ 40;/.test(
      CV,
    ),
);
check(
  'hết tin cũ thì nút biến mất (has_more do server báo)',
  /_olderLeft = !!data\.has_more && older\.length > 0;/.test(CV) &&
    /_olderLeft = !!data\.has_more;/.test(CV),
);

// ---- 4. server ----
check(
  'server có after và has_more',
  /def conversations_messages\(\s*conv_id: int, limit: int = 100, before: int = 0, after: int = 0[,)]/.test(
    SRV,
  ) &&
    /'has_more':/.test(SRV) &&
    /co_tin_cu\(conv_id, msgs\[0\]\['id'\]\)/.test(SRV),
);
check(
  'lý do bot im tính trên tin cuối THẬT của cuộc chat, không phải phần trả về',
  /opening = not polling and not before/.test(SRV) &&
    /tail = msgs if opening else conversations\.tin_nhan\(conv_id, limit=1\)/.test(SRV),
);
check(
  'trang thứ hai của danh sách không tính lại số đếm',
  /if offset > 0:/.test(SRV) && /return \{'ok': True, 'items': items\}/.test(SRV),
);

// ---- 4b. mở hội thoại phản hồi ngay (chủ dự án 04/11/2026: "ấn sang nó không kiểu phản hồi ngay") ----
check(
  'đánh dấu đã đọc đi chung lượt lấy tin (read=1), không còn một lượt POST /read riêng chặn trước',
  /read: int = 0\s*\)/.test(SRV) &&
    /if read and not conversations\.danh_dau_da_doc\(conv_id\):/.test(SRV) &&
    /\(markRead \? '&read=1' : ''\)/.test(CV) &&
    /await loadThread\(false, true\);/.test(CV) &&
    !/\/read['"], \{\s*method: ['"]POST['"]\s*\}\);\s*\} catch \(\w*\) \{\}\s*await loadThread/.test(
      CV,
    ),
);
check(
  'bấm một dòng chỉ dời chỗ tô sáng, không vẽ lại cả danh sách',
  /function markRow\(convId\)/.test(CV) &&
    /markRow\(convId\);/.test(CV) &&
    !/thread-on['"]\);\s*drawList\(\);/.test(CV),
);
check(
  'quay lại cuộc đã mở: hiện ngay từ bộ nhớ, rồi chỉ hỏi phần mới',
  /var cached = _threadCache\[convId\];/.test(CV) &&
    /_msgs = cached\.msgs\.slice\(\)/.test(CV) &&
    /_headSig = metaSig\(\);\s*_threadSig = 'x';/.test(CV),
);
check(
  'bộ nhớ có trần: 30 cuộc, 60 tin mỗi cuộc, cắt bớt thì còn đánh dấu có tin cũ',
  /var CACHE_CHAT = 30,\s*CACHE_TIN = 60;/.test(CV) &&
    /conCu: _olderLeft \|\| trim/.test(CV) &&
    /while \(_cacheOrder\.length > CACHE_CHAT\) delete _threadCache\[_cacheOrder\.shift\(\)\];/.test(
      CV,
    ),
);
check(
  'cuộc mới chưa có trong bộ nhớ thì hiện dòng Đang tải ngay, không để khung cũ đứng đó',
  /threadEl\.innerHTML =\s*'<div class="ht-empty ht-thread-empty pg-loading">' \+\s*esc\(window\.t\('common\.loading'\)\)/.test(
    CV,
  ),
);
check(
  'xoá cuộc chat hoặc tải hỏng thì bỏ khỏi bộ nhớ',
  /closeThread\(\);\s*forgetThread\(convId\);/.test(CV) &&
    /if \(markRead\) forgetThread\(convId\);/.test(CV),
);
check(
  'danh sách cùng thứ tự thì chỉ thay dòng đổi, và gắn lại sự kiện cho dòng mới',
  /if \(rowHtml\[rowIdx\] === _rowHtml\[rowIdx\]\) continue;/.test(CV) &&
    /listEl\.replaceChild\(fresh, existing\[rowIdx\]\);\s*wireRow\(fresh\);/.test(CV) &&
    /listEl\.querySelectorAll\('\.ht-item'\)\.forEach\(wireRow\);/.test(CV) &&
    /_rowIds = rowIds;\s*_rowHtml = rowHtml;\s*_rowFoot = footer;/.test(CV),
);
check(
  'danh sách trống thì quên bản vẽ cũ, lần sau vẽ lại đầy đủ',
  /if \(!_items\.length\) \{\s*_rowIds = null;/.test(CV),
);
check(
  'định dạng giờ dùng lại một Intl.DateTimeFormat, không tạo mới mỗi lần gọi',
  /new Intl\.DateTimeFormat\(\s*locale\(\)/.test(CV) &&
    /return timeFormatter\(sameDay\)\.format\(when\);/.test(CV) &&
    !/toLocaleTimeString\(locale\(\)/.test(CV),
);

// ---- 5. giao diện + từ điển ----
check(
  'có kiểu cho nút Xem thêm và nút Xem tin cũ hơn',
  /\.ht-more \{/.test(CSS) && /\.ht-older \{/.test(CSS) && /\.ht-older\.busy \{/.test(CSS),
);
check(
  'hai khoá chữ mới có ở vi và en, và được mã dùng',
  VI['ht.xem_them'] &&
    EN['ht.xem_them'] &&
    VI['ht.tin_cu'] &&
    EN['ht.tin_cu'] &&
    CV.indexOf("'ht.xem_them'") > 0 &&
    CV.indexOf("'ht.tin_cu'") > 0,
);
check(
  'hết icon robot trong hộp thư (A.I. dùng sparkles)',
  !/ic\(["']bot["']/.test(CV) && !/: ["']bot["']\)/.test(CV) && /ic\('sparkles'\)/.test(CV),
);
check(
  'không dùng em dash trong test này',
  fs.readFileSync(__filename, 'utf8').indexOf(String.fromCharCode(0x2014)) < 0,
);

if (fails.length) {
  console.log('\nĐỎ: ' + fails.length + ': ' + fails.join(' | '));
  process.exit(1);
}
console.log('\nOK: Hòm thư tải dần');
