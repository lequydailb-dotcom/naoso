/* Hàng nút nhỏ dưới mỗi tin nhắn trong chat (dashboard/chat-acts.js).
   Run: node tests/js/test_chat_acts.js

   Không cần trình duyệt: chỉ gọi các hàm thuần của module và vài nút DOM giả dựng tay.
   Không dùng dấu gạch dài ở bất cứ đâu trong file này. */
const Acts = require('../../dashboard/chat-acts.js');

let failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

const contains = (html, piece) => html.indexOf(piece) !== -1;
const countOf = (html, pattern) => (html.match(pattern) || []).length;
const actAttr = (name) => 'data-act="' + name + '"';
const buttonCount = (html) => countOf(html, /class="msg-act"/g);

// Dựng mốc giờ theo giờ địa phương của máy, để test không phụ thuộc múi giờ nơi chạy.
const sentAt = new Date(2026, 6, 27, 6, 38, 0).getTime(); // 27/07/2026 lúc 06:38
const weekdayNames = ['Chủ nhật', 'Thứ hai', 'Thứ ba', 'Thứ tư', 'Thứ năm', 'Thứ sáu', 'Thứ bảy'];

// Mục 1: cách in giờ.
const fullStamp = Acts.fmtTimeFull(sentAt);
check('short time is HH:mm with a leading zero', Acts.fmtTime(sentAt) === '06:38');
check('full time carries day/month/year', contains(fullStamp, '27/07/2026'));
check(
  'full time names the right weekday',
  contains(fullStamp, weekdayNames[new Date(sentAt).getDay()]),
);
check('full time also has hour and minute', contains(fullStamp, '06:38'));

// Mục 2: tin cũ không có mốc giờ thì để trống, không bao giờ thay bằng giờ hiện tại.
check(
  'missing ts: short time is empty',
  Acts.fmtTime(0) === '' && Acts.fmtTime(null) === '' && Acts.fmtTime(undefined) === '',
);
check('missing ts: full time is empty', Acts.fmtTimeFull(0) === '');
check('broken ts: short time is empty', Acts.fmtTime('khong-phai-so') === '');
const undatedRow = Acts.actsHtml('user', 0);
check('missing ts: row has no time cell', !contains(undatedRow, 'msg-time'));
check('missing ts: buttons are still there', contains(undatedRow, actAttr('rewind')));

// Mục 3: tin người dùng gồm giờ, Tua lại, Trích dẫn, Sao chép. Tua lại thay cho cặp
// "Gửi lại" + "Sửa lại" trước đây.
let row = Acts.actsHtml('user', sentAt);
check(
  'user row: time cell present',
  contains(row, '<span class="msg-time"') && contains(row, '>06:38</span>'),
);
check('user row: full time sits in the title', contains(row, '27/07/2026 06:38'));
check('user row: rewind button present', contains(row, actAttr('rewind')));
check('user row: no separate resend button', !contains(row, actAttr('retry')));
check('user row: no separate edit button', !contains(row, actAttr('edit')));
check('user row: copy button present', contains(row, actAttr('copy')));
check('user row: quote button present', contains(row, actAttr('quote')));
check('user row: buttons never submit a form', countOf(row, /type="button"/g) === 3);

// Mục 4: tin Naota. Nút "trả lời lại câu phía trên" đã bỏ theo yêu cầu: nó đứng sát nút sao chép,
// thứ được bấm nhiều nhất, nên lỡ tay một chút là chạy lại cả lượt, tốn tiền và mất câu đang đọc.
// Các nút còn lại bấm nhầm đều vô hại: Trích dẫn chỉ đưa đoạn trích lên ô nhập, Ghim bấm lại là
// bỏ ghim, Loa bấm lại là dừng đọc.
row = Acts.actsHtml('naota', sentAt);
check('naota row: time present', contains(row, 'msg-time'));
check(
  'naota row: no rerun button of any kind',
  !contains(row, actAttr('retry')) && !contains(row, actAttr('rewind')),
);
check('naota row: no edit button', !contains(row, actAttr('edit')));
check('naota row: copy present', contains(row, actAttr('copy')));
check('naota row: quote present', contains(row, actAttr('quote')));
check('naota row: pin-to-outline present', contains(row, actAttr('pin')));
check('naota row: read-aloud present', contains(row, actAttr('speak')));
check('naota row: exactly 4 buttons (quote, copy, pin, speak)', buttonCount(row) === 4);

const userRow = Acts.actsHtml('user', sentAt);
check(
  'user row: neither pin nor speak',
  !contains(userRow, actAttr('pin')) && !contains(userRow, actAttr('speak')),
);
// Muốn hỏi lại thì vẫn còn đường: nút Tua lại nằm trên bong bóng câu hỏi của người dùng.
check('rewind still lives on the user message', contains(userRow, actAttr('rewind')));

// Mục 5: nhãn tiếng Việt người dùng đọc phải có dấu.
row = Acts.actsHtml('user', sentAt);
check('accented label: Tua lại', contains(row, 'Tua lại từ câu này'));
check('accented label: Sao chép', contains(row, 'Sao chép nội dung'));

// Mục 6: nhận diện tin người dùng trên chuỗi nút DOM giả.
function fakeMessage(classNames, text) {
  const classes = classNames.split(' ');
  return {
    classList: { contains: (name) => classes.indexOf(name) !== -1 },
    dataset: { text },
    previousElementSibling: null,
  };
}
function linkSiblings(messages) {
  messages.forEach((msg, i) => {
    if (i > 0) msg.previousElementSibling = messages[i - 1];
  });
  return messages;
}
const [firstQuestion, firstAnswer] = linkSiblings([
  fakeMessage('msg msg-user', 'câu hỏi một'),
  fakeMessage('msg msg-naota', ''),
  fakeMessage('msg msg-user', 'câu hỏi hai'),
  fakeMessage('msg msg-naota', ''),
]);

// prevUserText chỉ phục vụ nút "trả lời lại" để lần ngược tìm câu hỏi. Nút đi rồi thì hàm cũng
// phải đi, không để lại hàm không ai gọi.
check('prevUserText no longer exported', Acts.prevUserText === undefined);
check(
  'user message recognised',
  Acts.isUserMsg(firstQuestion) === true && Acts.isUserMsg(firstAnswer) === false,
);
check('null node does not throw', Acts.isUserMsg(null) === false);

// Mục 7: tin chỉ có ảnh, không có chữ, thì không có gì để tua lại hay trích.
row = Acts.actsHtml('user', sentAt, false);
check('image only: no rewind', !contains(row, actAttr('rewind')));
check('image only: copy kept', contains(row, actAttr('copy')));
check('image only: time kept', contains(row, 'msg-time'));
check('image only: no quote (no text to quote)', !contains(row, actAttr('quote')));
check('image only: a single button left', buttonCount(row) === 1);

row = Acts.actsHtml('naota', sentAt, false);
check('naota without a text question: no rewind', !contains(row, actAttr('rewind')));
check('naota without a text question: copy kept', contains(row, actAttr('copy')));

// Không truyền tham số thứ ba thì như cũ, để các chỗ gọi cũ không phải sửa. Tin người dùng có
// chữ có 3 nút: Tua lại, Trích dẫn, Sao chép.
row = Acts.actsHtml('user', sentAt);
check('canResend omitted: still 3 buttons', buttonCount(row) === 3);
check('canResend=true: still 3 buttons', buttonCount(Acts.actsHtml('user', sentAt, true)) === 3);

// Mục 8: nhãn và giờ chèn vào HTML không được mở ra thẻ lạ.
check('row holds no stray tag', !contains(Acts.actsHtml('user', sentAt), '<script'));

console.log(failed.length ? '\n' + failed.length + ' test HỎNG' : '\nTất cả test đều đạt');
process.exit(failed.length ? 1 : 0);
