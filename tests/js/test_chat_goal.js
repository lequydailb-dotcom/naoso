/* Lệnh /goal: thanh mục tiêu (dashboard/chat-goal.js) và vòng đời mục tiêu (phần /goal trong
 * dashboard/chat-lenh.js).
 *
 *     node tests/js/test_chat_goal.js
 *
 * Cách hiển thị: có một mục tiêu thì thanh hiện mục tiêu đó kèm nút dừng và xoá; có từ hai mục
 * tiêu trở lên thì đầu thanh có ô đếm, bấm vào mới xổ danh sách. Bốn phần kiểm:
 *   1. Hàm thuần: đồng hồ (đứng yên khi tạm dừng), cách viết giờ, chọn mục tiêu đứng trên thanh,
 *      lưu và đọc lại từ localStorage.
 *   2. HTML của thanh: ô đếm chỉ có khi từ hai mục tiêu, nút theo đúng trạng thái, chữ người dùng
 *      được escape.
 *   3. Vòng đời trên một khung chat giả: đặt ở chat mới, vòng kế, rời chat thì mục tiêu chờ chứ
 *      không tắt, quay lại thì đi tiếp, bấm Dừng, chạy tiếp, gõ chen giữa chừng, xoá, đạt mục tiêu,
 *      trần số vòng sau khi tải lại trang.
 *   4. Chỗ nối trong app.js, index.html, console.js.
 */
const fs = require('fs');
const path = require('path');

const REPO = path.resolve(__dirname, '../..');
const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

const Goals = require('../../dashboard/chat-goal.js');

// ===== Phần 1: hàm thuần =====
function partPureFunctions() {
  check(
    'giờ viết dạng 3h 39m 9s, giống thanh của Codex',
    Goals.dinhDangThoiGian((3 * 3600 + 39 * 60 + 9) * 1000) === '3h 39m 9s',
  );
  check(
    'dưới một giờ chỉ còn phút và giây, số âm thành 0s',
    Goals.dinhDangThoiGian(12 * 60000 + 3000) === '12m 3s' &&
      Goals.dinhDangThoiGian(45000) === '45s' &&
      Goals.dinhDangThoiGian(-5) === '0s',
  );

  const timed = Goals.taoMucTieu({ sid: 's1', dk: 'Đối soát đơn', toiDa: 5 }, 1000);
  check(
    'mục tiêu vừa tạo đang chạy ở vòng 1',
    timed.state === 'running' && timed.vong === 1 && timed.sid === 's1',
  );
  check('đồng hồ chạy theo thời gian', Goals.thoiGian(timed, 61000) === 60000);
  Goals.tamDung(timed, 61000);
  check(
    'khi tạm dừng đồng hồ không nhích',
    timed.state === 'paused' && Goals.thoiGian(timed, 999999) === 60000,
  );
  Goals.chayLai(timed, 100000);
  check(
    'chạy lại thì đồng hồ đếm tiếp từ chỗ đã dừng',
    timed.state === 'running' && Goals.thoiGian(timed, 110000) === 70000,
  );
  check(
    'tạm dừng lần hai liền nhau không cộng thêm giờ',
    Goals.tamDung(timed, 120000) === true &&
      Goals.tamDung(timed, 130000) === false &&
      Goals.thoiGian(timed, 140000) === 80000,
  );

  const goalA = Goals.taoMucTieu({ sid: 'a', dk: 'A' }, 10);
  const goalB = Goals.taoMucTieu({ sid: 'b', dk: 'B' }, 20);
  check('thanh ưu tiên mục tiêu của chat đang mở', Goals.chonChinh([goalA, goalB], 'a') === goalA);
  check(
    'chat đang mở không có mục tiêu thì thanh lấy mục tiêu mới nhất',
    Goals.chonChinh([goalA, goalB], 'zz') === goalB && Goals.chonChinh([], 'a') === null,
  );
  check(
    'mục tiêu đang chạy ở chat khác thì hiện là đang chờ',
    Goals.trangThaiHien(goalA, 'b') === 'waiting' && Goals.trangThaiHien(goalA, 'a') === 'running',
  );

  const noSession = Goals.taoMucTieu({ sid: null, dk: 'chưa có id' });
  const restored = Goals.tuKho(Goals.veKho([timed, goalA, noSession], 140000));
  check('mục tiêu chưa có id phiên thì không được lưu', restored.length === 2);
  check(
    'đọc lại sau khi tải trang: mục tiêu đang chạy thành tạm dừng, chạy tiếp là đi vòng sau ngay',
    restored.every((item) => item.state === 'paused' && item.tiepNgay === true),
  );
  check(
    'bản lưu giữ id và số giờ đã chạy',
    restored[0].id === timed.id && restored[0].daChay === 80000,
  );
  check(
    'dữ liệu lưu hỏng thì đọc ra danh sách rỗng',
    Goals.tuKho('{x').length === 0 &&
      Goals.tuKho('{"a":1}').length === 0 &&
      Goals.tuKho(null).length === 0,
  );
  return { goalA, goalB };
}

// ===== Phần 2: HTML của thanh =====
function partBarHtml({ goalA, goalB }) {
  const single = Goals.barHtml([goalA], 'a', 100, {});
  check(
    'một mục tiêu thì không có ô đếm, vẫn có chữ và nút xoá, nút dừng',
    !single.includes('gb-count') &&
      single.includes('gb-txt') &&
      single.includes('data-act="del"') &&
      single.includes('data-act="pause"'),
  );
  check(
    'một mục tiêu có nhãn đang theo đuổi và đồng hồ',
    single.includes('Đang theo đuổi mục tiêu') && single.includes('data-gt="' + goalA.id + '"'),
  );
  const pair = Goals.barHtml([goalA, goalB], 'a', 100, { xo: true });
  const listRows = pair.match(/class="gb-item /g) || [];
  check(
    'hai mục tiêu: ô đếm ghi 2, danh sách xổ ra đủ hai dòng',
    pair.includes('class="gb-count"') && />2<\/button>/.test(pair) && listRows.length === 2,
  );
  check(
    'chưa xổ thì không có khung danh sách',
    !Goals.barHtml([goalA, goalB], 'a', 100, {}).includes('gb-pop'),
  );
  Goals.tamDung(goalB, 100);
  check(
    'mục tiêu tạm dừng thì có nút chạy tiếp',
    Goals.barHtml([goalB], 'b', 100, {}).includes('data-act="resume"'),
  );
  check(
    'mục tiêu thuộc chat khác: bấm vào là mở chat đó',
    Goals.barHtml([goalA], 'zz', 100, {}).includes('class="gb-main" data-act="open"'),
  );
  const detail = Goals.barHtml([goalA], 'zz', 100, { mo: true });
  check(
    'phần chi tiết có chữ đầy đủ, số vòng và lời mời mở chat khi đang chờ',
    detail.includes('gb-detail') && detail.includes('Vòng 1/5') && detail.includes('gb-open'),
  );
  const risky = Goals.taoMucTieu({ sid: 'x', dk: '<img src=x onerror=1>' });
  check('chữ mục tiêu được escape', !Goals.barHtml([risky], 'x', 1, { mo: true }).includes('<img'));
  check('không có mục tiêu nào thì thanh rỗng', Goals.barHtml([], 'a', 1, {}) === '');
}

// ===== Phần 3: khung chat giả cho vòng đời =====
const listeners = {};
function emit(eventName) {
  for (const handler of listeners[eventName] || []) handler();
}
const chat = { sid: null, busy: {}, sent: [], notes: [], lastForm: null };
let Lenh = null;

// Dựng window, fetch giả rồi mới nạp chat-lenh.js (nó đọc window lúc nạp). Gọi sau phần 1 và 2,
// như thứ tự cũ, để _datLai() xoá sạch mọi mục tiêu tạo ra ở hai phần đó.
function installFakeChat() {
  global.window = {
    addEventListener: (eventName, handler) => {
      (listeners[eventName] = listeners[eventName] || []).push(handler);
    },
  };
  Goals._datLai();
  window.NaotaGoals = Goals;
  window.NaotaChatApi = {
    note: (markdown) => chat.notes.push(markdown),
    sid: () => chat.sid,
    brain: () => 'brain',
    dangChay: (sid) => !!chat.busy[sid],
    send: (message, opts) => {
      if (!chat.sid) chat.sid = 's1'; // app.js cấp id cho chat mới ở tin đầu
      chat.sent.push({ sid: chat.sid, msg: message, opts });
      Lenh.daGui(chat.sid, opts);
    },
  };
  window.NaotaSessions = {
    open: (sid) => {
      chat.sid = sid;
      emit('naota:sessions-changed');
    },
  };
  // /slash/block luôn trả cùng một khối; giữ lại FormData của lần gọi cuối để soi.
  global.fetch = async (_url, init) => {
    chat.lastForm = init && init.body;
    return { ok: true, status: 200, json: async () => ({ block: '[MỤC TIÊU: x]\n\n' }) };
  };
  Lenh = require('../../dashboard/chat-lenh.js');
}

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const ROUND_GAP = 350;
const latestNote = () => chat.notes[chat.notes.length - 1] || '';
const sentForm = () => String(chat.lastForm && chat.lastForm.get('them'));
function switchChat(sid) {
  chat.sid = sid;
  emit('naota:sessions-changed');
}
// Một vòng kết thúc: marker trước, turn_done sau, đúng thứ tự app.js gọi.
function finishRound(sid, marker) {
  Lenh.ghiNhan(sid, marker, false);
  Lenh.hetLuot(sid);
}

async function partLifecycle() {
  await Lenh.chay('goal', 'mọi đơn hôm nay đã đối soát');
  const goal = Goals.theoSid('s1');
  check(
    'đặt ở chat mới: tin đầu mang khối mục tiêu, mục tiêu nhận id phiên',
    chat.sent.length === 1 && chat.sent[0].opts.goal && goal && goal.state === 'running',
  );
  check(
    'dangCoMucTieu() đúng với chat đang mở',
    Lenh.dangCoMucTieu() === true && Lenh.dangCoMucTieu('khac') === false,
  );

  finishRound('s1', { done: false, left: 'còn 8 đơn' });
  await wait(ROUND_GAP);
  check(
    'chưa đạt thì vòng 2 tự gửi',
    chat.sent.length === 2 && goal.vong === 2 && goal.left === 'còn 8 đơn',
  );

  // Người dùng sang chat khác khi vòng 2 còn chạy; vòng 2 xong lúc chat ở nền.
  switchChat('s2');
  check('rời chat thì mục tiêu vẫn còn', Goals.theoSid('s1') === goal);
  finishRound('s1', { done: false, left: 'còn 3 đơn' });
  await wait(ROUND_GAP);
  check(
    'vòng xong khi chat ở nền: chưa gửi vòng mới, mục tiêu đứng chờ',
    chat.sent.length === 2 && goal.xongLuot === true,
  );
  check('trên thanh nó hiện là đang chờ', Goals.trangThaiHien(goal, chat.sid) === 'waiting');

  switchChat('s1');
  await wait(ROUND_GAP);
  check(
    'quay lại chat: vòng 3 đi tiếp, gửi đúng chat',
    chat.sent.length === 3 && chat.sent[2].sid === 's1' && goal.vong === 3,
  );

  // Bấm nút Dừng của khung chat giữa vòng 3.
  chat.busy.s1 = true;
  Lenh.tamDungVi('s1');
  check(
    'nút Dừng chỉ tạm dừng mục tiêu, không xoá',
    goal.state === 'paused' && Goals.theoSid('s1') === goal && /tạm dừng/i.test(latestNote()),
  );
  check(
    'tạm dừng rồi thì không còn tính là đang chạy (gõ chữ không bị coi là chen ngang)',
    Lenh.dangCoMucTieu() === false,
  );
  chat.busy.s1 = false;
  finishRound('s1', { done: true });
  await wait(ROUND_GAP);
  check(
    'kết quả của lượt bị cắt bị bỏ qua, mục tiêu vẫn giữ',
    Goals.theoSid('s1') === goal && goal.tiepNgay === true && chat.sent.length === 3,
  );

  Lenh.goalAct('resume', goal.id);
  await wait(ROUND_GAP);
  check(
    'bấm chạy tiếp trên thanh thì vòng 4 đi ngay',
    goal.state === 'running' && chat.sent.length === 4 && goal.vong === 4,
  );

  // Từ 2026-11-16 tin gõ giữa hai vòng được gộp vào mục tiêu thay vì làm nó tạm dừng.
  Lenh.chenNgang('s1', 'thêm cả đơn của chi nhánh 2');
  check(
    'gõ chen: mục tiêu vẫn chạy và có câu báo đã gộp',
    goal.state === 'running' && /gộp vào mục tiêu/.test(latestNote()),
  );
  check(
    'gõ chen: lời gõ nằm trong mục tiêu, số vòng tối đa không đổi',
    goal.them.length === 1 && /chi nhánh 2/.test(goal.them[0]) && goal.toiDa === 5,
  );
  finishRound('s1', null); // lượt trả lời tin người dùng, không có marker nên không quyết định gì
  await wait(ROUND_GAP);
  check(
    'xong lượt của tin người dùng thì vòng 5 tự chạy',
    Goals.theoSid('s1') === goal && chat.sent.length === 5 && goal.vong === 5,
  );
  check('vòng kế mang lời bổ sung trong khối', /chi nhánh 2/.test(sentForm()));
  check(
    'lời bổ sung còn sau khi tải lại trang',
    Goals.tuKho(Goals.veKho([goal]))[0].them[0] === goal.them[0],
  );
  Lenh.goalAct('pause', goal.id);
  finishRound('s1', { done: true });
  check(
    'đang tạm dừng mà vòng báo đạt: báo luôn và gỡ mục tiêu',
    Goals.theoSid('s1') === null && /Đã đạt mục tiêu sau 5 vòng/.test(latestNote()),
  );

  // Dừng từ thanh giữa vòng (không cắt lượt), vòng báo chưa đạt: chờ người bấm chạy tiếp.
  await Lenh.chay('goal', 'gửi báo cáo tuần');
  const weekly = Goals.theoSid('s1');
  check('mục tiêu mới trong chat cũ được lưu ngay', !!weekly && weekly.vong === 1);
  chat.busy.s1 = true;
  Lenh.goalAct('pause', weekly.id);
  chat.busy.s1 = false;
  finishRound('s1', { done: false, left: 'chưa gửi' });
  await wait(ROUND_GAP);
  const sentBefore = chat.sent.length;
  check(
    'dừng từ thanh, vòng báo chưa đạt: không tự gửi vòng mới',
    weekly.tiepNgay === true && chat.sent.length === sentBefore,
  );

  // Thêm một mục tiêu ở chat khác: thanh có ô đếm.
  switchChat('s9');
  await Lenh.chay('goal', 'dọn kho ảnh');
  check(
    'hai chat có hai mục tiêu',
    Goals.ds().length === 2 &&
      Goals.barHtml(Goals.ds(), chat.sid, Date.now(), {}).includes('gb-count'),
  );
  Lenh.goalAct('del', Goals.theoSid('s9').id);
  check(
    'xoá trên thanh: còn lại một, chat đang mở có câu báo',
    Goals.ds().length === 1 && /Đã xoá mục tiêu/.test(latestNote()),
  );

  // Chạy tiếp mục tiêu của chat khác: mở chat đó rồi gửi vòng kế vào đó.
  Lenh.goalAct('resume', weekly.id);
  await wait(ROUND_GAP);
  const lastSent = chat.sent[chat.sent.length - 1];
  check(
    'chạy tiếp mục tiêu của chat khác thì mở đúng chat và gửi vòng kế ở đó',
    chat.sid === 's1' && lastSent.sid === 's1' && weekly.vong === 2,
  );

  // Trần số vòng vẫn giữ khi vòng kế đi thẳng (trường hợp vừa tải lại trang).
  weekly.vong = weekly.toiDa;
  Goals.tamDung(weekly);
  weekly.tiepNgay = true;
  const sentAtCap = chat.sent.length;
  Lenh.goalAct('resume', weekly.id);
  await wait(ROUND_GAP);
  check(
    'đã hết số vòng sau khi tải lại: dừng và báo, không gửi vòng 6',
    chat.sent.length === sentAtCap &&
      Goals.theoSid('s1') === null &&
      /Dừng sau 5 vòng/.test(latestNote()),
  );

  await Lenh.chay('goal', 'clear');
  check('/goal clear khi không có mục tiêu nào', /Hiện không có mục tiêu/.test(latestNote()));
}

// Từ 2026-11-16: chủ gõ trong lúc một vòng đang chạy, app.js gửi tin đó vào vòng như lời lái.
async function partSteering() {
  switchChat('s5');
  await Lenh.chay('goal', 'báo cáo doanh thu tuần');
  const revenue = Goals.theoSid('s5');
  const sentBefore = chat.sent.length;
  chat.busy.s5 = true;
  check(
    'gõ khi vòng đang chạy: gộp vào mục tiêu, không tạm dừng',
    Lenh.gopBoSung('s5', 'tính cả kênh Shopee') === true &&
      revenue.state === 'running' &&
      revenue.moi === true &&
      revenue.them[0] === 'tính cả kênh Shopee',
  );
  check('không có mục tiêu thì không có gì để gộp', Lenh.gopBoSung('khong-co', 'x') === false);
  chat.busy.s5 = false;
  finishRound('s5', { done: true }); // vòng nói đã đạt nhưng chưa hề đọc lời bổ sung
  await wait(ROUND_GAP);
  check(
    'vòng báo đạt khi chưa đọc lời bổ sung: chạy thêm một vòng',
    Goals.theoSid('s5') === revenue &&
      chat.sent.length === sentBefore + 1 &&
      revenue.vong === 2 &&
      revenue.moi === false,
  );
  check('vòng thêm có lời bổ sung', /Shopee/.test(sentForm()));
  chat.busy.s5 = true;
  Lenh.gopBoSung('s5', 'gửi qua email');
  Lenh.boSungDaDoc('s5'); // steer_read: vòng đã nhận lời bổ sung
  chat.busy.s5 = false;
  finishRound('s5', { done: true });
  check(
    'đã đọc lời bổ sung rồi báo đạt thì mục tiêu xong',
    Goals.theoSid('s5') === null && /Đã đạt mục tiêu/.test(latestNote()),
  );

  const freshNote = { vong: 2, toiDa: 5, left: 'a', moi: true };
  const staleNote = { vong: 2, toiDa: 5, left: 'a' };
  const sameLeft = { marker: { done: false, left: 'a' } };
  check(
    'quyetDinhVongTiep: có lời mới thì bỏ qua cổng không tiến triển',
    Lenh.quyetDinhVongTiep(freshNote, sameLeft).act === 'tiep' &&
      Lenh.quyetDinhVongTiep(staleNote, { marker: { done: false, left: 'a' } }).ly ===
        'khong_tien_trien',
  );

  const crowded = Goals.them({ sid: 'm', dk: 'x', toiDa: 5 });
  for (let i = 0; i < 12; i++) Lenh.gopBoSung('m', 'lời ' + i);
  check(
    'chỉ giữ 5 lời bổ sung mới nhất, toiDa chưa đổi',
    crowded.them.length === 5 && crowded.them[4] === 'lời 11' && crowded.toiDa === 5,
  );
  crowded.vong = 9;
  Lenh.gopBoSung('m', 'nữa');
  const capAtNine = crowded.toiDa;
  crowded.vong = 10;
  Lenh.gopBoSung('m', 'nữa');
  check('vòng thêm không bao giờ vượt trần 10', capAtNine === 10 && crowded.toiDa === 10);
  window.NaotaGoals.xoa(crowded.id);
}

// ===== Phần 4: chỗ nối với các file khác =====
function partWiring() {
  const readRepo = (rel) => fs.readFileSync(path.join(REPO, rel), 'utf8');
  const appJs = readRepo('dashboard/app.js');
  const indexHtml = readRepo('dashboard/index.html');
  const consoleJs = readRepo('dashboard/console.js');
  check(
    'app.js: nút Dừng gọi tạm dừng mục tiêu, không còn gọi xoá',
    appJs.includes('window.NaotaLenh.tamDungVi(chatId)') &&
      !/window\.NaotaLenh\.dungMucTieu\(\);\s*\}\s*catch \(\w+\) \{\}\s*\/\/ Stop/.test(appJs),
  );
  check(
    'app.js: turn_done của chat nền cũng tới /goal',
    appJs.includes('if (window.NaotaLenh) window.NaotaLenh.hetLuot(chatId);') &&
      !/&& window\.NaotaLenh\) window\.NaotaLenh\.hetLuot/.test(appJs),
  );
  const goalScriptAt = indexHtml.indexOf('chat-goal.js');
  check(
    'index.html: thanh ẩn sẵn, chat-goal.js nạp trước chat-lenh.js',
    /id="goalBar"[^>]*hidden/.test(indexHtml) &&
      goalScriptAt > 0 &&
      goalScriptAt < indexHtml.indexOf('chat-lenh.js'),
  );
  check(
    'console.js: thanh đi cùng khung chat sang trang Trò chuyện',
    /CHAT_NODE_IDS = \[[^\]]*['"]goalBar['"]/.test(consoleJs),
  );
  const dashes = [String.fromCharCode(0x2014), String.fromCharCode(0x2013)];
  for (const rel of ['dashboard/chat-goal.js', 'tests/js/test_chat_goal.js']) {
    const text = readRepo(rel);
    check('không có gạch dài trong ' + rel, !dashes.some((dash) => text.includes(dash)));
  }
}

(async () => {
  const samples = partPureFunctions();
  partBarHtml(samples);
  installFakeChat();
  await partLifecycle();
  await partSteering();
  partWiring();

  if (failed.length) {
    console.log('\nFAIL - test_chat_goal: ' + failed.length + ' loi');
    process.exit(1);
  }
  console.log('\nOK - test_chat_goal: tat ca pass');
})().catch((err) => {
  console.log('FAIL exception ' + (err && err.stack));
  process.exit(1);
});
