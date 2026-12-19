/* Khi mic không dùng được, voice.js phải dừng hẳn chứ không mở lại phiên nghe mãi.

       node tests/js/test_mic_loi_khong_lap.js

   Người dùng gặp thật: hộp "Bạn cần cấp quyền microphone cho trang này" bật lên không ngừng,
   bấm OK xong lại hiện, chỉ còn cách đóng tab.

   Có hai nguồn gây lặp, test chặn cả hai:
   - onend thấy người dùng chưa bấm dừng nên tự start lại; lỗi quyền không bật cờ dừng, thế là
     start, onerror, alert, onend, start... quay vòng.
   - Chế độ rảnh tay trong app.js cứ nửa giây lại kiểm và mở mic. Alert chặn cả trang, nên vừa
     đóng hộp thì hộp mới đã tới.

   Ở đây voice.js được chạy thật với một bộ nhận dạng giả luôn báo lỗi. Chỉ dò chữ trong mã thì
   không thấy được lỗi kiểu này, vì mã nhìn vẫn có vẻ đúng. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');
const readDashboard = (name) => fs.readFileSync(path.join(repoRoot, 'dashboard', name), 'utf8');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// Bộ nhận dạng giả: mỗi lần start đều hỏng với errorCode, rồi kết thúc phiên như trình duyệt thật.
function brokenRecognizer(errorCode) {
  const counter = { starts: 0 };
  class AlwaysFailingRecognition {
    start() {
      counter.starts++;
      setTimeout(() => this.failAndEnd(), 0);
    }
    // Trình duyệt thật báo lỗi trước rồi mới đóng phiên.
    failAndEnd() {
      if (this.onerror) this.onerror({ error: errorCode });
      if (this.onend) this.onend();
    }
    stop() {}
    abort() {}
  }
  return { Recognition: AlwaysFailingRecognition, counter };
}

// Chạy voice.js trong môi trường trình duyệt dựng tay, trả về lớp NaotaVoice của nó.
function loadNaotaVoice(Recognition) {
  const storage = { getItem: () => null, setItem() {} };
  const browserWindow = {
    SpeechRecognition: Recognition,
    speechSynthesis: { getVoices: () => [], cancel() {}, speak() {} },
    localStorage: storage,
    AudioContext: null,
    isSecureContext: true,
  };
  const browserDocument = {
    addEventListener() {},
    createElement: () => ({ play: () => Promise.resolve() }),
  };
  const browserNavigator = { userAgent: 'node', platform: 'x', mediaDevices: null };
  const build = new Function(
    'window',
    'localStorage',
    'navigator',
    'document',
    readDashboard('voice.js') + '; return NaotaVoice;',
  );
  return build(browserWindow, storage, browserNavigator, browserDocument);
}

// Một phiên voice mới trên bộ nhận dạng hỏng với mã lỗi cho trước.
function voiceWithError(errorCode, onError = () => {}) {
  const { Recognition, counter } = brokenRecognizer(errorCode);
  const NaotaVoice = loadNaotaVoice(Recognition);
  return { voice: new NaotaVoice({ onError }), counter };
}

// 60ms đủ để vòng lặp, nếu còn, kịp chạy thêm vài lượt.
const SETTLE_MS = 60;

const PERMANENT_ERRORS = ['not-allowed', 'service-not-allowed', 'audio-capture'];

async function permanentErrorStopsRetrying(errorCode) {
  const reported = [];
  const { voice, counter } = voiceWithError(errorCode, (err) => reported.push(err));

  voice.startListening();
  await pause(SETTLE_MS);
  check(`'${errorCode}': chỉ start một lần rồi thôi`, counter.starts === 1);
  check(`'${errorCode}': báo lỗi đúng một lần`, reported.length === 1);
  check(`'${errorCode}': nhớ là mic đã hỏng`, voice.micHong() === errorCode);

  // Lời gọi tự động (giữ mic của chế độ rảnh tay) phải bị từ chối.
  voice.startListening(true);
  await pause(SETTLE_MS);
  check(`'${errorCode}': lời gọi tự động không start lại`, counter.starts === 1);
  check(`'${errorCode}': cũng không báo thêm lỗi`, reported.length === 1);
}

// Bấm nút là ý người dùng: có thể họ vừa cấp quyền trong cài đặt, nên phải cho thử lại.
async function manualClickStillRetries() {
  const { voice, counter } = voiceWithError('not-allowed');
  voice.startListening();
  await pause(SETTLE_MS);
  voice.startListening();
  await pause(SETTLE_MS);
  check('người dùng tự bấm thì vẫn được thử lại', counter.starts === 2);
}

// Lỗi mạng chỉ thoáng qua; coi là hỏng hẳn thì mic không bao giờ tự hồi lại.
async function networkErrorIsTransient() {
  const { voice } = voiceWithError('network');
  voice.startListening();
  await pause(SETTLE_MS);
  check('lỗi mạng không bị coi là mic hỏng', !voice.micHong());
}

function appJsGuards() {
  const appSource = readDashboard('app.js');
  check(
    'vòng giữ mic hỏi micHong trước khi mở lại',
    /micHong\(\)\)\s*\)\s*\{[\s\S]{0,120}startListening\(true\)/.test(appSource) ||
      (appSource.includes('!(voice.micHong && voice.micHong())') &&
        appSource.includes('startListening(true)')),
  );
  check('mic hỏng thì tắt luôn chế độ rảnh tay', appSource.includes('stopHandsFree()'));
  // Trang không ở ngữ cảnh an toàn thì trình duyệt chặn ngay, không hỏi quyền: khuyên
  // "hãy cấp quyền" là vô ích, phải nói đúng lý do.
  check('nói rõ khi trang không ở ngữ cảnh an toàn', appSource.includes('window.isSecureContext'));
  check('máy không có mic cũng được báo', appSource.includes('audio-capture'));
}

async function main() {
  for (const errorCode of PERMANENT_ERRORS) await permanentErrorStopsRetrying(errorCode);
  await manualClickStillRetries();
  await networkErrorIsTransient();
  appJsGuards();

  console.log('');
  if (failed.length) {
    console.log(`FAIL - test_mic_loi_khong_lap: ${failed.length} loi: ${failed.join('; ')}`);
    process.exit(1);
  }
  console.log('OK - test_mic_loi_khong_lap: tat ca pass');
  // voice.js còn đồng hồ đo âm lượng chạy nền; không thoát hẳn thì node treo và tests/run.py chờ mãi.
  process.exit(0);
}

main();
