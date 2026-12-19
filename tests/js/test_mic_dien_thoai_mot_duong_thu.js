/* Trên điện thoại, lúc nghe chỉ được có MỘT đường giữ mic, nếu không phần nhận dạng sẽ câm.

       node tests/js/test_mic_dien_thoai_mot_duong_thu.js

   Người dùng báo: nghe được, nhưng chỉ một lần. Tải lại trang là hết nghe, phải đặt lại quyền mic
   mới nghe tiếp; và dù cài đặt vẫn cho phép mic, Naota vẫn không nghe được.

   Lỗi không nằm ở quyền. Trang lấy mic theo HAI đường riêng: luồng getUserMedia (đo âm lượng cho
   vòng sáng, cho ngắt lời, cho ghi âm Groq) và SpeechRecognition, cái này tự mở luồng mic riêng.
   Máy tính chạy cả hai cùng lúc được, điện thoại thì không. Bản cũ mở getUserMedia ngay trước
   recognition.start() và giữ nó tới khi đóng trang (không chỗ nào tắt track), nên:

     - lần đầu chưa có quyền: getUserMedia đứng chờ người bấm Cho phép, nhận dạng giành được mic
       trước, nghe được đúng một lượt;
     - lượt sau: luồng mic còn nằm đó, nhận dạng không có mic, câm;
     - tải lại trang: đã có quyền nên getUserMedia trả ngay, giành mic trước, câm luôn;
     - đặt lại quyền: hộp xin phép hiện lại, lại chậm, lại nghe được một lượt.

   Ba biểu hiện, một gốc: hai đường tranh nhau mic.

   Cách chữa: trên điện thoại, lúc NGHE chỉ để SpeechRecognition cầm mic. Luồng getUserMedia chỉ
   mở lúc Naota ĐỌC, khi nhận dạng đã bị abort, nên ngắt lời vẫn chạy được. */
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

function liveTrack() {
  return {
    readyState: 'live',
    stop() {
      this.readyState = 'ended';
    },
  };
}
const countLive = (tracks) => tracks.filter((track) => track.readyState === 'live').length;

// getUserMedia giả: nhớ đã bị xin bao nhiêu lần và từng track còn sống hay đã tắt.
function fakeMicrophone() {
  const stats = { requests: 0, tracks: [] };
  stats.liveCount = () => countLive(stats.tracks);
  const getUserMedia = async () => {
    stats.requests++;
    const track = liveTrack();
    stats.tracks.push(track);
    return { getTracks: () => [track] };
  };
  return { getUserMedia, stats };
}

function fakeRecognizer() {
  const stats = { starts: 0, aborts: 0, live: null };
  const later = (fn) => setTimeout(fn, 0);
  class FakeSpeechRecognition {
    start() {
      stats.starts++;
      stats.live = this;
      later(() => this.onstart && this.onstart());
    }
    stop() {
      later(() => this.onend && this.onend());
    }
    abort() {
      stats.aborts++;
      later(() => this.onend && this.onend());
    }
  }
  return { Recognition: FakeSpeechRecognition, stats };
}

// Nạp voice.js với user agent và getUserMedia cho trước; AudioContext giả đủ cho bộ đo âm lượng.
function loadVoice(Recognition, userAgent, getUserMedia) {
  const makeAnalyser = () => ({
    fftSize: 128,
    getByteFrequencyData() {},
    getByteTimeDomainData() {},
  });
  const audioContext = {
    state: 'running',
    resume() {},
    createMediaStreamSource: () => ({ connect() {} }),
    createAnalyser: makeAnalyser,
  };
  const fakeStorage = { getItem: () => null, setItem() {} };
  const fakeWindow = {
    SpeechRecognition: Recognition,
    speechSynthesis: { getVoices: () => [], cancel() {}, speak() {}, speaking: false },
    localStorage: fakeStorage,
    AudioContext: function () {
      return audioContext;
    },
    isSecureContext: true,
  };
  const fakeDocument = {
    addEventListener() {},
    createElement: () => ({ play: () => Promise.resolve() }),
  };
  const fakeNavigator = {
    userAgent,
    platform: 'x',
    maxTouchPoints: 0,
    mediaDevices: { getUserMedia },
  };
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

// Mỗi ca một bộ mới: nhận dạng giả, mic giả, và một NaotaVoice trên user agent đó.
function setup(userAgent, getUserMediaOverride) {
  const recognizer = fakeRecognizer();
  const mic = fakeMicrophone();
  const NaotaVoice = loadVoice(
    recognizer.Recognition,
    userAgent,
    getUserMediaOverride || mic.getUserMedia,
  );
  return { voice: new NaotaVoice({}), recognizer: recognizer.stats, mic: mic.stats };
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const ANDROID_UA =
  'Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/128.0 Mobile Safari/537.36';
const IPHONE_UA =
  'Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 Safari/604.1';
const DESKTOP_UA = 'Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 Chrome/128.0 Safari/537.36';

(async () => {
  // ----- 1. Android: đang nghe thì getUserMedia không được cầm mic -----
  {
    const { voice, recognizer, mic } = setup(ANDROID_UA);
    check('Android: được nhận là điện thoại', voice._laDiDong() === true);
    voice.startListening();
    await sleep(20);
    check('Android: nhận dạng vẫn mở, đường nghe không bị phá', recognizer.starts === 1);
    check(
      'Android: đang nghe không có luồng getUserMedia nào sống',
      mic.liveCount() === 0 && !voice.micStream,
      `xin=${mic.requests} song=${mic.liveCount()}`,
    );

    // Lượt thứ hai: đúng chỗ bản cũ hỏng ("chỉ được một lần").
    voice.userStopped = true;
    voice.isListening = false;
    voice.startListening();
    await sleep(20);
    check(
      'Android: lượt thứ hai vẫn mở nhận dạng, vẫn không ai tranh mic',
      recognizer.starts === 2 && mic.liveCount() === 0,
      `start=${recognizer.starts} song=${mic.liveCount()}`,
    );
  }

  // ----- 2. Android: luồng mic đã mở lúc đọc phải được trả lại khi quay về nghe -----
  {
    const { voice, mic } = setup(ANDROID_UA);
    // Như lúc đang đọc, ngắt lời đã mở luồng mic.
    await voice._startMicMeter();
    check(
      'Android: lúc đọc có mở luồng mic (ngắt lời còn dùng được)',
      mic.liveCount() === 1 && !!voice.micStream,
    );
    voice.startListening();
    await sleep(20);
    check(
      'Android: về lại chế độ nghe thì tắt track, nhường mic cho nhận dạng',
      mic.liveCount() === 0 && !voice.micStream,
      `song=${mic.liveCount()}`,
    );
  }

  // ----- 3. Android: trong lúc đọc, ngắt lời vẫn mở lại được luồng mic -----
  {
    const { voice, mic } = setup(ANDROID_UA);
    voice.handsFree = true;
    voice.bargeEnabled = true;
    // Chính hàm mà _speakNext gọi khi bắt đầu đọc.
    voice._giuTaiKhiDoc();
    await sleep(20);
    check(
      'Android: đang đọc thì ngắt lời có luồng mic để đo',
      mic.liveCount() === 1 && !!voice.micStream && !!voice.inAnalyser,
      `song=${mic.liveCount()}`,
    );
  }

  // ----- 3b. Luồng mic về trễ (hộp xin quyền còn chờ) khi đã quay lại nghe: phải trả ngay -----
  {
    // getUserMedia treo cho tới khi gọi grantPermission(), như lúc hộp xin quyền đang chờ bấm.
    let grantPermission = null;
    const lateTracks = [];
    const slowGetUserMedia = () =>
      new Promise((resolve) => {
        grantPermission = () => {
          const track = liveTrack();
          lateTracks.push(track);
          resolve({ getTracks: () => [track] });
        };
      });
    const { voice } = setup(ANDROID_UA, slowGetUserMedia);
    voice.handsFree = true;
    voice.bargeEnabled = true;
    voice._giuTaiKhiDoc(); // Naota bắt đầu đọc, xin mic nhưng còn treo
    await sleep(5);
    voice.startListening(); // đọc xong, quay lại nghe trong khi vẫn còn treo
    await sleep(5);
    grantPermission(); // tới lúc này người dùng mới bấm Cho phép
    await sleep(20);
    check(
      'Android: luồng mic về trễ lúc đang nghe thì bị trả lại, không gắn vào',
      countLive(lateTracks) === 0 && !voice.micStream,
      `song=${countLive(lateTracks)} micStream=${!!voice.micStream}`,
    );
  }

  // ----- 4. iPhone cũng là điện thoại, cùng một luật -----
  {
    const { voice, mic } = setup(IPHONE_UA);
    check('iPhone: được nhận là điện thoại', voice._laDiDong() === true);
    voice.startListening();
    await sleep(20);
    check('iPhone: đang nghe không giữ luồng getUserMedia', mic.liveCount() === 0);
  }

  // ----- 5. Máy tính giữ cách cũ: hai đường song song, có vòng sáng -----
  {
    const { voice, recognizer, mic } = setup(DESKTOP_UA);
    check('PC: không bị nhận nhầm là điện thoại', voice._laDiDong() === false);
    voice.startListening();
    await sleep(20);
    check(
      'PC: vẫn mở luồng mic cho vòng sáng như trước',
      mic.liveCount() === 1 && !!voice.micStream,
      `song=${mic.liveCount()}`,
    );
    check('PC: nhận dạng vẫn chạy', recognizer.starts === 1);
  }

  console.log(failures.length ? '\nFAIL: ' + failures.join(', ') : '\nTat ca OK');
  process.exit(failures.length ? 1 : 0);
})();
