/* Dictation stop reacts immediately, and the waits that follow run in parallel (2026-11-13).

   Run: node tests/js/test_dictate_stop_fast.js

   On 2026-11-13 the owner reported that pausing dictation was very slow, and so was the step that
   rewrites the sentence properly. The cause: after stop, three waits happened in a row. First the
   browser closed its recognizer (as long as 1.5 s, with the bar still showing a recording), then
   the recorder stopped and its audio was posted to /stt, and only then came the rewrite.
   What this file holds in place:
   - stop announces "transcribing" synchronously and only once, before the recognizer closes;
   - on a computer that has an ear, the recorder stops and POST /stt goes out before the
     recognizer closes, and only one POST is made;
   - the text from the ear is still rewritten, becomes the final text, and the state ends idle;
   - pressing X after stop throws all of it away;
   - recording uses a speech bitrate when the browser can record Opus, never on iOS, and a browser
     that rejects the options still records. */
const path = require('path');

const REPO = path.join(__dirname, '../..');
const DICTATE_JS = path.join(REPO, 'dashboard/dictate.js');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}
const nextTurn = () => new Promise((resolve) => setTimeout(resolve, 0));
async function drain() {
  for (let i = 0; i < 12; i++) await nextTurn();
}

const DESKTOP = {
  userAgent:
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36',
};
const IPHONE = {
  userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15',
  platform: 'iPhone',
  maxTouchPoints: 5,
};

// Everything the fakes record. reset() clears the lists between scenarios.
const seen = {
  recognizers: [],
  recorders: [],
  requests: [], // 'stt' / 'fix', in the order they were made
  events: [], // ordering of stop calls, closes and requests
  reset() {
    this.recognizers = [];
    this.recorders = [];
    this.requests = [];
    this.events = [];
  },
};
let recorderRejectsOptions = false;

// Speech recognizer that only closes when the test calls finish(), the way Chrome holds the run
// open while it settles the last result.
class LingeringRecognizer {
  constructor() {
    seen.recognizers.push(this);
  }
  start() {}
  stop() {
    this.stopped = true;
    seen.events.push('sr.stop');
  }
  abort() {
    this.aborted = true;
  }
  finish() {
    seen.events.push('sr.onend');
    if (this.onend) this.onend();
  }
  hear(text) {
    const finalResult = Object.assign([{ transcript: text }], { isFinal: true });
    this.onresult({ resultIndex: 0, results: [finalResult] });
  }
}

class FakeRecorder {
  constructor(stream, options) {
    if (options && recorderRejectsOptions) throw new Error('NotSupportedError');
    this.options = options;
    this.state = 'inactive';
    this.mimeType = 'audio/webm';
    seen.recorders.push(this);
  }
  start() {
    this.state = 'recording';
    this.ondataavailable({ data: new Blob([new Uint8Array(4000)]) });
  }
  stop() {
    this.state = 'inactive';
    seen.events.push('rec.stop');
    setTimeout(() => this.onstop && this.onstop(), 0);
  }
}
FakeRecorder.isTypeSupported = (type) => type === 'audio/webm;codecs=opus';

Object.defineProperty(globalThis, 'navigator', {
  value: {
    ...DESKTOP,
    mediaDevices: { getUserMedia: () => Promise.resolve({ getTracks: () => [{ stop() {} }] }) },
  },
  configurable: true,
  writable: true,
});
global.window = { SpeechRecognition: LingeringRecognizer };
global.MediaRecorder = FakeRecorder;

const reply = (body) => Promise.resolve({ json: () => Promise.resolve(body) });
global.fetch = (url) => {
  const target = String(url);
  if (target.includes('/voice/ear')) return reply({ kind: 'upload' });
  if (target.includes('/stt/fix')) {
    seen.requests.push('fix');
    seen.events.push('fix');
    return reply({ ok: true, text: 'Naota đã nghe được rồi.' });
  }
  if (target.includes('/stt')) {
    seen.requests.push('stt');
    seen.events.push('stt');
    return reply({ ok: true, text: 'nao ta đã nghe được rồi' });
  }
  return reply({});
};

// Load dictate.js again from disk so module-level state starts empty.
function loadDictate() {
  delete require.cache[require.resolve(DICTATE_JS)];
  return require(DICTATE_JS);
}

// A dictation instance plus the states and texts it reported.
function openSession(dictate) {
  const session = { states: [], texts: [] };
  session.ctl = dictate.create({
    onText: (text, isFinal) => session.texts.push([text, !!isFinal]),
    onState: (state) => session.states.push(state),
  });
  session.lastState = () => session.states[session.states.length - 1];
  session.lastText = () => session.texts[session.texts.length - 1];
  session.anyFinal = () => session.texts.some((entry) => entry[1]);
  session.clear = () => {
    session.states.length = 0;
    session.texts.length = 0;
  };
  return session;
}
const countOf = (list, item) => list.filter((entry) => entry === item).length;

async function scenarioStopWithEar() {
  const dictate = loadDictate();
  await dictate.warm();
  const session = openSession(dictate);
  session.ctl.start();
  await drain();
  seen.recognizers[0].hear('nao ta đã nghe được rồi');
  check(
    'recording: state is listening with a single recorder',
    session.lastState() === 'listening' && seen.recorders.length === 1,
  );
  seen.events = [];
  session.ctl.stop();
  check('stop says transcribing straight away', session.lastState() === 'transcribing');
  check(
    'stop halts the recorder without waiting for the recognizer to close',
    seen.events.includes('rec.stop') && !seen.events.includes('sr.onend'),
  );
  await drain();
  check(
    'the audio is already posted to the ear while the recognizer is still open',
    seen.requests.includes('stt') && !seen.events.includes('sr.onend'),
  );
  session.ctl.start();
  check(
    'tapping the mic while the old run closes does not begin another recording',
    session.ctl.busy() === true && seen.recognizers.length === 1 && seen.recorders.length === 1,
  );
  check(
    'no final text arrives before the recognizer closes',
    !session.anyFinal() && session.lastState() === 'transcribing',
  );
  seen.recognizers[0].finish();
  await drain();
  check('the audio was posted exactly once', countOf(seen.requests, 'stt') === 1);
  check(
    'the ear text was passed through the rewrite after /stt',
    countOf(seen.requests, 'fix') === 1 && seen.events.indexOf('stt') < seen.events.indexOf('fix'),
  );
  check(
    'the final text is the rewritten sentence',
    session.lastText()[0] === 'Naota đã nghe được rồi.' && session.lastText()[1],
  );
  check(
    'transcribing appeared once and the state ended idle',
    countOf(session.states, 'transcribing') === 1 && session.lastState() === 'idle',
  );
}

async function scenarioCancelAfterStop() {
  seen.reset();
  const dictate = loadDictate();
  await dictate.warm();
  const session = openSession(dictate);
  session.ctl.start();
  await drain();
  seen.recognizers[0].hear('bỏ câu này');
  session.ctl.stop();
  await nextTurn();
  session.ctl.cancel();
  await drain();
  check(
    'X after stop: back to idle, nothing final',
    session.lastState() === 'idle' && !session.anyFinal(),
  );
  check('X after stop: the rewrite is never requested', !seen.requests.includes('fix'));
  return { dictate, session };
}

// The controller from the cancel scenario records once more, with its lists cleared first.
async function scenarioNextRecording(session) {
  seen.reset();
  session.clear();
  session.ctl.start();
  await drain();
  seen.recognizers[0].hear('câu mới');
  session.ctl.stop();
  seen.recognizers[0].finish();
  await drain();
  check(
    'the following recording goes through every step again',
    countOf(seen.requests, 'stt') === 1 && session.lastText()[1] && session.lastState() === 'idle',
  );
}

// recorderOptions() is read from the module instance already in use, not a fresh load.
async function scenarioRecorderOptions(dictate) {
  const opusOptions = dictate.recorderOptions(FakeRecorder, DESKTOP);
  check(
    'with Opus available it records Opus at 32 kbit/s',
    opusOptions &&
      opusOptions.mimeType === 'audio/webm;codecs=opus' &&
      opusOptions.audioBitsPerSecond === 32000,
  );
  const lastRunRecorder = seen.recorders[0];
  check(
    'the recorder of the previous run was built with those options',
    lastRunRecorder &&
      lastRunRecorder.options &&
      lastRunRecorder.options.audioBitsPerSecond === 32000,
  );
  check(
    'on iOS the recorder gets no options, as it always did',
    dictate.recorderOptions(FakeRecorder, IPHONE) === undefined,
  );
  check(
    'no Opus support: no options, as before',
    dictate.recorderOptions({ isTypeSupported: () => false }, DESKTOP) === undefined,
  );
  check(
    'no isTypeSupported at all: no options, as before',
    dictate.recorderOptions(function () {}, DESKTOP) === undefined,
  );

  recorderRejectsOptions = true;
  seen.recognizers = [];
  seen.recorders = [];
  seen.requests = [];
  const strict = loadDictate();
  await strict.warm();
  const session = openSession(strict);
  session.ctl.start();
  await drain();
  check(
    'a recorder that rejects the options is made again without them and records',
    seen.recorders.length === 1 &&
      seen.recorders[0].options === undefined &&
      session.lastState() === 'listening',
  );
  session.ctl.stop();
  seen.recognizers[0].finish();
  await drain();
  check(
    'that recording still reaches the ear',
    seen.requests.includes('stt') && session.lastState() === 'idle',
  );
}

(async () => {
  await scenarioStopWithEar();
  const { dictate, session } = await scenarioCancelAfterStop();
  await scenarioNextRecording(session);
  await scenarioRecorderOptions(dictate);

  if (failed.length) {
    console.log('FAIL - test_dictate_stop_fast: ' + failed.length);
    process.exit(1);
  }
  console.log('OK - test_dictate_stop_fast');
})();
