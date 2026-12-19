/* Khi đang nói, quả cầu bộ não phải đứng yên, không rung và không tự co nhỏ lại.

       node tests/js/test_qua_cau_khong_giat.js

   Người dùng kể: nói một lúc thì quả cầu giật, có khi như tự thu nhỏ ra xa.

   Camera không có lỗi gì. Cả hai hiện tượng cùng một nguyên nhân:
     - Mức âm lấy từ `voice.getLevel()` là trung bình phổ chưa xử lý, đọc mỗi khung hình. Giọng
       nói lên xuống liên tục nên số đó nhảy từng khung, mà lại được nhân trực tiếp vào bán kính
       từng chấm, thế là cả khối rung theo.
     - Lúc đang NGHĨ, biên độ thở cũ là 0,16 + 0,3 x mức âm, nói to thì lên tới 0,46. Mọi chấm
       cùng co về 0,54 lần rồi nở ra 1,46 lần mỗi 1,4 giây, nhìn như bơm hơi; lúc co lại thì
       trông hệt như camera lùi ra xa.

   Cách sửa: làm mượt mức âm (tăng nhanh, giảm chậm, kiểu kim đồng hồ VU) và giảm biên độ thở. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const graphSource = fs.readFileSync(path.join(repoRoot, 'dashboard/graph.js'), 'utf8');

const failures = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failures.push(label);
}

// Phần 1: chặn quay lại cách cũ (gán mức thô, biên độ thở to).
const bannedPatterns = [
  ['setLevel không gán thẳng mức âm thô nữa', /setLevel\(l\) \{ this\.level = l \|\| 0; \}/],
  ['đã bỏ biên độ thở lúc NGHĨ kiểu cũ (0.16 + 0.3)', /1 \+ \(0\.16 \+ 0\.3 \* this\.level\)/],
  ['đã bỏ biên độ lúc ĐỌC kiểu cũ (0.25)', /1 \+ 0\.25 \* this\.level/],
];
for (const [label, pattern] of bannedPatterns) check(label, !pattern.test(graphSource));

// Phần 2: lấy đúng thân setLevel trong graph.js ra chạy thử.
const setLevelMatch = graphSource.match(/setLevel\(\w+\) \{[\s\S]*?\n\t\}/);
check('graph.js có hàm setLevel', !!setLevelMatch);

// setLevel còn gọi _nhipVe để đánh thức vòng vẽ (quả cầu ngủ khi rảnh, xem
// test_qua_cau_nghi_khi_ranh.js). Ở đây chỉ đo công thức làm mượt nên cho _nhipVe rỗng.
function makeBrain(startLevel) {
  const body = setLevelMatch ? setLevelMatch[0] : 'setLevel(){}';
  const brain = new Function('return { level: 0, _nhipVe() {}, ' + body + ' };')();
  if (startLevel !== undefined) brain.level = startLevel;
  return brain;
}

function averageJump(series) {
  let total = 0;
  for (let i = 1; i < series.length; i++) total += Math.abs(series[i] - series[i - 1]);
  return total / (series.length - 1);
}
const spread = (series) => Math.max(...series) - Math.min(...series);

// 180 khung hình mức âm thô giống tiếng nói thật: lúc gần im, lúc to, lúc vừa.
function rawSpeechLevel(frame) {
  if (frame % 7 === 0) return 0.05;
  if (frame % 3 === 0) return 0.9;
  return 0.45;
}
const rawLevels = Array.from({ length: 180 }, (_, frame) => rawSpeechLevel(frame));

const smoothingBrain = makeBrain();
const smoothedLevels = rawLevels.map((raw) => {
  smoothingBrain.setLevel(raw);
  return smoothingBrain.level;
});
// Bỏ 30 khung đầu cho mức âm kịp ổn định.
const settled = smoothedLevels.slice(30);

const jitterRatio = averageJump(rawLevels) / averageJump(settled);
check(
  'sau khi làm mượt, độ giật giảm ít nhất 5 lần',
  jitterRatio >= 5,
  jitterRatio.toFixed(1) + ' lần',
);
check(
  'khoảng dao động hẹp hơn hẳn (dưới một phần ba)',
  spread(settled) < spread(rawLevels) / 3,
  spread(settled).toFixed(3) + ' so với ' + spread(rawLevels).toFixed(3),
);
check(
  'mức âm luôn nằm trong 0..1',
  Math.min(...smoothedLevels) >= 0 && Math.max(...smoothedLevels) <= 1,
);

// Tăng nhanh: vừa có tiếng là bắt kịp ngay. Giảm chậm: khoảng lặng giữa hai từ không làm rơi.
const riseBrain = makeBrain();
riseBrain.setLevel(1);
check(
  'chỉ một khung hình đã lên được phần lớn',
  riseBrain.level >= 0.25,
  riseBrain.level.toFixed(3),
);

const fallBrain = makeBrain(0.8);
fallBrain.setLevel(0);
check(
  'giảm chậm hơn tăng nhiều, không tụt thẳng',
  fallBrain.level > 0.7,
  fallBrain.level.toFixed(3),
);

// Im lặng chừng 2 giây (120 khung) thì phải về sát 0, không lơ lửng giữa chừng.
const silentBrain = makeBrain(1);
for (let frame = 0; frame < 120; frame++) silentBrain.setLevel(0);
check(
  'im khoảng 2 giây là mức âm về gần 0',
  silentBrain.level < 0.01,
  silentBrain.level.toFixed(4),
);

// Phần 3: công thức thở không được làm cả quả cầu phồng xẹp.
const pulseMatch = graphSource.match(/function graphBreath\(thinking, level, at\) \{[\s\S]*?\n\}/);
check('graph.js có công thức nhịp thở', !!pulseMatch);

// graph.js tính nhịp thở trong một hàm thuần graphBreath(thinking, level, t): chạy thẳng hàm đó.
const pulseAt = new Function(
  'return ' + (pulseMatch ? pulseMatch[0] : 'function () { return 1; }'),
)();

// Quét 6 giây với mức âm to nhất (trường hợp tệ nhất), lấy đáy và đỉnh.
function pulseRange(thinking) {
  let low = 9;
  let high = -9;
  for (let t = 0; t < 6000; t += 10) {
    const value = pulseAt(thinking, 1, t);
    low = Math.min(low, value);
    high = Math.max(high, value);
  }
  return { low, high };
}
const thinkingRange = pulseRange(true);
const speakingRange = pulseRange(false);

check(
  'lúc NGHĨ: chấm không co dưới 0,8 lần (co sâu trông như lùi ra xa)',
  thinkingRange.low >= 0.8,
  thinkingRange.low.toFixed(3),
);
check(
  'lúc NGHĨ: chấm không nở quá 1,2 lần',
  thinkingRange.high <= 1.2,
  thinkingRange.high.toFixed(3),
);
check(
  'lúc ĐỌC: chỉ dao động trong khoảng hẹp',
  speakingRange.low >= 0.95 && speakingRange.high <= 1.15,
  speakingRange.low.toFixed(3) + '..' + speakingRange.high.toFixed(3),
);
check(
  'vẫn phản ứng theo giọng, hiệu ứng không bị tắt hẳn',
  pulseAt(false, 1, 0) > pulseAt(false, 0, 0) && thinkingRange.high - thinkingRange.low > 0.05,
);

// Chu kỳ thở cũ 1,4 giây nhìn như tim đập nhanh; đếm số lần vượt qua mốc 1 trong 6 giây.
let crossings = 0;
let wasAbove = pulseAt(true, 1, 0) > 1;
for (let t = 10; t < 6000; t += 10) {
  const isAbove = pulseAt(true, 1, t) > 1;
  if (isAbove !== wasAbove) crossings++;
  wasAbove = isAbove;
}
check('nhịp lúc NGHĨ chậm lại (tối đa 5 lần đổi chiều trong 6 giây)', crossings <= 5, crossings);

console.log(failures.length ? '\n' + failures.length + ' FAIL' : '\nTat ca OK');
process.exit(failures.length ? 1 : 0);
