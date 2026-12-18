/* Việc nền báo xong KHÔNG được khoá cứng khung chat.

       node tests/js/test_viec_nen_khong_khoa_chat.js

   Lỗi đã gặp: sau khi có một đoạn chạy nền hiện ra thì không nói nữa, không nhắn tiếp vào khung chat, màn hình dừng ở trạng thái đang suy nghĩ.

   Ba triệu chứng, MỘT gốc, và nó nằm ở dòng định tuyến khung WebSocket:

       const t = sid ? (turns[sid] || (turns[sid] = { ... running: true })) : null;

   Khung `push` (việc nền đẩy kết quả vào khung chat) cũng đi qua dòng đó. Mà `turn_done` đã
   XOÁ turns[sid] khi lượt kết thúc, nên dòng này HỒI SINH một lượt đã chết với cờ running=true
   mà không còn turn_done nào tới để hạ xuống. Dây chuyền hỏng:
     - syncActiveUI đọc cờ ấy -> isProcessing = true -> khoá nút gửi;
     - sendMessage thấy phiên "đang trả lời" -> nuốt lặng mọi tin sau đó;
     - vòng giữ mic trong app.js đòi !isProcessing -> mic không bao giờ mở lại.

   Test này CHẠY THẬT chính biểu thức định tuyến lấy từ app.js, không chỉ soi mẫu chữ. */
const fs = require('fs');
const path = require('path');
const root = path.join(__dirname, '..', '..');
const read = (p) => fs.readFileSync(path.join(root, p), 'utf8');
const app = read('dashboard/app.js');
const T = require('../../dashboard/voice-turn.js');

let fails = [];
function check(name, cond, extra) {
  console.log(
    (cond ? 'ok   ' : 'FAIL ') + name + (cond || extra === undefined ? '' : '  [' + extra + ']'),
  );
  if (!cond) fails.push(name);
}
const has = (acts, t) => acts.some((a) => a.type === t);

// ---- 1. Nhấc nguyên biểu thức định tuyến ra chạy ----
const m = app.match(/const TURN_FRAMES = \[[\s\S]*?\n\tconst run = !chatId[\s\S]*?: null\);/);
check('tìm được biểu thức định tuyến khung trong app.js', !!m);
const dinhTuyen = new Function(
  'turns',
  'chatId',
  'pkt',
  (m ? m[0] : 'const run=null;') + '\nreturn run;',
);

// Lượt vừa kết thúc: turn_done đã xoá turns[sid].
let turns = {};
const SID = 'abc123';

// Khung push của việc nền tới SAU khi lượt đã xong.
let t = dinhTuyen(turns, SID, { type: 'push', content: 'Kết quả việc nền' });
check('khung push KHÔNG dựng lại lượt đã chết', turns[SID] === undefined);
check('khung push trả t = null (nơi nhận đã tự lo phần hiển thị)', t === null);

turns = {};
t = dinhTuyen(turns, SID, { type: 'inbox' });
check('khung inbox cũng không dựng lượt', turns[SID] === undefined);

// Ngược lại: khung của một lượt THẬT vẫn phải dựng bộ đệm và đánh dấu đang chạy, kể cả khi
// đó là phiên nền chưa từng thấy (Lịch sử cần biết phiên đó đang chạy).
turns = {};
t = dinhTuyen(turns, SID, { type: 'stream', content: 'xin' });
check('khung stream vẫn dựng bộ đệm mới', !!turns[SID] && turns[SID].running === true);
check('khung stream trả đúng bộ đệm vừa dựng', t === turns[SID]);

turns = {};
dinhTuyen(turns, SID, { type: 'status', content: 'đang nghĩ' });
check('khung status vẫn dựng bộ đệm mới', !!turns[SID] && turns[SID].running === true);

// Đang có lượt chạy thật thì push KHÔNG được đụng vào bộ đệm ấy (tin nền chỉ chèn thêm
// một bong bóng, lượt đang stream vẫn chạy bình thường).
turns = {};
const dang = (turns[SID] = { text: 'nửa câu', bubble: {}, spoke: false, running: true });
t = dinhTuyen(turns, SID, { type: 'push', content: 'việc nền xong' });
check('đang có lượt chạy: push trả đúng bộ đệm đang có, không thay mới', t === dang);
check('đang có lượt chạy: push không đổi cờ running', turns[SID].running === true);

// Chuỗi ĐÚNG như người dùng gặp: lượt giọng xong -> turn_done xoá -> việc nền push về.
turns = {};
dinhTuyen(turns, SID, { type: 'stream', content: 'Ừ, để xem ngay.' });
dinhTuyen(turns, SID, { type: 'response', content: 'Ừ, để xem ngay.' });
delete turns[SID]; // turn_done làm đúng việc này
dinhTuyen(turns, SID, { type: 'push', content: 'Xong việc nền rồi' });
check(
  'CA THẬT: sau việc nền, phiên KHÔNG còn bị coi là đang chạy',
  !(turns[SID] && turns[SID].running),
);

// ---- 2. sendMessage không được nuốt lặng tin từ mic ----
check(
  'CANARY: bỏ hẳn kiểu nuốt lặng `if (turns[sid].running) return;`',
  !/if \(turns\[sid\] && turns\[sid\]\.running\) return;/.test(app) &&
    !/if \(turns\[chatId\] && turns\[chatId\]\.running\) return;/.test(app),
);
// trong cuộc gọi KHÔNG dừng lượt cũ nữa (lỗi gặp: liên
// tục, mô hình bị cắt); câu xếp hàng và gửi khi lượt xong. Ngoài cuộc gọi (mic một lần) vẫn dừng rồi gửi.
check(
  'tin từ mic lúc đang gọi thì XẾP HÀNG, không dừng lượt cũ',
  // typed text no longer stops at a silent return; it goes to the running turn (guiBoSung). Mic rules unchanged.
  // 2026-11-16: that branch also tells a running /goal (guiBoSung(msg, atts, _goal)), so it spans a few lines.
  /if \(!\(fromVoice \|\| talkMode\)\) \{\s*const hasGoal = [^\n]*\n\s*if \(sendAddon\(note, files, hasGoal\)[\s\S]{0,120}?\n\t\t\treturn;\s*\}[\s\S]{0,400}if \(talkMode\) \{\s*queueTurnFiller\(note, options\);\s*return;\s*\}\s*\n\s*stopTurn\(\);/.test(
    app,
  ),
);

// ---- 3. Cắt lời chỉ làm Naota im, lượt đang chạy viết nốt ----
const b = new T.VoiceTurn();
b.micOn();
b.turnStart();
b.ttsStart();
check('trước khi cắt lời: đang xử lý và đang đọc', b.processing === true && b.speaking === true);
let a = b.bargeConfirmed('doanh thu tuần này');
check(
  'cắt lời -> stop_tts + listen, KHÔNG stop_turn',
  has(a, 'stop_tts') && has(a, 'listen') && !has(a, 'stop_turn'),
);
check(
  'cắt lời -> lượt vẫn đang chạy (processing giữ nguyên), Naota thôi đọc',
  b.processing === true && b.speaking === false,
);
check(
  'app.js: stop_tts lúc lượt còn chạy thì đánh dấu im phần còn lại của lượt',
  /case 'stop_tts': \{[\s\S]{0,600}if \(openTurn && openTurn\.running\) \{\s*openTurn\.imLoa = true;\s*voiceChunker\.reset\(\);\s*\}/.test(
    app,
  ),
);
check(
  'app.js: lượt đã bị cắt lời thì không đưa chữ ra loa nữa',
  /function speakChunks\(pieces, run\) \{\s*\n\s*if \(run && run\.imLoa\) return;/.test(app),
);

// ---- 4. Hàng chờ câu nói trong cuộc gọi: chạy THẬT cặp xepCauChoLuot/guiCauChoLuot từ nguồn ----
const nguon = (app.match(
  /let fillerQueue = \[\],\s*fillerOpts = null;[\s\S]*?\nfunction sendQueuedFiller\(\) \{[\s\S]*?\n\}/,
) || [''])[0];
check('nhấc được cặp hàm câu chờ lượt', nguon.indexOf('function sendQueuedFiller') > 0);
const daGui = [],
  nhap = [];
const moi = { handsFree: true, running: true, speaking: false, queue: [] };
const api = new Function(
  'env',
  'sendMessage',
  'nhapGiong',
  "let talkMode = env.handsFree; const activeSid = 's1';" +
    'const turns = { get s1() { return { running: env.running }; } };' +
    'const voice = { isSpeaking: () => env.speaking, isPaused: () => false, get speechQueue() { return env.queue; } };' +
    nguon +
    '\nreturn { xep: queueTurnFiller, gui: sendQueuedFiller, xem: () => fillerQueue.slice() };',
)(
  moi,
  (t, o) => daGui.push([t, o]),
  (t) => nhap.push(t),
);
api.xep('Nói chung là cũng ổn', { x: 1 });
api.xep('còn cái này nữa');
check(
  'hai câu nói lúc đang trả lời được xếp hàng, hiện thành nháp ghép',
  api.xem().length === 2 &&
    nhap[nhap.length - 1] === 'Nói chung là cũng ổn còn cái này nữa' &&
    daGui.length === 0,
);
api.gui();
check('lượt cũ còn chạy thì CHƯA gửi', daGui.length === 0);
moi.running = false;
moi.speaking = true;
api.gui();
check('lượt xong mà loa còn đọc thì CHƯA gửi (không cắt câu trả lời đang đọc)', daGui.length === 0);
moi.speaking = false;
api.gui();
check(
  'lượt xong và loa im thì gửi ĐÚNG MỘT tin ghép',
  daGui.length === 1 &&
    daGui[0][0] === 'Nói chung là cũng ổn còn cái này nữa' &&
    daGui[0][1] &&
    daGui[0][1].x === 1,
);
api.gui();
check('gọi lại lần nữa không gửi lặp', daGui.length === 1);
check(
  'turn_done và lúc loa đọc xong đều gọi gửi câu chờ',
  /if \(isViewed\) sendQueuedFiller\(\);/.test(app) &&
    /onSpeakEnd: \(\) => \{\s*applyActions\(turnTaker\.ttsEnd\(\)\);\s*setTimeout\(sendQueuedFiller, 0\);\s*\}/.test(
      app,
    ),
);
check(
  'cúp máy thì bỏ câu đang chờ',
  /fillerQueue = \[\];\s*fillerOpts = null; \/\/ hanging up drops the pending filler/.test(app),
);

// Không có lượt nào chạy (đang đọc tin nền chẳng hạn) thì đừng bịa ra stop_turn.
const b2 = new T.VoiceTurn();
b2.micOn();
b2.ttsStart();
const a2 = b2.bargeConfirmed('');
check(
  'không có lượt đang chạy thì KHÔNG có stop_turn',
  !has(a2, 'stop_turn') && has(a2, 'stop_tts'),
);

console.log(fails.length ? '\n' + fails.length + ' FAIL' : '\nTat ca OK');
process.exit(fails.length ? 1 : 0);
