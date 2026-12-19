/* Phone dictation: the first press records for the model, the wave moves, and an ear's text is
   polished quickly.

       node tests/js/test_dictate_quick.js

   The complaint: on a phone the first press did not transcribe, the wave stayed flat, and the
   rewrite was slow, while other chat apps transcribe smoothly with their own model. This file
   drives dashboard/dictate.js against fakes and pins down:
   - the server's "ear" answer survives a page reload, so a phone's FIRST press records audio
     for the model (with the level meter) instead of falling back to the browser recognizer;
   - text heard by an ear is polished with `quick` (so the server never waits on a subscription
     CLI); text from the browser's own recognizer is not;
   - recognizer events reach onHeard, and the composer turns them into a moving wave
     (waveLevel);
   - "nothing heard" on a phone with no ear points at the fix (dict.nothing_phone), and both
     dictionaries carry that note. */
const fs = require('fs');
const path = require('path');

const REPO = path.join(__dirname, '../..');
const DICTATE = path.join(REPO, 'dashboard/dictate.js');
const failures = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failures.push(label);
}

// Let pending timers and promise chains drain.
async function settle() {
  for (let round = 0; round < 12; round++) await new Promise((resolve) => setTimeout(resolve, 0));
}

const DEVICES = {
  iphone: {
    userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15',
    platform: 'iPhone',
    maxTouchPoints: 5,
  },
  desktop: {
    userAgent:
      'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0 Safari/537.36',
    platform: 'Win32',
    maxTouchPoints: 0,
  },
};

// Everything the fakes record during one scenario.
const seen = { recognizers: [], micStreams: [], recorders: [], fixRequests: [] };
let serverEar = 'upload';
const transcript = 'Mở trang Models giúp anh.';
const POLISHED = 'Câu đã viết lại.';

class FakeRecognizer {
  constructor() {
    seen.recognizers.push(this);
  }
  start() {}
  abort() {}
  stop() {
    setTimeout(() => this.onend && this.onend(), 0);
  }
  // Deliver one final result, the way a browser recognizer does.
  say(text) {
    const finalResult = Object.assign([{ transcript: text }], { isFinal: true });
    this.onresult({ resultIndex: 0, results: [finalResult] });
  }
}

class FakeRecorder {
  constructor() {
    this.mimeType = 'audio/mp4';
    this.state = 'inactive';
    seen.recorders.push(this);
  }
  start() {
    this.state = 'recording';
  }
  stop() {
    this.state = 'inactive';
    setTimeout(() => {
      if (this.ondataavailable) this.ondataavailable({ data: new Blob([new Uint8Array(4000)]) });
      if (this.onstop) this.onstop();
    }, 0);
  }
}

function openMicrophone() {
  const stream = { getTracks: () => [{ stop() {} }] };
  seen.micStreams.push(stream);
  return Promise.resolve(stream);
}

// Start a scenario on the given device with empty records.
function beginScenario(device) {
  for (const key of Object.keys(seen)) seen[key] = [];
  const navigatorValue = { ...device, mediaDevices: { getUserMedia: openMicrophone } };
  Object.defineProperty(globalThis, 'navigator', {
    value: navigatorValue,
    configurable: true,
    writable: true,
  });
}

const savedPrefs = {};
global.localStorage = {
  getItem: (key) => (key in savedPrefs ? savedPrefs[key] : null),
  setItem: (key, value) => {
    savedPrefs[key] = String(value);
  },
};
global.window = { SpeechRecognition: FakeRecognizer };
global.MediaRecorder = FakeRecorder;

const reply = (body) => Promise.resolve({ json: () => Promise.resolve(body) });
global.fetch = (url, init) => {
  const target = String(url);
  if (target.indexOf('/voice/ear') !== -1) return reply({ kind: serverEar });
  if (target.indexOf('/stt/fix') !== -1) {
    seen.fixRequests.push(JSON.parse(init.body));
    return reply({ ok: true, text: POLISHED });
  }
  if (target.indexOf('/stt') !== -1) return reply({ ok: true, text: transcript });
  return reply({});
};

// A page load: drop the cached module so dictate.js starts from scratch.
function loadDictate() {
  delete require.cache[require.resolve(DICTATE)];
  return require(DICTATE);
}

const last = (list) => list[list.length - 1];
const noop = () => {};

(async () => {
  // 1. The answer is remembered: a reloaded page's first press on an iPhone records for the model.
  beginScenario(DEVICES.iphone);
  serverEar = 'upload';
  let dictate = loadDictate();
  await dictate.warm();
  check(
    'the ear answer is stored for the next page load',
    savedPrefs['naota.dictate.ear'] === 'upload',
  );

  beginScenario(DEVICES.iphone);
  dictate = loadDictate(); // reload: nothing has been asked on this page yet
  check('a reloaded page knows the ear before asking', dictate.ear() === 'upload');
  const streams = [];
  const states = [];
  const texts = [];
  let session = dictate.create({
    onStream: (stream) => streams.push(stream),
    onState: (state) => states.push(state),
    onText: (text, isFinal) => texts.push({ text, isFinal }),
  });
  session.start();
  await settle();
  check(
    'first press on the reloaded iPhone: records for the model, no browser recognizer',
    seen.recorders.length === 1 && seen.recognizers.length === 0,
  );
  check(
    '... and the meter gets the mic stream, so the wave moves',
    streams.length === 1 && streams[0] === seen.micStreams[0],
  );

  // 2. Text from the ear is polished with `quick` and lands.
  session.stop();
  await settle();
  const fixes = () => seen.fixRequests;
  check(
    'ear text: the rewrite is asked with quick',
    fixes().length === 1 && fixes()[0].quick === true && fixes()[0].text === transcript,
  );
  check(
    'ear text: the polished sentence lands as final',
    texts.length &&
      last(texts).text === POLISHED &&
      last(texts).isFinal === true &&
      last(states) === 'idle',
  );

  // 3. The browser's own words (no ear, on a computer): the full rewrite, not quick.
  beginScenario(DEVICES.desktop);
  serverEar = '';
  savedPrefs['naota.dictate.ear'] = '';
  dictate = loadDictate();
  await dictate.warm();
  session = dictate.create({ onState: noop, onText: noop });
  session.start();
  await settle();
  seen.recognizers[0].say('câu trình duyệt nghe');
  session.stop();
  await settle();
  check(
    'browser words: the rewrite is asked without quick',
    fixes().length === 1 && fixes()[0].quick === false,
  );

  // 4. Recognizer events reach onHeard (a phone with no ear has no mic stream to measure).
  beginScenario(DEVICES.iphone);
  serverEar = '';
  savedPrefs['naota.dictate.ear'] = '';
  dictate = loadDictate();
  await dictate.warm();
  const heard = [];
  session = dictate.create({
    onHeard: (kind) => heard.push(kind),
    onStream: (stream) => streams.push(stream),
    onState: noop,
    onText: noop,
  });
  session.start();
  await settle();
  check(
    "iPhone, no ear: the browser's recognizer, no second mic capture",
    seen.recognizers.length === 1 && seen.micStreams.length === 0,
  );
  const recognizer = seen.recognizers[0];
  recognizer.onsoundstart();
  recognizer.say('một');
  recognizer.onsoundend();
  check(
    'recognizer events reach onHeard: sound, result, silence',
    heard.join(',') === 'sound,result,silence',
  );
  session.cancel();
  await settle();

  // 5. The composer draws those events as a wave.
  const composerPath = path.join(REPO, 'dashboard/composer-dictate.js');
  const { waveLevel } = require(composerPath);
  check(
    'wave: flat while the recognizer hears nothing',
    waveLevel(false, -1, 1234) === 0 && waveLevel(false, 5000, 1234) === 0,
  );
  check('wave: up while it hears sound', waveLevel(true, -1, 1234) > 0.25);
  check('wave: up for a moment after words come back', waveLevel(false, 200, 1234) > 0.25);
  check(
    'wave: the same moment draws the same bar (no randomness)',
    waveLevel(true, -1, 777) === waveLevel(true, -1, 777),
  );
  const composerSource = fs.readFileSync(composerPath, 'utf8');
  check(
    'composer: passes onHeard to dictate.js and draws waveLevel without an analyser',
    /onHeard:\s*\(kind\) =>/.test(composerSource) && /waveLevel\(state\.voice/.test(composerSource),
  );

  // 6. The "nothing heard" note.
  const { iphone, desktop } = DEVICES;
  check(
    'phone with no ear: the note that names the fix',
    dictate.nothingKey(iphone, '') === 'dict.nothing_phone',
  );
  check(
    'phone with an ear, or a computer: the usual note',
    dictate.nothingKey(iphone, 'upload') === 'dict.nothing' &&
      dictate.nothingKey(desktop, '') === 'dict.nothing',
  );
  const readDashboard = (name) => fs.readFileSync(path.join(REPO, 'dashboard', name), 'utf8');
  for (const lang of ['vi', 'en']) {
    const note = JSON.parse(readDashboard('i18n/' + lang + '.json'))['dict.nothing_phone'];
    check(lang + '.json has dict.nothing_phone', typeof note === 'string' && note.length > 10);
  }
  const callers = ['composer-dictate.js', 'teams.js', 'conversations.js', 'editor-dictate.js'];
  for (const caller of callers) {
    check(
      caller + ': the nothing note goes through nothingKey',
      /nothingKey\(\)/.test(readDashboard(caller)),
    );
  }

  if (failures.length) {
    console.log('\nFAIL - test_dictate_quick: ' + failures.length);
    process.exit(1);
  }
  console.log('\nOK - test_dictate_quick: all pass');
  process.exit(0);
})();
