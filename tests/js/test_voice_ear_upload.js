// The upload ear (server-side transcription of the recorded clip) used to lose sentences in
// three places, and each case below pins the fix:
//   - On the first turn after a desktop page load the recorder started after Web Speech, so the
//     clip was judged incomplete. Recognition now waits for the mic stream, and a stop issued
//     during that wait must still take effect.
//   - The focus gate threw away "Nau ta ơi..." before the ear could hear it as "Naota ơi...".
//   - Natural mode commits a sentence by aborting the session, which also threw away the clip
//     (commitWithEar now sends the clip first).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const VOICE_SOURCE = fs.readFileSync('dashboard/voice.js', 'utf8');
const DESKTOP_UA = 'Chrome desktop';
const ANDROID_UA = 'Mozilla/5.0 (Linux; Android 14) Chrome Mobile';

const cases = [];
function check(title, body) {
  cases.push({ title, body });
}

function waitForEventLoop() {
  return new Promise((done) => setImmediate(done));
}

// A promise the test releases by hand, so it can act while voice.js is still waiting.
function manualGate() {
  let open;
  const promise = new Promise((resolve) => {
    open = resolve;
  });
  return { promise, open };
}

function fakeClip() {
  return new Blob(['x'.repeat(3000)]);
}

function earReply(text) {
  return { ok: true, json: async () => ({ ok: true, text }) };
}

class FakeMediaRecorder {
  static isTypeSupported() {
    return true;
  }
  constructor() {
    this.mimeType = 'audio/webm';
    this.state = 'inactive';
  }
  start() {
    this.state = 'recording';
  }
  stop() {
    this.state = 'inactive';
    queueMicrotask(() => {
      this.ondataavailable({ data: fakeClip() });
      this.onstop();
    });
  }
}

// Loads voice.js into a sandbox and returns the voice object plus counters for how often the
// fake recognition engine was started and aborted.
function loadVoice({ onTranscript = () => {}, options = {}, userAgent = DESKTOP_UA } = {}) {
  const counts = { start: 0, abort: 0 };
  class FakeRecognition {
    start() {
      counts.start += 1;
    }
    stop() {}
    abort() {
      counts.abort += 1;
    }
  }
  const noop = () => {};
  const sandbox = {
    console,
    Blob,
    FormData,
    AbortController,
    MediaRecorder: FakeMediaRecorder,
    navigator: { userAgent },
    localStorage: { getItem: () => null },
    window: {
      SpeechRecognition: FakeRecognition,
      speechSynthesis: { getVoices: () => [], cancel: noop },
    },
    setTimeout: () => 0,
    clearTimeout: noop,
    setInterval: () => 0,
    clearInterval: noop,
  };
  vm.runInNewContext(VOICE_SOURCE, sandbox);
  const voice = new sandbox.window.NaotaVoice({ onTranscript, ...options });
  voice.isSpeaking = () => false;
  voice.stopSpeaking = noop;
  return { voice, sandbox, counts };
}

// Puts the voice into "ear on, recording covers the whole utterance" state.
function armEar(voice) {
  voice.sttUpload = true;
  voice._recComplete = true;
}

check('desktop first turn: recognition waits until the mic is ready', async () => {
  const { voice, counts } = loadVoice();
  voice.sttUpload = true;
  const micReady = manualGate();
  voice._startMicMeter = () =>
    micReady.promise.then(() => {
      voice.micStream = {};
      voice._startRecorder();
    });
  voice.startListening();
  assert.equal(counts.start, 0, 'recognition must not start before the recorder');
  micReady.open();
  await waitForEventLoop();
  assert.equal(counts.start, 1);
  assert.equal(voice._recComplete, true, 'audio covers the whole first utterance');
});

check('stopping while the mic is still opening aborts at onstart', async () => {
  const announced = [];
  const { voice, counts } = loadVoice({ options: { onStart: () => announced.push(1) } });
  voice.sttUpload = true;
  const micReady = manualGate();
  voice._startMicMeter = () => micReady.promise;
  voice.startListening();
  voice.stopListening();
  micReady.open();
  await waitForEventLoop();
  voice.recognition.onstart();
  assert.equal(counts.abort, 1, 'pending stop must survive the deferred start');
  assert.deepEqual(announced, [], 'no listening session is announced');
});

check('no ear, or a phone: startListening starts recognition at once', () => {
  const desktop = loadVoice();
  desktop.voice._startMicMeter = () => Promise.resolve();
  desktop.voice.startListening();
  assert.equal(desktop.counts.start, 1);

  const phone = loadVoice({ userAgent: ANDROID_UA });
  phone.voice.sttUpload = true;
  phone.voice.startListening();
  assert.equal(phone.counts.start, 1);
});

check('a draft that only sounds like the wake word gets a second look from the ear', async () => {
  const delivered = [];
  const gateSaw = [];
  const { voice, sandbox } = loadVoice({
    onTranscript: (text) => delivered.push(text),
    options: {
      acceptTranscript: (text) => {
        gateSaw.push(text);
        return /^naota/i.test(text);
      },
      wakeCandidate: (text) => /^nau ta/i.test(text),
    },
  });
  armEar(voice);
  voice._stopRecorder = async () => fakeClip();
  sandbox.fetch = async () => earReply('Naota ơi mở trang kết nối');
  voice.onTranscript('Nau ta ơi mở trang kết nối');
  await voice._sttDelivery;
  assert.deepEqual(delivered, ['Naota ơi mở trang kết nối']);
  assert.deepEqual(gateSaw, ['Nau ta ơi mở trang kết nối', 'Naota ơi mở trang kết nối']);
});

check('plain background chatter is dropped without any upload', async () => {
  const delivered = [];
  let uploads = 0;
  const { voice, sandbox } = loadVoice({
    onTranscript: (text) => delivered.push(text),
    options: {
      acceptTranscript: () => false,
      wakeCandidate: (text) => /^nau ta/i.test(text),
    },
  });
  armEar(voice);
  sandbox.fetch = async () => {
    uploads += 1;
    return earReply('x');
  };
  voice.onTranscript('mua ngay hôm nay giảm giá');
  await waitForEventLoop();
  assert.equal(uploads, 0);
  assert.deepEqual(delivered, []);
});

check('if the ear also hears no wake word, the sentence stays rejected', async () => {
  const delivered = [];
  const { voice, sandbox } = loadVoice({
    onTranscript: (text) => delivered.push(text),
    options: {
      acceptTranscript: (text) => /^naota/i.test(text),
      wakeCandidate: () => true,
    },
  });
  armEar(voice);
  voice._stopRecorder = async () => fakeClip();
  sandbox.fetch = async () => earReply('Nota Bene ghi chú');
  voice.onTranscript('Nota Bene ghi chú');
  await voice._sttDelivery;
  assert.deepEqual(delivered, []);
});

check('natural mode: commitWithEar uploads the clip, then cancels capture', async () => {
  const { voice, sandbox } = loadVoice();
  armEar(voice);
  voice.micStream = {};
  voice.isListening = true;
  voice._startRecorder();
  let sentForm;
  sandbox.fetch = async (_url, request) => {
    sentForm = request.body;
    return earReply('Mở dashboard Facebook Ads');
  };
  const result = voice.commitWithEar('Mở double Facebook add');
  assert.equal(voice._discardRecognition, true, 'capture is cancelled right away');
  assert.equal(voice.isTranscribing, true, 'orb shows the ear is working');
  assert.equal(await result, 'Mở dashboard Facebook Ads');
  assert.equal(sentForm.get('draft'), 'Mở double Facebook add');
  assert.equal(voice.isTranscribing, false);
});

check('natural mode with the ear off: the draft comes back untouched, nothing sent', async () => {
  let uploads = 0;
  const { voice, sandbox } = loadVoice();
  sandbox.fetch = async () => {
    uploads += 1;
    return {};
  };
  assert.equal(await voice.commitWithEar('Mở Telegram'), 'Mở Telegram');
  assert.equal(uploads, 0);
});

async function runAll() {
  let failed = 0;
  for (const { title, body } of cases) {
    try {
      await body();
      console.log('ok', title);
    } catch (err) {
      failed += 1;
      console.error('FAIL', title, err.message);
    }
  }
  if (failed) process.exitCode = 1;
}

runAll();
