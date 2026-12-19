/* Nói một câu bằng mic trên điện thoại: chữ không được phình ra thành câu lặp lại nhiều lần.

       node tests/js/test_giong_khong_lap_cau.js

   Lỗi gặp trên Chrome Android: nói "Em có nghe thấy anh nói gì không", tin gửi đi thành
   "...nghe thấy Em có nghe thấy anh Em có nghe thấy anh nói Em có nghe thấy anh nói gì ...",
   tức là cả câu bị chép lại, mỗi lần thêm một chữ.

   Vì sao: Chrome Android gửi NHIỀU mảnh kết quả trong cùng một sự kiện onresult, và mảnh sau là
   bản dài hơn của mảnh trước (vẫn câu đó, thêm chữ) chứ không phải đoạn nói tiếp. Vòng lặp cũ cứ
   `interim += transcript` nên mảnh nào cũng chép lại cả câu. Bản 0.58.x mới chữa phần cộng dồn
   giữa các sự kiện, còn trong một sự kiện thì chưa.

   Cách chữa: ghép mảnh bằng NaotaVoice.ghepManh. Mảnh mới phủ lên đoạn đang có thì thay, chỉ khi
   là đoạn mới thật mới nối thêm. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');
const voiceSource = fs.readFileSync(path.join(repoRoot, 'dashboard', 'voice.js'), 'utf8');

const failures = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failures.push(label);
}

// Bộ nhận dạng giọng giả. `tracker.live` là phiên vừa start, để test tự bắn onresult vào nó.
function fakeRecognizer() {
  const tracker = { starts: 0, live: null };
  const later = (fn) => setTimeout(fn, 0);
  class FakeSpeechRecognition {
    start() {
      tracker.starts++;
      tracker.live = this;
      later(() => this.onstart && this.onstart());
    }
    stop() {
      later(() => this.onend && this.onend());
    }
    abort() {
      later(() => this.onend && this.onend());
    }
  }
  return { Recognition: FakeSpeechRecognition, tracker };
}

// Nạp voice.js trong một window giả với user agent cho trước, trả về lớp NaotaVoice.
function loadVoice(Recognition, userAgent) {
  const fakeStorage = { getItem: () => null, setItem() {} };
  const fakeWindow = {
    SpeechRecognition: Recognition,
    speechSynthesis: { getVoices: () => [], cancel() {}, speak() {}, speaking: false },
    localStorage: fakeStorage,
    AudioContext: null,
    isSecureContext: true,
  };
  const fakeDocument = {
    addEventListener() {},
    createElement: () => ({ play: () => Promise.resolve() }),
  };
  const fakeNavigator = { userAgent, platform: 'x', mediaDevices: null };
  const FakeAudio = function () {
    return { play: () => Promise.resolve(), setAttribute() {} };
  };
  const factory = new Function(
    'window',
    'localStorage',
    'navigator',
    'document',
    'Audio',
    voiceSource + '; return NaotaVoice;',
  );
  return factory(fakeWindow, fakeStorage, fakeNavigator, fakeDocument, FakeAudio);
}

// Dựng một sự kiện onresult từ danh sách [chữ, isFinal].
function resultEvent(pieces) {
  const results = pieces.map(([transcript, isFinal]) =>
    Object.assign([{ transcript }], { isFinal }),
  );
  return { resultIndex: 0, results };
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const ANDROID_UA =
  'Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/128.0 Mobile Safari/537.36';
const FULL_SENTENCE = 'Em có nghe thấy anh nói gì không';

// Mở một lượt nghe trên Android, ngưỡng im lặng 20ms. userStopped = true để không tự mở phiên
// mới: mỗi ca chỉ xét đúng một lượt.
async function startAndroidSession(extraHandlers) {
  const { Recognition, tracker } = fakeRecognizer();
  const NaotaVoice = loadVoice(Recognition, ANDROID_UA);
  const sent = [];
  const voice = new NaotaVoice(
    Object.assign({ onTranscript: (text) => sent.push(text) }, extraHandlers),
  );
  voice.silenceMs = 20;
  voice.userStopped = true;
  voice.startListening();
  await sleep(5);
  return { voice, tracker, sent };
}

(async () => {
  const VoiceForHelpers = loadVoice(fakeRecognizer().Recognition, ANDROID_UA);
  const merge = VoiceForHelpers.ghepManh;

  // ----- 1. ghepManh: các kiểu ghép -----
  check(
    'ghepManh: mảnh dài hơn phủ đoạn cũ thì thay',
    merge('Em có', 'Em có nghe') === 'Em có nghe',
  );
  check('ghepManh: trùng khít thì không chép đôi', merge('Em có', 'Em có') === 'Em có');
  check(
    'ghepManh: không phân biệt hoa thường và dấu câu cuối',
    merge('em có nghe', 'Em có nghe thấy.') === 'Em có nghe thấy.',
  );
  check(
    'ghepManh: đoạn mới thật thì nối thêm',
    merge('xem doanh thu', 'tuần này') === 'xem doanh thu tuần này',
  );
  check(
    'ghepManh: mảnh nhiều chữ đã có sẵn ở đuôi thì bỏ',
    merge('xem doanh thu tuần này', 'tuần này') === 'xem doanh thu tuần này',
  );
  check(
    'ghepManh: mảnh một chữ trùng đuôi vẫn nối (người nói lặp thật)',
    merge('anh nói gì không', 'không') === 'anh nói gì không không',
  );
  check('ghepManh: một bên rỗng', merge('', 'Em có') === 'Em có' && merge('Em có', '') === 'Em có');

  // ----- 2. Chrome Android: nhiều mảnh tạm một lúc, mảnh sau dài hơn mảnh trước -----
  {
    const interims = [];
    const { tracker, sent } = await startAndroidSession({
      onInterim: (text) => interims.push(text),
    });
    // Đúng dạng Chrome Android gửi: cả câu chép lại và dài dần, gói trong một sự kiện.
    const growingPieces = [
      'Em có',
      'Em có nghe',
      'Em có nghe thấy',
      'Em có nghe thấy anh',
      'Em có nghe thấy anh nói',
      'Em có nghe thấy anh nói gì',
      FULL_SENTENCE,
    ];
    tracker.live.onresult(resultEvent(growingPieces.map((text) => [text, false])));
    const lastInterim = interims[interims.length - 1];
    check(
      'Android: chữ tạm chỉ có một câu, không lặp',
      lastInterim === FULL_SENTENCE,
      JSON.stringify(lastInterim),
    );
    // Sau đó bản chốt (final) cũng tới theo kiểu dài dần như vậy.
    tracker.live.onresult(resultEvent(growingPieces.map((text) => [text, true])));
    await sleep(60);
    check(
      'Android: tin gửi đi chỉ có một câu, không lặp',
      sent.length === 1 && sent[0] === FULL_SENTENCE,
      JSON.stringify(sent),
    );
  }

  // ----- 3. Câu nhiều đoạn thật (đã chốt và đuôi tạm) vẫn ghép đủ, không bị cụt -----
  {
    const { tracker, sent } = await startAndroidSession();
    tracker.live.onresult(
      resultEvent([
        ['xem doanh thu', true],
        ['tháng này', true],
        ['so tháng trước', false],
      ]),
    );
    await sleep(60);
    check(
      'Android: các đoạn khác nhau vẫn được nối đủ',
      sent.length === 1 && sent[0] === 'xem doanh thu tháng này so tháng trước',
      JSON.stringify(sent),
    );
  }

  // ----- 4. Android sửa lại chữ giữa các mảnh -----
  // Trên máy tính bảng Android: nói "tìm hiểu cho anh Workers for Platforms của Cloudflare" mà tin
  // gửi đi là 5 bản của cùng một câu nối liền. Mảnh sau không kéo dài nguyên văn mảnh trước mà sửa
  // nó: "Ford plat for" thành "ford plat" (ngắn đi, đổi hoa thường) rồi "ford plat form"... Luật cũ
  // chỉ nhận ra bản dài hơn nên nối nguyên câu vào.
  {
    const revisions = [
      'tìm hiểu cho anh Minh cơ Ford plat for',
      'tìm hiểu cho anh Minh cơ ford plat',
      'tìm hiểu cho anh Minh cơ ford plat form',
      'tìm hiểu cho anh Minh cơ ford plat form của',
      'tìm hiểu cho anh Minh cơ ford plat form của clap Play',
    ];
    const mergeAll = (pieces) => pieces.reduce((sofar, piece) => merge(sofar, piece), '');
    check(
      'ghepManh: bản sửa (ngắn đi, đổi chữ cuối) thay đoạn cũ chứ không nối',
      merge(revisions[0], revisions[1]) === revisions[1],
      merge(revisions[0], revisions[1]),
    );
    check(
      'ghepManh: chuỗi lỗi thật cho ra đúng một câu cuối',
      mergeAll(revisions) === revisions[4],
      mergeAll(revisions),
    );
    const longCommitted = 'xem doanh thu tháng này. Rồi tìm hiểu cho anh Ford plat for';
    const tailRevision = 'tìm hiểu cho anh ford plat form';
    check(
      'ghepManh: bản sửa nằm ở đuôi đoạn dài, phần đầu giữ nguyên',
      merge(longCommitted, tailRevision) ===
        'xem doanh thu tháng này. Rồi tìm hiểu cho anh ford plat form',
      merge(longCommitted, tailRevision),
    );
    check(
      'ghepManh: hai câu thật sự khác nhau (lệch 2 chữ) vẫn nối đủ',
      merge('anh muốn xem báo cáo doanh thu', 'anh muốn xem báo cáo chi phí') ===
        'anh muốn xem báo cáo doanh thu anh muốn xem báo cáo chi phí',
    );
    check(
      'ghepManh: mảnh ngắn dưới 3 chữ không bị coi là bản sửa',
      merge('gửi cho anh', 'gửi em') === 'gửi cho anh gửi em',
    );
    check(
      'ghepDuoiTam: đuôi tạm là bản sửa của phần đã chốt thì thay',
      VoiceForHelpers.ghepDuoiTam(revisions[0], revisions[2]) === revisions[2],
    );

    const { voice, tracker, sent } = await startAndroidSession();
    tracker.live.onresult(resultEvent(revisions.map((text) => [text, true])));
    await sleep(60);
    check(
      'Android: năm bản sửa của một câu chỉ gửi đi một câu',
      sent.length === 1 && sent[0] === revisions[4],
      JSON.stringify(sent),
    );

    // Hai phiên liền nhau: Chrome Android tự đóng phiên, ta mở lại, phiên mới gửi lại bản sửa.
    voice._committed = revisions[0];
    check(
      'qua phiên: bản sửa của câu đã chốt thay chứ không nối',
      voice._ghepChuyenBien(revisions[3]) === revisions[3],
      voice._ghepChuyenBien(revisions[3]),
    );
  }

  console.log(failures.length ? '\nFAIL: ' + failures.join(', ') : '\nTat ca OK');
  process.exit(failures.length ? 1 : 0);
})();
