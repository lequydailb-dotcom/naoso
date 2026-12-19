// Rào nghe của chế độ nói chuyện (dashboard/voice-attention.js): khi nào câu nghe được thì tính
// là nói với Naota, khi nào là tiếng ồn, và phần dự phòng đo âm lượng khi không có nhận dạng.
// Run: node tests/js/test_voice_attention.js
const assert = require('node:assert/strict');
const { Attention, SpeechLevel, IDLE_MS } = require('../../dashboard/voice-attention.js');

const SECOND = 1000;
const MINUTE = 60 * SECOND;

// Thời gian im lặng trước khi rào đóng lại là 30 giây (20 giây cũ bị chê là ngắn quá).
assert.equal(IDLE_MS, 30 * SECOND);

// Đồng hồ giả dùng chung cho các ca kiểm có trôi thời gian.
const clock = {
  value: 0,
  read: () => clock.value,
  advance(ms) {
    clock.value += ms;
  },
};

function checkIdleWindowAndWakeWord() {
  const gate = new Attention({ now: clock.read });
  gate.start();
  assert.equal(gate.accept('đưa anh về trò chuyện'), true, 'mic opened by hand needs no name');

  clock.advance(29999);
  assert.equal(gate.waiting(), false, 'one millisecond short of 30 s the gate is still open');
  clock.advance(2);
  assert.equal(gate.waiting(), true);

  // Quảng cáo, tiếng thở, tiếng nước ngoài, câu chỉ nhắc tới Naota, chữ dính tên: đều là ồn.
  const noise = [
    'mua ngay hôm nay',
    'ừ',
    'Ich habe dich',
    'anh vừa xem Naota trên TV',
    'Naotacript',
  ];
  for (const heard of noise) {
    assert.equal(gate.preview(heard), false);
    assert.equal(gate.accept(heard), false);
  }
  assert.equal(gate.waiting(), true, 'noise does not keep the conversation alive');

  // Nghe tạm thấy tên chưa đủ: bản chốt sau đó đổi chữ thì vẫn phải từ chối.
  assert.equal(gate.preview('Naota'), true);
  assert.equal(gate.waiting(), true, 'an interim name match does not license a changed final');
  assert.equal(gate.accept('Nau ta'), false);
  assert.equal(gate.accept('Naota ơi, đưa anh về trò chuyện'), true);
  assert.equal(gate.accept('không'), true, 'a short follow-up still gets through');

  return gate;
}

function checkLongSentenceAndReplyWindow(gate) {
  // Câu bắt đầu trước hạn thì được nhận dù bản chốt về sau hạn.
  clock.advance(29000);
  assert.equal(gate.preview('anh muốn nói một câu dài'), true);
  clock.advance(5000);
  assert.equal(
    gate.accept('anh muốn nói một câu dài và chưa xong ý'),
    true,
    'speech began before the idle deadline',
  );

  // Naota còn đang xử lý hay đọc câu trả lời thì hạn im lặng tính từ lúc đọc xong.
  clock.advance(29000);
  gate.keepActive();
  clock.advance(29000);
  assert.equal(gate.accept('ừ'), true, 'the window runs from the end of the real reply');

  clock.advance(30001);
  gate.keepActive();
  assert.equal(gate.waiting(), true, 'output in the background cannot reopen a closed gate');
}

function checkCandidateLifetime(gate) {
  gate.start();
  gate.preview('câu cũ');
  gate.stop();
  assert.equal(gate.accept('câu cũ'), false, 'stopping throws the pending sentence away');

  gate.start();
  gate.preview('câu chưa xong');
  clock.advance(2 * MINUTE + 1);
  assert.equal(gate.accept('kết quả quá muộn'), false, 'a pending sentence expires');

  // Tắt rào thì nghe liên tục, bao lâu cũng được.
  gate.enabled = false;
  gate.start();
  clock.advance(15 * MINUTE);
  assert.equal(gate.accept('nghe liên tục'), true);
  assert.equal(gate.waiting(), false);
}

// Nối lại phiên Live đã ngắt: một câu nói thật là đủ, không bắt phải gọi tên.
function checkResumeOnRealSpeech() {
  const resumer = new Attention({ now: () => 0 });
  const wakes = [
    'Naota',
    'mở lịch',
    'Nau ta ơi mở trang kết nối',
    'Nota ơi',
    'tiếng TV đang nói',
    'ok Naota',
  ];
  for (const heard of wakes) {
    assert.equal(resumer.wakes(heard), true, heard);
  }
  for (const heard of ['', '  ', 'ừ', 'ok.', '!!', '123 456']) {
    assert.equal(resumer.wakes(heard), false, JSON.stringify(heard));
  }
}

// Câu nghe na ná tên gọi chỉ được chuyển cho bộ nghe lại xác nhận, không tự mở rào.
function checkNearWakeCandidates() {
  const listener = new Attention({ now: () => 0 });
  assert.equal(
    listener.wakeCandidate('Nau ta ơi mở trang kết nối'),
    false,
    'a stopped gate offers no candidate',
  );
  listener.start();
  const nearNames = ['Nau ta ơi mở trang kết nối', 'hey Nota', 'Na ô ta ơi', 'Nô ta, mở Telegram'];
  for (const heard of nearNames) {
    assert.equal(listener.wakeCandidate(heard), true, heard);
  }
  for (const heard of ['mua ngay hôm nay', 'anh vừa gặp Nota', 'Notavia', 'Naota ơi']) {
    assert.equal(listener.wakeCandidate(heard), false, heard);
  }
}

// Dự phòng bằng âm lượng: phải to hơn tiếng nền đủ lâu mới coi là có người nói.
const FRAME_MS = 100;
function feedUntilFired(detector, loudness, maxFrames) {
  let fired = false;
  for (let frame = 0; frame < maxFrames && !fired; frame++) {
    clock.advance(FRAME_MS);
    fired = detector.feed(loudness);
  }
  return fired;
}

function checkLevelFallback() {
  clock.value = 0;
  const level = new SpeechLevel({ now: clock.read });
  for (let frame = 0; frame < 50; frame++) {
    clock.advance(FRAME_MS);
    assert.equal(level.feed(0.005), false, 'silent room');
  }
  clock.advance(FRAME_MS);
  assert.equal(level.feed(0.2), false, 'a single loud frame (a knock) is not a voice');
  clock.advance(FRAME_MS);
  assert.equal(level.feed(0.005), false);
  assert.equal(
    feedUntilFired(level, 0.08, 5),
    true,
    'steady voice-level sound fires within about 350 ms',
  );

  const startedMidSpeech = new SpeechLevel({ now: clock.read });
  assert.equal(
    feedUntilFired(startedMidSpeech, 0.1, 6),
    true,
    'starting while someone already talks must still detect speech',
  );

  const fanRoom = new SpeechLevel({ now: clock.read });
  for (let frame = 0; frame < 300; frame++) {
    clock.advance(FRAME_MS);
    fanRoom.feed(0.012);
  }
  assert.equal(
    feedUntilFired(fanRoom, 0.03, 3),
    false,
    'a fan hum lifts the floor, so a slightly louder hum is still not speech',
  );
}

const gate = checkIdleWindowAndWakeWord();
checkLongSentenceAndReplyWindow(gate);
checkCandidateLifetime(gate);
checkResumeOnRealSpeech();
checkNearWakeCandidates();
checkLevelFallback();

console.log(
  'voice attention: 30 s idle, wake, real-speech resume, interim revision, near-wake pass, level fallback',
);
