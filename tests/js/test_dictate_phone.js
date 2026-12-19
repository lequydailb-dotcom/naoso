/* On a phone, the composer mic opens the microphone exactly once.

   Run: node tests/js/test_dictate_phone.js

   The bug: tap the mic, the timer counts, the level meter never moves and no words ever appear.
   Phones give the microphone to a single capture at a time (voice.js already handles this), yet
   dictate.js started the recorder and the level meter alongside Web Speech, and every one of them
   ended up hearing nothing. The rule checked here: a phone with an upload ear only records; a
   phone without an ear only runs Web Speech; a run that caught nothing reports it rather than
   closing quietly. Computers still run both together. */
const path = require('path');

const DICTATE_JS = path.join(__dirname, '../..', 'dashboard/dictate.js');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}
const nextTurn = () => new Promise((resolve) => setTimeout(resolve, 0));
async function turns(count) {
  for (let i = 0; i < count; i++) await nextTurn();
}

const IPHONE = {
  userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15',
  platform: 'iPhone',
  maxTouchPoints: 5,
};
const IPAD = {
  userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15',
  platform: 'MacIntel',
  maxTouchPoints: 5,
};
const ANDROID = {
  userAgent: 'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Chrome/130 Mobile',
  platform: 'Linux armv8l',
  maxTouchPoints: 5,
};
const MAC = {
  userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/130',
  platform: 'MacIntel',
  maxTouchPoints: 0,
};

// ===== Fakes for the browser APIs dictate.js touches =====
const world = {
  recognizers: [],
  captures: [], // streams handed out by getUserMedia
  recorders: [],
  earKind: 'upload',
  transcript: 'chào Naota',
};

class FakeRecognizer {
  constructor() {
    world.recognizers.push(this);
  }
  start() {}
  closeSoon() {
    Promise.resolve().then(() => this.onend && this.onend());
  }
  stop() {
    this.closeSoon();
  }
  abort() {
    this.closeSoon();
  }
  hear(text, isFinal) {
    const result = Object.assign([{ transcript: text }], { isFinal: !!isFinal });
    this.onresult({ resultIndex: 0, results: [result] });
  }
}

class FakeRecorder {
  constructor(stream) {
    this.stream = stream;
    this.state = 'inactive';
    this.mimeType = 'audio/mp4';
    world.recorders.push(this);
  }
  start() {
    this.state = 'recording';
  }
  stop() {
    this.state = 'inactive';
    Promise.resolve().then(() => {
      if (this.ondataavailable) this.ondataavailable({ data: new Blob([new Uint8Array(4000)]) });
      if (this.onstop) this.onstop();
    });
  }
}

function openMicrophone() {
  const track = {
    stop() {
      this.stopped = true;
    },
  };
  const stream = { getTracks: () => [track] };
  world.captures.push(stream);
  return Promise.resolve(stream);
}

function useDevice(device) {
  Object.defineProperty(globalThis, 'navigator', {
    value: { ...device, mediaDevices: { getUserMedia: openMicrophone } },
    configurable: true,
    writable: true,
  });
}

global.window = { SpeechRecognition: FakeRecognizer };
global.MediaRecorder = FakeRecorder;
global.fetch = (url) => {
  const body = String(url).includes('/voice/ear')
    ? { kind: world.earKind }
    : { ok: true, text: world.transcript };
  return Promise.resolve({ json: () => Promise.resolve(body) });
};
useDevice(MAC);
const Dictate = require(DICTATE_JS);

// ===== plan() and device detection, no fakes needed =====
const planFor = (overrides) =>
  Dictate.plan({ speech: true, mediaRecorder: true, wantMeter: true, ...overrides });

let plan = planFor({ phone: true, ear: 'upload' });
check(
  'phone with an upload ear: recorder and meter, Web Speech off',
  plan.record && plan.meter && !plan.speech,
);
plan = planFor({ phone: true, ear: '' });
check(
  'phone without an ear: only Web Speech, no recorder or meter',
  plan.speech && !plan.record && !plan.meter,
);
plan = planFor({ phone: true, ear: 'upload', mediaRecorder: false });
check(
  'phone with an ear but lacking MediaRecorder: only Web Speech',
  plan.speech && !plan.record && !plan.meter,
);
plan = planFor({ phone: false, ear: 'upload' });
check(
  'computer: Web Speech plus recorder plus meter, unchanged',
  plan.speech && plan.record && plan.meter,
);
plan = planFor({ phone: true, ear: '', speech: false });
check(
  'phone with no ear and no Web Speech: nothing starts (caller shows unsupported)',
  !plan.speech && !plan.record,
);
check(
  'iPhone, iPad posing as a touch Mac and Android are phones, a Mac is not',
  Dictate.isPhone(IPHONE) &&
    Dictate.isPhone(IPAD) &&
    Dictate.isPhone(ANDROID) &&
    !Dictate.isPhone(MAC),
);
check(
  'isIOS() is true only for Apple touch devices',
  Dictate.isIOS(IPHONE) && Dictate.isIOS(IPAD) && !Dictate.isIOS(ANDROID) && !Dictate.isIOS(MAC),
);

// dictate.js remembers the ear answer for a minute, so every scenario loads a fresh copy.
function loadFresh() {
  delete require.cache[require.resolve(DICTATE_JS)];
  return require(DICTATE_JS);
}

// Clear the fakes, pick the device and ear, load dictate.js, warm it (a page asks for the ear on
// load, before any tap) and build a controller with exactly the callbacks given.
async function prepare(device, earKind, callbacks) {
  world.recognizers = [];
  world.captures = [];
  world.recorders = [];
  world.earKind = earKind;
  useDevice(device);
  const dictate = loadFresh();
  await dictate.warm();
  return dictate.create(callbacks);
}
const last = (list) => list[list.length - 1];

async function iphoneWithEar() {
  const texts = [];
  const states = [];
  const errors = [];
  const streams = [];
  const mic = await prepare(IPHONE, 'upload', {
    onText: (text, isFinal) => texts.push([text, isFinal]),
    onState: (state) => states.push(state),
    onError: (code) => errors.push(code),
    onStream: (stream) => streams.push(stream),
  });
  mic.start();
  await turns(2);
  check('iPhone with ear: state is listening', last(states) === 'listening');
  check(
    'iPhone with ear: Web Speech is never started, it would compete for the mic',
    world.recognizers.length === 0,
  );
  check(
    'iPhone with ear: a single capture, and it is recording',
    world.captures.length === 1 &&
      world.recorders.length === 1 &&
      world.recorders[0].state === 'recording',
  );
  check(
    'iPhone with ear: the meter is fed that very stream',
    streams.length === 1 && streams[0] === world.captures[0],
  );
  mic.stop();
  await turns(6);
  check(
    'iPhone with ear: stop goes to transcribing, then the ear text arrives as final',
    states.includes('transcribing') &&
      texts.length === 1 &&
      texts[0][0] === 'chào Naota' &&
      texts[0][1] === true,
  );
  check(
    'iPhone with ear: idle at the end, mic released, no errors',
    last(states) === 'idle' &&
      world.captures[0].getTracks()[0].stopped === true &&
      errors.length === 0,
  );
}

async function iphoneWithoutEar() {
  const texts = [];
  const states = [];
  const errors = [];
  const streams = [];
  const mic = await prepare(IPHONE, '', {
    onText: (text) => texts.push(text),
    onState: (state) => states.push(state),
    onError: (code) => errors.push(code),
    onStream: (stream) => streams.push(stream),
  });
  mic.start();
  await turns(2);
  check(
    'iPhone without ear: Web Speech is running',
    world.recognizers.length === 1 && last(states) === 'listening',
  );
  check(
    'iPhone without ear: getUserMedia is not called, the recognizer owns the mic',
    world.captures.length === 0 && streams.length === 0,
  );
  const [firstRun] = world.recognizers;
  check(
    'iPhone: each run takes one utterance (continuous runs give no text on iOS)',
    firstRun.continuous === false,
  );
  firstRun.hear('một', true);
  firstRun.onend();
  check(
    'iPhone: a new run begins on its own and the words are kept',
    world.recognizers.length === 2 && mic.active(),
  );
  world.recognizers[1].hear('hai', true);
  check('iPhone: the words from both runs are joined', last(texts) === 'một hai');
  mic.stop();
  await turns(2);
  check(
    'iPhone without ear: stop finishes idle, no errors',
    last(states) === 'idle' && errors.length === 0,
  );
}

async function iphoneHeardNothing() {
  const states = [];
  const errors = [];
  const mic = await prepare(IPHONE, '', {
    onState: (state) => states.push(state),
    onError: (code) => errors.push(code),
  });
  mic.start();
  await turns(2);
  mic.stop();
  await turns(2);
  check(
    "a silent run tells the owner with error 'nothing'",
    errors.includes('nothing') && last(states) === 'idle',
  );
}

// A real failure (mic permission refused) must not be followed by a 'nothing' notice.
async function iphoneMicBlocked() {
  const errors = [];
  const mic = await prepare(IPHONE, '', { onError: (code) => errors.push(code) });
  mic.start();
  await turns(2);
  world.recognizers[0].onerror({ error: 'not-allowed' });
  world.recognizers[0].onend();
  await nextTurn();
  check("blocked mic: 'denied' is the only error", errors.join(',') === 'denied');
}

async function iphoneEarHeardNothing() {
  world.transcript = '';
  const errors = [];
  const texts = [];
  const mic = await prepare(IPHONE, 'upload', {
    onText: (text) => texts.push(text),
    onError: (code) => errors.push(code),
  });
  mic.start();
  await turns(2);
  mic.stop();
  await turns(6);
  check(
    "ear answered with no words: error 'nothing' and no empty text",
    errors.includes('nothing') && texts.length === 0,
  );
  world.transcript = 'chào Naota';
}

async function androidWithEar() {
  const mic = await prepare(ANDROID, 'upload', {});
  mic.start();
  await turns(2);
  check(
    'Android with ear: recording only, no Web Speech',
    world.recognizers.length === 0 && world.recorders.length === 1,
  );
  mic.cancel();
  await nextTurn();
}

// Computers keep the old behaviour: Web Speech for live words, recorder for the ear.
async function computerWithEar() {
  const mic = await prepare(MAC, 'upload', { onStream: () => {} });
  mic.start();
  await turns(2);
  check(
    'computer with ear: Web Speech and the recorder together (live words, then the ear)',
    world.recognizers.length === 1 && world.recorders.length === 1,
  );
  check('computer: runs stay continuous', world.recognizers[0].continuous === true);
  mic.cancel();
  await nextTurn();
}

(async () => {
  await iphoneWithEar();
  await iphoneWithoutEar();
  await iphoneHeardNothing();
  await iphoneMicBlocked();
  await iphoneEarHeardNothing();
  await androidWithEar();
  await computerWithEar();

  if (failed.length) {
    console.log('\nFAIL - test_dictate_phone: ' + failed.length);
    process.exit(1);
  }
  console.log('\nOK - test_dictate_phone: all pass');
})();
