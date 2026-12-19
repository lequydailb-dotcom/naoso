/* The background-work strip may only show up when something is REALLY running or stuck.

       node tests/js/test_dai_viec_nen.js

   The complaint that started this: "sao lại hiển thị 9 việc nền như này? anh không muốn
   vào chat mà hiện ra như này đâu." The nine items on screen were nine reminders waiting for
   their time. Nothing was running, nothing was broken, nobody had to act, and the Recurring
   page already lists them. The first version of the strip still put them in a grey "waiting"
   level and drew a block of text in the middle of the chat.

   Two rules are pinned here: the "idle" level hides the strip completely, and when it does show
   it draws only the items that caused that level (never the whole queue), at most 4 chips. */
const fs = require('fs');
const path = require('path');
const strip = require('../../dashboard/background-strip.js');

const decide = strip.quyetDinh;
const ageLabel = strip.tuoi;
const STRIP_FILE = path.join(__dirname, '../../dashboard/background-strip.js');

const failures = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failures.push(label);
}

function range(count) {
  return Array.from({ length: count }, (_, index) => index + 1);
}

function reminder(n) {
  return { kind: 'reminder', id: 'r' + n, title: 'Nhắc ' + n, status: 'pending', mine: false };
}

function task(n, status, overrides) {
  const base = {
    kind: 'task',
    id: 't' + n,
    title: 'Việc ' + n,
    status,
    mine: false,
    stalled: false,
  };
  return { ...base, ...(overrides || {}) };
}

function reminders(count) {
  return range(count).map(reminder);
}

// 1. The case that was reported: nine reminders waiting for their time, so nothing is shown.
const nineWaiting = {
  ok: true,
  level: 'idle',
  count: 9,
  mine_count: 0,
  running_count: 0,
  stalled_count: 0,
  orchestration: 'off',
  items: reminders(9),
  truncated: 0,
};
let view = decide(nineWaiting);
check('9 nhắc hẹn chờ tới giờ: dải ẩn hẳn', view.hien === false);
check('9 nhắc hẹn chờ tới giờ: không dựng chip nào', view.chips.length === 0);
check('9 nhắc hẹn chờ tới giờ: không có dòng tiêu đề nào', view.dau === '');

const enabledLoop = { kind: 'loop', id: 'l1', title: 'Canh doanh thu', status: 'enabled' };
check(
  'loop đang bật nhưng chưa tới giờ cũng ẩn',
  decide({ level: 'idle', items: [enabledLoop] }).hien === false,
);
check('rỗng hoàn toàn: ẩn', decide({ level: 'idle', items: [] }).hien === false);
check(
  'dữ liệu hỏng / không có gì: ẩn chứ không nổ',
  decide(null).hien === false && decide({}).hien === false,
);

// 2. One task is genuinely running: the strip shows, and shows that task alone.
const oneRunning = {
  level: 'run',
  running_count: 1,
  stalled_count: 0,
  orchestration: 'auto',
  count: 10,
  items: [task(1, 'running', { mine: true }), ...reminders(9)],
};
view = decide(oneRunning);
check('có việc đang chạy: dải hiện, tông xanh', view.hien === true && view.muc === 'run');
check(
  'có việc đang chạy: chỉ vẽ việc đang chạy, không kèm 9 nhắc hẹn',
  view.chips.length === 1 && view.chips[0].status === 'running',
);
check('có việc đang chạy: tiêu đề nói đúng số', view.dau.indexOf('1 việc đang chạy ngầm') === 0);
check(
  'việc của chính hội thoại này được đếm riêng',
  view.dau.indexOf('1 của hội thoại này') !== -1,
);
check('đang chạy thì không kèm cảnh báo điều phối', view.warn === '');

// 3. Work was handed over but orchestration is off: yellow tone and a plain warning.
const stuck = {
  level: 'stall',
  running_count: 0,
  stalled_count: 2,
  orchestration: 'off',
  count: 12,
  items: [
    task(1, 'todo', { stalled: true, mine: true }),
    task(2, 'triage', { stalled: true }),
    ...reminders(10),
  ],
};
view = decide(stuck);
check('việc kẹt: dải hiện, tông vàng', view.hien === true && view.muc === 'stall');
check(
  'việc kẹt: chỉ vẽ đúng việc kẹt',
  view.chips.length === 2 && view.chips.every((chip) => chip.stalled),
);
check('việc kẹt: nói thẳng là KHÔNG tự chạy', view.dau.indexOf('KHÔNG tự chạy') !== -1);
check(
  'việc kẹt: chỉ đúng cách bật',
  view.warn.indexOf('AI tự vận hành') !== -1 && view.warn.indexOf('off') !== -1,
);

// 4. No more than four chips, however many tasks run.
const sevenRunning = {
  level: 'run',
  running_count: 7,
  orchestration: 'auto',
  items: range(7).map((n) => task(n, 'running')),
};
view = decide(sevenRunning);
check('nhiều việc chạy: cắt còn 4 chip', view.chips.length === 4);
check("nhiều việc chạy: phần dư đếm đúng vào '+N nữa'", view.them === 3);
check('nhiều việc chạy: tiêu đề vẫn nói tổng số thật', view.dau.indexOf('7 việc') === 0);

// 5. An older server that sends neither `level` nor `stalled`.
view = decide({ running_count: 1, items: [task(1, 'running')] });
check('máy chủ cũ không gửi level: suy từ running_count', view.hien === true && view.muc === 'run');
view = decide({ stalled_count: 1, orchestration: 'off', items: [task(1, 'todo')] });
check(
  'máy chủ cũ không gửi stalled: vẫn vẽ được chip',
  view.hien === true && view.chips.length === 1,
);
view = decide({ running_count: 0, stalled_count: 0, items: [reminder(1)] });
check('máy chủ cũ, chỉ có nhắc hẹn: vẫn ẩn', view.hien === false);

// 6. A single line: the pill carries ONE task, the rest live in the detail popover.
// The old three-line block "took the whole screen"; one task is enough, a click opens the rest.
view = decide({
  level: 'run',
  running_count: 3,
  items: [task(1, 'running'), task(2, 'running', { mine: true }), task(3, 'running')],
});
check('viên thuốc mang việc của chính hội thoại này trước', view.chinh && view.chinh.id === 't2');
check('viên thuốc đếm phần còn lại thành +N', view.con === 2);
view = decide({ level: 'run', running_count: 1, items: [task(1, 'running')] });
check('một việc thì không có +N', view.chinh.id === 't1' && view.con === 0);
view = decide(sevenRunning);
check('+N tính theo tổng thật, không theo 4 việc đã cắt', view.con === 6);

const NOW_MS = 1_800_000_000_000;
const startedSecondsAgo = (seconds) => NOW_MS / 1000 - seconds;
check(
  'đã chạy dưới 1 phút: vừa bắt đầu',
  ageLabel(startedSecondsAgo(20), NOW_MS) === 'vừa bắt đầu',
);
check('đã chạy 7 phút', ageLabel(startedSecondsAgo(420), NOW_MS) === 'đã chạy 7 phút');
check('đã chạy 1 giờ 7 phút', ageLabel(startedSecondsAgo(4020), NOW_MS) === 'đã chạy 1 giờ 7 phút');
check('không có mốc thời gian: không bịa số', ageLabel(0, NOW_MS) === 'vừa bắt đầu');

const stripSource = fs.readFileSync(STRIP_FILE, 'utf8');
const sourceHas = (needle) => stripSource.indexOf(needle) !== -1;
check(
  'khung chi tiết đóng sẵn, chỉ mở khi bấm viên thuốc',
  sourceHas('aria-expanded="false"') && /class="bg-pop"[^>]*hidden/.test(stripSource),
);
check(
  'bấm ra ngoài hay Esc thì đóng khung chi tiết',
  sourceHas("ev.key !== 'Escape') return;") && sourceHas('box.contains(ev.target)) return;'),
);
check('không còn hàng chip dàn ngang trên khung nhập', !sourceHas('class="bg-chips"'));

if (failures.length) {
  console.log('\nFAIL - test_dai_viec_nen: ' + failures.length + ' lỗi');
  process.exit(1);
}
console.log('\nOK - test_dai_viec_nen: tất cả pass');
