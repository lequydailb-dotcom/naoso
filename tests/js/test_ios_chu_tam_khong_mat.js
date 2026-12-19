/* iPhone: words already heard must not vanish when WebKit never marks a result as final.

       node tests/js/test_ios_chu_tam_khong_mat.js

   Seen on an iPhone after a long talk: speech was still picked up and the pale orange draft
   bubble still showed, but once the owner stopped speaking the words disappeared instead of
   landing in the chat box.

   Cause: onend only sent `accumulatedTranscript`, which collects results flagged isFinal = true.
   iOS WebKit often delivers nothing but interim results and closes the session without a final
   one, more so after many open/close cycles. So the text was on screen, finalText was empty at
   onend, onTranscript never ran, and the mic keeper opened a new session and wiped the draft.

   Fix under test: remember the interim tail of the last onresult and append it at onend when
   the final text does not already cover it. Desktop Chrome finalises before onend, so its tail
   is empty and nothing changes there. */
const fs = require('fs');
const path = require('path');

const voiceSource = fs.readFileSync(
  path.join(path.resolve(__dirname, '..', '..'), 'dashboard', 'voice.js'),
  'utf8',
);

const failed = [];
function check(label, passed, detail) {
  const suffix = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failed.push(label);
}

const IPHONE_UA =
  'Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 Safari/604.1';
const DESKTOP_CHROME_UA =
  'Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 Chrome/128.0 Safari/537.36';

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// A recognizer class whose sessions the test drives by hand. `tracker.live` is the session that
// was started last; `tracker.starts` counts start() calls.
function makeRecognizerClass() {
  const tracker = { starts: 0, live: null };
  const endSoon = (session) => setTimeout(() => session.onend && session.onend(), 0);
  class StubRecognizer {
    start() {
      tracker.starts++;
      tracker.live = this;
      setTimeout(() => this.onstart && this.onstart(), 0);
    }
    stop() {
      endSoon(this);
    }
    abort() {
      endSoon(this);
    }
  }
  return { StubRecognizer, tracker };
}

// Evaluate voice.js inside a fake browser and hand back its NaotaVoice class.
function loadVoice(RecognizerClass, userAgent) {
  const fakeWindow = {
    SpeechRecognition: RecognizerClass,
    speechSynthesis: { getVoices: () => [], cancel() {}, speak() {}, speaking: false },
    localStorage: { getItem: () => null, setItem() {} },
    AudioContext: null,
    isSecureContext: true,
  };
  const fakeDocument = {
    addEventListener() {},
    createElement: () => ({ play: () => Promise.resolve() }),
  };
  // _moKhoaAudioIOS unlocks a playback element the moment the mic is pressed on iOS.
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
  const fakeNavigator = { userAgent, platform: 'x', mediaDevices: null };
  return factory(fakeWindow, fakeWindow.localStorage, fakeNavigator, fakeDocument, FakeAudio);
}

// Build a recognition event out of [text, isFinal] pairs.
function resultEvent(pairs) {
  const results = pairs.map(([text, isFinal]) =>
    Object.assign([{ transcript: text }], { isFinal }),
  );
  return { resultIndex: 0, results };
}

// Load voice.js for one user agent and start listening; sent texts collect in `sent`.
async function startSession(userAgent, { silenceMs, withInterim } = {}) {
  const { StubRecognizer, tracker } = makeRecognizerClass();
  const NaotaVoice = loadVoice(StubRecognizer, userAgent);
  const sent = [];
  const interim = [];
  const callbacks = { onTranscript: (text) => sent.push(text) };
  if (withInterim) callbacks.onInterim = (text) => interim.push(text);
  const voice = new NaotaVoice(callbacks);
  if (silenceMs !== undefined) voice.silenceMs = silenceMs;
  voice.startListening();
  await wait(5);
  const say = (pairs) => tracker.live.onresult(resultEvent(pairs));
  return { voice, tracker, sent, interim, say };
}

(async () => {
  // ---- 1. iPhone: interim only, never final, and it must still be sent ----
  {
    const run = await startSession(IPHONE_UA, { silenceMs: 20, withInterim: true });
    check(
      'iOS: nhận là iOS (phiên không liên tục)',
      run.voice._laIOS() === true && run.voice.recognition.continuous === false,
    );
    run.say([['cho anh hỏi', false]]);
    run.say([['cho anh hỏi doanh thu tuần này', false]]);
    check(
      'iOS: chữ tạm đã hiện lên màn hình',
      run.interim[run.interim.length - 1] === 'cho anh hỏi doanh thu tuần này',
    );
    await wait(60); // silence timer fires, stop() then onend, with no final result at all
    check(
      'iOS: onend không có final vẫn GỬI đúng câu đã hiện',
      run.sent.length === 1 && run.sent[0] === 'cho anh hỏi doanh thu tuần này',
      JSON.stringify(run.sent),
    );
    check('iOS: không tự mở lại phiên (mỗi lượt nói là một phiên)', run.tracker.starts === 1);
  }

  // ---- 2. Desktop Chrome finalises before onend: sent once, no stale tail ----
  {
    const run = await startSession(DESKTOP_CHROME_UA, { silenceMs: 20 });
    run.say([['xem doanh thu', false]]);
    // Chrome rewrites the line when it finalises (capital letter, full stop).
    run.say([['Xem doanh thu tháng này.', true]]);
    await wait(60);
    check(
      'Chrome: final phủ chữ tạm -> gửi đúng câu final, không ghép đuôi cũ',
      run.sent.length === 1 && run.sent[0] === 'Xem doanh thu tháng này.',
      JSON.stringify(run.sent),
    );
  }

  // ---- 3. Chrome: part final, part interim at onend; the tail is kept ----
  {
    const run = await startSession(DESKTOP_CHROME_UA, { silenceMs: 20 });
    run.say([
      ['xem doanh thu', true],
      ['tuần này', false],
    ]);
    await wait(60);
    check(
      'Chrome: đuôi tạm chưa chốt lúc onend được ghép vào',
      run.sent.length === 1 && run.sent[0] === 'xem doanh thu tuần này',
      JSON.stringify(run.sent),
    );
  }

  // ---- 4. Mic muted while Naota speaks: the interim it overheard is dropped ----
  {
    const run = await startSession(IPHONE_UA);
    run.say([['tiếng của loa lọt vào', false]]);
    run.voice._muteRecognition();
    await wait(10);
    check(
      'mute: chữ tạm lỡ nghe bị bỏ, không gửi',
      run.sent.length === 0,
      JSON.stringify(run.sent),
    );
  }

  // ---- 5. A new turn does not drag the previous turn's tail along ----
  {
    const run = await startSession(IPHONE_UA, { silenceMs: 20 });
    run.say([['câu một', false]]);
    await wait(60);
    run.voice.startListening();
    await wait(5);
    run.say([['câu hai', false]]);
    await wait(60);
    check(
      'hai lượt riêng: gửi đúng hai câu, không dính nhau',
      run.sent.length === 2 && run.sent[0] === 'câu một' && run.sent[1] === 'câu hai',
      JSON.stringify(run.sent),
    );
  }

  console.log(failed.length ? `\n${failed.length} FAIL` : '\nOK');
  process.exit(failed.length ? 1 : 0);
})();
