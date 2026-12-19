/* On an iPhone the dictation mic has to open while the tap is still in progress.

       node tests/js/test_dictate_inside_tap.js

   Report from an iPhone 15 Pro Max: pressing the dictation mic made the bar flash and close, with no
   stop square. Safari lets a page open the mic, or start its speech recognizer, only in the short
   window right after a tap, yet dictate.js first asked GET /voice/ear over the network on almost
   every press (the answer was cached for just one minute). The cases below pin the fix: whenever
   some answer is known, capture starts synchronously inside start(), the refresh happens in the
   background, and a failed refresh keeps the previous answer. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '../..');
const readDashboard = (rel) => fs.readFileSync(path.join(repoRoot, 'dashboard', rel), 'utf8');

const failures = [];
function check(label, passed, detail) {
  const note = !passed && detail !== undefined ? '  [' + detail + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failures.push(label);
}
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
async function settle(rounds = 4) {
  for (let round = 0; round < rounds; round++) await tick();
}

const iphoneIdentity = {
  userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15',
  platform: 'iPhone',
  maxTouchPoints: 5,
};

// What the fakes record, and the knobs the cases turn.
const recognizers = [];
const recorders = [];
const state = { micOpens: 0, earFetches: 0, earKind: 'upload', offline: false };
const lastRecognizer = () => recognizers[recognizers.length - 1];

class FakeSpeechRecognition {
  constructor() {
    recognizers.push(this);
  }
  start() {
    this.started = true;
  }
  stop() {
    Promise.resolve().then(() => this.onend && this.onend());
  }
  abort() {
    Promise.resolve().then(() => this.onend && this.onend());
  }
}
class FakeMediaRecorder {
  constructor() {
    this.state = 'inactive';
    this.mimeType = 'audio/mp4';
    recorders.push(this);
  }
  start() {
    this.state = 'recording';
  }
  stop() {
    this.state = 'inactive';
    Promise.resolve().then(() => this.onstop && this.onstop());
  }
}

const fakeMediaDevices = {
  getUserMedia: () => {
    state.micOpens++;
    return Promise.resolve({ getTracks: () => [{ stop() {} }] });
  },
};
Object.defineProperty(globalThis, 'navigator', {
  value: { ...iphoneIdentity, mediaDevices: fakeMediaDevices },
  configurable: true,
  writable: true,
});
global.window = { SpeechRecognition: FakeSpeechRecognition };
global.MediaRecorder = FakeMediaRecorder;
global.fetch = (url) => {
  const asksEar = String(url).indexOf('/voice/ear') !== -1;
  if (asksEar) state.earFetches++;
  if (state.offline) return Promise.reject(new Error('offline'));
  const body = asksEar ? { kind: state.earKind } : { ok: true, text: '' };
  return Promise.resolve({ json: () => Promise.resolve(body) });
};

// Freeze the clock so the cases can jump past the ear cache on purpose.
let fakeNow = Date.now();
const realDateNow = Date.now;
Date.now = () => fakeNow;
const TWO_MINUTES = 120000;

const dictatePath = path.join(repoRoot, 'dashboard/dictate.js');
function loadDictate() {
  delete require.cache[require.resolve(dictatePath)];
  return require(dictatePath);
}

async function main() {
  // ----- iPhone with an upload ear: the recorder path -----
  // Ordinary users never set up Groq. A press made before any answer has arrived still starts at
  // once, with the browser's own recognizer, rather than waiting on the network.
  let dictate = loadDictate();
  let session = dictate.create({});
  session.start();
  check(
    'very first press, no answer yet: the recognizer starts synchronously inside the tap',
    recognizers.length === 1 && recognizers[0].started === true && state.micOpens === 0,
  );
  await settle();
  session.cancel();
  await tick();
  check('that press fetched the ear in the background', dictate.ear() === 'upload', dictate.ear());

  // Far beyond the old one-minute cache: exactly the press that used to hit the network first.
  fakeNow += TWO_MINUTES;
  const fetchesBefore = state.earFetches;
  const micsBefore = state.micOpens;
  session = dictate.create({});
  session.start(); // not awaited: anything that happens here happens inside the tap
  check(
    'a later press opens the mic synchronously inside the tap',
    state.micOpens === micsBefore + 1,
    state.micOpens - micsBefore,
  );
  check(
    'and refreshes the ear in the background',
    state.earFetches === fetchesBefore + 1,
    state.earFetches - fetchesBefore,
  );
  await settle();
  check('then the recorder is running', recorders[recorders.length - 1].state === 'recording');
  session.cancel();
  await tick();

  // ----- A refresh that fails keeps the last known answer -----
  state.offline = true;
  fakeNow += TWO_MINUTES;
  session = dictate.create({});
  session.start();
  check('offline refresh: the mic still opens inside the tap', state.micOpens === micsBefore + 2);
  await settle();
  check(
    "offline refresh: the ear stays 'upload' instead of falling to none",
    dictate.ear() === 'upload',
    dictate.ear(),
  );
  session.cancel();
  await tick();
  state.offline = false;

  // ----- iPhone without an ear: Web Speech also starts inside the tap -----
  state.earKind = '';
  dictate = loadDictate();
  await dictate.warm();
  const recognizersBeforeWarm = recognizers.length;
  session = dictate.create({});
  session.start();
  await settle();
  check(
    'no ear: Web Speech runs',
    recognizers.length === recognizersBeforeWarm + 1 && lastRecognizer().started === true,
  );
  session.cancel();
  await tick();
  fakeNow += TWO_MINUTES;
  const recognizersBefore = recognizers.length;
  session = dictate.create({});
  session.start();
  check(
    'no ear, later press: the recognizer starts synchronously inside the tap',
    recognizers.length === recognizersBefore + 1 && lastRecognizer().started === true,
    recognizers.length - recognizersBefore,
  );
  check(
    'no ear: no getUserMedia alongside it (one capture per phone)',
    state.micOpens === micsBefore + 2,
  );
  session.cancel();
  await tick();

  // ----- The "mic blocked" note on iPhone points at Safari's real switch (aA > Website Settings) -----
  const composerDictateSrc = readDashboard('composer-dictate.js');
  const viStrings = JSON.parse(readDashboard('i18n/vi.json'));
  const enStrings = JSON.parse(readDashboard('i18n/en.json'));
  check(
    'iPhone has a mic-blocked note of its own',
    /ios \? 'dict\.denied_ios' : 'dict\.denied'/.test(composerDictateSrc),
  );
  check(
    "the note names Safari's aA menu in both languages",
    /aA/.test(viStrings['dict.denied_ios'] || '') && /aA/.test(enStrings['dict.denied_ios'] || ''),
  );

  // ----- Dictation turned off on the iPhone (service-not-allowed) gets its own note -----
  // That note points at Settings > Keyboard rather than at mic permission.
  state.earKind = '';
  dictate = loadDictate();
  await dictate.warm();
  const reportedErrors = [];
  session = dictate.create({ onError: (code) => reportedErrors.push(code) });
  session.start();
  lastRecognizer().onerror({ error: 'service-not-allowed' });
  lastRecognizer().onend();
  await tick();
  check(
    "service-not-allowed is reported as 'service', not as a blocked mic",
    reportedErrors.join(',') === 'service',
    reportedErrors.join(','),
  );
  const composerServiceMapping = /case 'service':\s*return ios \? 'dict\.service_ios'/;
  const teamServiceMapping = /codeVal === 'service'\s*\?\s*isIOS\s*\?\s*'dict\.service_ios'/;
  check(
    "both the composer and the team chat map 'service' to the Dictation note",
    composerServiceMapping.test(composerDictateSrc) &&
      teamServiceMapping.test(readDashboard('teams.js')),
  );
  check(
    'the note says where to turn Dictation on, in both languages',
    /Đọc chính tả/.test(viStrings['dict.service_ios'] || '') &&
      /Dictation/.test(enStrings['dict.service_ios'] || ''),
  );
  check(
    'no dictation note sends an ordinary user off to get a Groq key',
    ['dict.nothing', 'dict.unsupported', 'teams.mic_unsupported'].every(
      (key) => !/Groq/.test(viStrings[key] + enStrings[key]),
    ),
  );

  Date.now = realDateNow;
  if (failures.length) {
    console.log('\nFAIL - test_dictate_inside_tap: ' + failures.length);
    process.exit(1);
  }
  console.log('\nOK - test_dictate_inside_tap: all pass');
}

main();
