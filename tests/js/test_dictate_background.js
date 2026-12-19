/*
 * Dictation keeps recording while the owner is in another tab or app.
 *
 *   node tests/js/test_dictate_background.js
 *
 * The owner dictated, pressed Alt Tab to another page, and the recording stopped. It should go on
 * in the background, on a computer as on a phone. The cases:
 *   1. The main chat composer no longer stops recording when the page is hidden.
 *   2. A recognizer run cut by the browser while hidden is parked (no error, still listening) and
 *      restarted once the page is visible, keeping the words heard so far.
 *   3. A normal end in the background (a computer keeps listening there) restarts at once, as
 *      it always did.
 *   4. A phone recorder stopped by the system in the background keeps its audio; the mic reopens
 *      on return and both pieces are transcribed and joined when stop is pressed.
 *   5. A recorder that is already inactive when stop is pressed still hands over its audio
 *      (it used to be thrown away).
 */
const fs = require('fs');
const path = require('path');
const ROOT = path.join(__dirname, '../..');
const DICTATE_PATH = path.join(ROOT, 'dashboard/dictate.js');

const failedNames = [];
function check(name, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${name}`);
  if (!passed) failedNames.push(name);
}

async function flush(rounds = 3) {
  for (let round = 0; round < rounds; round++) {
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
}

const last = (list) => list[list.length - 1];

const MAC = {
  userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/130',
  platform: 'MacIntel',
  maxTouchPoints: 0,
};
const IPHONE = {
  userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15',
  platform: 'iPhone',
  maxTouchPoints: 5,
};

// ---------- page visibility ----------
const docListeners = {};
global.document = {
  hidden: false,
  documentElement: { getAttribute: () => 'vi' },
  addEventListener(type, fn) {
    if (!docListeners[type]) docListeners[type] = [];
    docListeners[type].push(fn);
  },
  removeEventListener(type, fn) {
    docListeners[type] = (docListeners[type] || []).filter((other) => other !== fn);
  },
};
function setPageHidden(hidden) {
  document.hidden = hidden;
  [...(docListeners.visibilitychange || [])].forEach((fn) => fn());
}

// ---------- speech and audio fakes; `fake` holds what each case inspects ----------
const fake = { runs: [], recorders: [], mics: [], ear: '', uploads: 0 };

const endSoon = (target) => Promise.resolve().then(() => target.onend && target.onend());

class FakeSpeechRecognition {
  constructor() {
    fake.runs.push(this);
    this.at = Date.now();
  }
  start() {}
  stop() {
    endSoon(this);
  }
  abort() {
    endSoon(this);
  }
  say(text) {
    const finalResult = Object.assign([{ transcript: text }], { isFinal: true });
    this.onresult({ resultIndex: 0, results: [finalResult] });
  }
}

class FakeMediaRecorder {
  constructor() {
    this.state = 'inactive';
    this.mimeType = 'audio/mp4';
    fake.recorders.push(this);
  }
  start() {
    this.state = 'recording';
  }
  // What a phone does in the background: the recorder halts on its own, its audio is delivered,
  // and nobody is waiting on onstop.
  systemStop() {
    this.state = 'inactive';
    if (this.ondataavailable) this.ondataavailable({ data: new Blob([new Uint8Array(4000)]) });
    if (this.onstop) this.onstop();
  }
  stop() {
    this.state = 'inactive';
    Promise.resolve().then(() => this.systemStop());
  }
}

function openMicStream() {
  const track = {
    readyState: 'live',
    stop() {
      this.readyState = 'ended';
    },
  };
  const stream = { getTracks: () => [track], track };
  fake.mics.push(stream);
  return Promise.resolve(stream);
}

function useDevice(device) {
  Object.defineProperty(globalThis, 'navigator', {
    value: { ...device, mediaDevices: { getUserMedia: openMicStream } },
    configurable: true,
    writable: true,
  });
}

const jsonReply = (body) => Promise.resolve({ json: () => Promise.resolve(body) });

global.window = { SpeechRecognition: FakeSpeechRecognition };
global.MediaRecorder = FakeMediaRecorder;
global.fetch = (url, init) => {
  const target = String(url);
  if (target.includes('/stt/fix')) return jsonReply({ ok: true, text: JSON.parse(init.body).text });
  if (target.includes('/voice/ear')) return jsonReply({ kind: fake.ear });
  fake.uploads += 1;
  return jsonReply({ ok: true, text: 'phần ' + fake.uploads });
};

// A fresh copy of dictate.js, warmed up, so each case starts from a clean module.
async function loadDictate() {
  delete require.cache[require.resolve(DICTATE_PATH)];
  const Dictate = require(DICTATE_PATH);
  await Dictate.warm();
  return Dictate;
}

function checkComposerSource() {
  const composer = fs.readFileSync(path.join(ROOT, 'dashboard/composer-dictate.js'), 'utf8');
  check(
    'composer-dictate.js does not stop the recording when the page is hidden',
    !/document\.hidden\)\s*stop\(\)/.test(composer),
  );
}

// A computer on Web Speech only: the browser cuts the run in the background, it returns later.
async function checkComputerCutRun() {
  useDevice(MAC);
  Object.assign(fake, { ear: '', runs: [], recorders: [], mics: [] });
  const Dictate = await loadDictate();
  const states = [];
  const texts = [];
  const errors = [];
  const dictation = Dictate.create({
    onText: (text, isFinal) => texts.push([text, isFinal]),
    onState: (state) => states.push(state),
    onError: (code) => errors.push(code),
    polish: false,
  });
  dictation.start();
  await flush();
  const firstRun = fake.runs[0];
  firstRun.say('xin chào');
  setPageHidden(true);
  firstRun.onerror({ error: 'network' });
  firstRun.onend();
  await flush();
  check('hidden: a run cut by the browser reports no error', errors.length === 0);
  check(
    'hidden: the recording is still on and listening',
    dictation.active() && last(states) === 'listening',
  );
  check('hidden: no tight restart loop while away', fake.runs.length === 1);
  setPageHidden(false);
  await flush();
  check('visible again: a new run starts by itself', fake.runs.length === 2);
  fake.runs[1].say('Naota');
  check('visible again: the words heard before are kept', last(texts)[0] === 'xin chào Naota');
  dictation.stop();
  await flush(5);
  check(
    'stop after the round trip gives the whole sentence',
    last(states) === 'idle' && last(texts)[0] === 'xin chào Naota' && last(texts)[1] === true,
  );
}

// A normal end while hidden (the browser keeps listening there) restarts straight away.
async function checkComputerNormalEnd() {
  fake.runs = [];
  const Dictate = await loadDictate();
  const states = [];
  const texts = [];
  const dictation = Dictate.create({
    onText: (text) => texts.push(text),
    onState: (state) => states.push(state),
    polish: false,
  });
  dictation.start();
  await flush();
  const firstRun = fake.runs[0];
  firstRun.say('một');
  firstRun.at -= 5000;
  setPageHidden(true);
  // The run lived for a while and then ended on silence, which is not an interruption.
  const realNow = Date.now;
  Date.now = () => realNow() + 5000;
  firstRun.onend();
  Date.now = realNow;
  check('hidden: a normal end restarts at once', fake.runs.length === 2 && dictation.active());
  fake.runs[1].say('hai');
  setPageHidden(false);
  await flush();
  check(
    'hidden: words keep coming in the background',
    last(texts) === 'một hai' && fake.runs.length === 2,
  );
  dictation.stop();
  await flush(5);
}

// An iPhone with an upload ear: the system halts the recorder in the background and the mic
// reopens on return.
async function checkPhoneRecorder() {
  useDevice(IPHONE);
  Object.assign(fake, { ear: 'upload', runs: [], recorders: [], mics: [], uploads: 0 });
  const Dictate = await loadDictate();
  const states = [];
  const texts = [];
  const errors = [];
  const dictation = Dictate.create({
    onText: (text, isFinal) => texts.push([text, isFinal]),
    onState: (state) => states.push(state),
    onError: (code) => errors.push(code),
    onStream: () => {},
    polish: false,
  });
  dictation.start();
  await flush();
  check('iPhone with an ear records only', fake.recorders.length === 1 && fake.runs.length === 0);
  setPageHidden(true);
  fake.recorders[0].systemStop();
  fake.mics[0].track.readyState = 'ended';
  await flush();
  setPageHidden(false);
  await flush(5);
  check(
    'visible again: a second recorder is running',
    fake.recorders.length === 2 && fake.recorders[1].state === 'recording',
  );
  check(
    'visible again: still listening, no error',
    last(states) === 'listening' && errors.length === 0,
  );
  dictation.stop();
  await flush(10);
  check(
    'stop: both pieces are heard and joined',
    fake.uploads === 2 && texts.length && last(texts)[0] === 'phần 1 phần 2',
  );
}

// The recorder is already inactive when stop is pressed and the page never became visible between.
async function checkInactiveRecorderOnStop() {
  Object.assign(fake, { recorders: [], mics: [], uploads: 0 });
  const Dictate = await loadDictate();
  const texts = [];
  const states = [];
  const dictation = Dictate.create({
    onText: (text, isFinal) => texts.push([text, isFinal]),
    onState: (state) => states.push(state),
    polish: false,
  });
  dictation.start();
  await flush();
  fake.recorders[0].systemStop();
  dictation.stop();
  await flush(10);
  check(
    'a recorder stopped by the system still hands over its audio',
    fake.uploads === 1 && texts.length && last(texts)[0] === 'phần 1',
  );
}

(async () => {
  checkComposerSource();
  await checkComputerCutRun();
  await checkComputerNormalEnd();
  await checkPhoneRecorder();
  await checkInactiveRecorderOnStop();

  if (failedNames.length) {
    console.log(`\n${failedNames.length} failed`);
    process.exit(1);
  }
  console.log('\nall ok');
})();
