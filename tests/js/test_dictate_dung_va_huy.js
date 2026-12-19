/* On a phone, the stop square and the X button always close the dictation bar.

   Run: node tests/js/test_dictate_dung_va_huy.js

   The report: recording began normally, but afterwards neither stop nor X responded and the
   timer kept counting. There were two separate causes, and both are covered:
   1. Waiting forever. If the browser never follows rec.stop() with onend, if MediaRecorder never
      fires onstop, or if the /stt request hangs, the run never finished; and stop was only
      honoured while the run was still `on`.
   2. The iOS keyboard trap. Stop put the focus in the text box (keyboard up); the next recording
      made that focused box read-only; iOS hid the keyboard but left the page scrolled up, and on
      that shifted page taps meant for X and stop hit the box instead. On touch screens the box now
      gives up focus while recording, and mobile-chat.js scrolls the page back when the keyboard
      closes even though something keeps the focus. */
const fs = require('fs');
const path = require('path');

const REPO = path.join(__dirname, '../..');
const DICTATE_JS = path.join(REPO, 'dashboard/dictate.js');
const readRepo = (rel) => fs.readFileSync(path.join(REPO, rel), 'utf8');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}
const nextTurn = () => new Promise((resolve) => setTimeout(resolve, 0));
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const WATCHDOG_WAIT = 1700; // a little longer than the give-up timers inside dictate.js

const IPHONE = {
  userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15',
  platform: 'iPhone',
  maxTouchPoints: 5,
};

// ===== A browser that never answers =====
const fake = { recognizers: [], recorders: [], earKind: '', sttNeverAnswers: false };

// Like the iPhone in the report: stop() is accepted but onend never comes.
class SilentRecognizer {
  constructor() {
    fake.recognizers.push(this);
  }
  start() {}
  stop() {
    this.stopped = true;
  }
  abort() {
    this.aborted = true;
  }
  hear(text) {
    const interim = Object.assign([{ transcript: text }], { isFinal: false });
    this.onresult({ resultIndex: 0, results: [interim] });
  }
}

// stop() is accepted but onstop never fires.
class StuckRecorder {
  constructor() {
    this.state = 'inactive';
    this.mimeType = 'audio/mp4';
    fake.recorders.push(this);
  }
  start() {
    this.state = 'recording';
    if (this.ondataavailable) this.ondataavailable({ data: new Blob([new Uint8Array(4000)]) });
  }
  stop() {
    this.state = 'inactive';
  }
}

Object.defineProperty(globalThis, 'navigator', {
  value: {
    ...IPHONE,
    mediaDevices: { getUserMedia: () => Promise.resolve({ getTracks: () => [{ stop() {} }] }) },
  },
  configurable: true,
  writable: true,
});
global.window = { SpeechRecognition: SilentRecognizer };
global.MediaRecorder = StuckRecorder;

const answer = (body) => Promise.resolve({ json: () => Promise.resolve(body) });
global.fetch = (url, init) => {
  const target = String(url);
  // The final rewrite hands the words back untouched; this file only cares about stop and X.
  if (target.includes('/stt/fix')) return answer({ ok: true, text: JSON.parse(init.body).text });
  if (target.includes('/voice/ear')) return answer({ kind: fake.earKind });
  if (fake.sttNeverAnswers) return new Promise(() => {});
  return answer({ ok: true, text: 'chữ Groq' });
};

function loadFresh() {
  delete require.cache[require.resolve(DICTATE_JS)];
  return require(DICTATE_JS);
}
// Reset the fakes, load and warm dictate.js (a page asks for the ear before any tap) and build a
// controller with exactly the callbacks given.
async function prepare(callbacks) {
  fake.recognizers = [];
  fake.recorders = [];
  const dictate = loadFresh();
  await dictate.warm();
  return dictate.create(callbacks);
}
const last = (list) => list[list.length - 1];
async function turns(count) {
  for (let i = 0; i < count; i++) await nextTurn();
}

// Web Speech only (phone, no ear) and the browser never closes the run after stop.
async function speechWithoutOnend() {
  fake.earKind = '';
  const states = [];
  const texts = [];
  const mic = await prepare({
    onText: (text) => texts.push(text),
    onState: (state) => states.push(state),
  });
  mic.start();
  await turns(2);
  const run = fake.recognizers[0];
  run.hear('xin chào');
  mic.stop();
  await nextTurn();
  // Since 2026-11-13 the bar stops looking like a recording while the browser is still closing.
  check(
    'Web Speech: just after stop the bar says transcribing, the run still waits on the browser',
    last(states) === 'transcribing' && run.stopped === true && !run.aborted,
  );
  await sleep(WATCHDOG_WAIT);
  check(
    'Web Speech: without onend the run gives up by itself, idle, words kept',
    last(states) === 'idle' && last(texts) === 'xin chào' && run.aborted === true,
  );
}

// Pressing stop twice ends the run without waiting for the watchdog.
async function secondStop() {
  const states = [];
  const mic = await prepare({ onState: (state) => states.push(state) });
  mic.start();
  await turns(2);
  fake.recognizers[0].hear('một');
  mic.stop();
  mic.stop();
  await nextTurn();
  check(
    'stop pressed again while onend is still owed ends the run immediately',
    last(states) === 'idle',
  );
}

const recorderCallbacks = (states, texts) => ({
  onText: (text) => texts.push(text),
  onState: (state) => states.push(state),
  onStream: () => {},
});

// Recorder path (phone with an upload ear) where onstop never fires: what was captured is still
// transcribed.
async function recorderWithoutOnstop() {
  fake.earKind = 'upload';
  const states = [];
  const texts = [];
  const mic = await prepare(recorderCallbacks(states, texts));
  mic.start();
  await turns(4);
  check(
    'recorder: listening, with the recorder owning the mic',
    last(states) === 'listening' && fake.recorders.length === 1,
  );
  mic.stop();
  await nextTurn();
  check('recorder: stop moves to transcribing', last(states) === 'transcribing');
  await sleep(WATCHDOG_WAIT);
  check(
    'recorder: no onstop, yet the audio is sent and its text arrives',
    last(states) === 'idle' && last(texts) === 'chữ Groq',
  );
}

// /stt hangs: X closes the bar at once and any late answer is ignored.
async function hangingTranscription() {
  fake.sttNeverAnswers = true;
  const states = [];
  const texts = [];
  const mic = await prepare(recorderCallbacks(states, texts));
  mic.start();
  await turns(4);
  mic.stop();
  await sleep(WATCHDOG_WAIT);
  check('/stt hanging: the bar is still transcribing', last(states) === 'transcribing');
  mic.cancel();
  await nextTurn();
  check(
    '/stt hanging: X closes the bar straight away',
    last(states) === 'idle' && texts.length === 0,
  );

  const dictateSrc = readRepo('dashboard/dictate.js');
  check(
    '/stt is bounded by a time limit',
    /AbortController/.test(dictateSrc) && /STT_WAIT_MS/.test(dictateSrc),
  );
}

// The iOS keyboard trap can only really be reproduced on a phone, so these read the source.
function keyboardTrapSource() {
  const composer = readRepo('dashboard/composer-dictate.js');
  const between = (from, to) => composer.slice(composer.indexOf(from), composer.indexOf(to));
  const startRecording = between('function startRecording()', 'function stopRecording()');
  check(
    'starting a recording drops the focus from the text box on touch screens',
    /releaseFocus\(box\)/.test(startRecording) &&
      /function releaseFocus\(box\) \{\n\t\tif \(!box \|\| !isTouch\(\) \|\| document\.activeElement !== box\) return;\n\t\ttry \{\n\t\t\tbox\.blur\(\);/.test(
        composer,
      ),
  );
  check(
    'while recording the box cannot grab the focus again',
    /addEventListener\('focus', \(\) => \{\n\t+if \(state\.phase !== 'idle'\) releaseFocus\(box\);/.test(
      composer,
    ),
  );
  const onFinished = between('function onFinished()', 'function errorKey(');
  check(
    'stop does not bring the keyboard up on touch screens',
    /if \(!isTouch\(\)\) placeCaretAtEnd\(box\);/.test(onFinished) &&
      /function placeCaretAtEnd\(box\) \{\n\t\ttry \{\n\t\t\tbox\.focus\(\);/.test(composer),
  );
  const styleCss = readRepo('dashboard/style.css');
  check(
    'CSS: touch screens make the box ignore taps during a recording',
    /@media \(pointer: coarse\) \{\n  \.hud-voice\.dictating \.voice-input \{ pointer-events: none; \}/.test(
      styleCss,
    ),
  );
  const mobileChat = readRepo('dashboard/mobile-chat.js');
  check(
    'mobile-chat.js scrolls the page back once the keyboard closes, focus or not',
    /if \(phone\.matches && keyboardWasUp && !keyboardUp && pageSlid\(\)\) window\.scrollTo\(0, 0\);/.test(
      mobileChat,
    ) &&
      /keyboardWasUp = keyboardUp;/.test(mobileChat) &&
      /function pageSlid\(\) \{\s*return window\.scrollY \|\| document\.documentElement\.scrollTop;/.test(
        mobileChat,
      ),
  );
}

(async () => {
  await speechWithoutOnend();
  await secondStop();
  await recorderWithoutOnstop();
  await hangingTranscription();
  keyboardTrapSource();

  if (failed.length) {
    console.log('\nFAIL - test_dictate_dung_va_huy: ' + failed.length);
    process.exit(1);
  }
  console.log('\nOK - test_dictate_dung_va_huy: all pass');
  // The hung /stt request still has its 45 second limit pending; exit instead of waiting on it.
  process.exit(0);
})();
