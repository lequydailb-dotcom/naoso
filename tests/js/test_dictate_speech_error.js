/* When the browser recognizer errors out, a recording that the upload ear is still making goes on.

       node tests/js/test_dictate_speech_error.js

   On a computer with an upload ear, dictate.js runs Web Speech (for live text) next to a
   MediaRecorder. Chrome's recognizer sometimes dies by itself with "network" and then fires
   onend. The old code reported "failed" there and onend called finish(), so the recording was
   stopped and uploaded before the owner pressed stop. This file pins:
   - "network" followed by onend while recording: no error, still listening, recorder alive,
     nothing uploaded yet;
   - stop then uploads once, shows transcribing, lands the ear's text and returns to idle;
   - that upload carries no browser draft: the draft froze at the error, and the server used to
     reject a longer ear text as "not matching the draft" and keep the cut-off sentence;
   - a run without an error still sends its draft;
   - with Web Speech alone (no recorder) the same error still ends the run as "failed";
   - "not-allowed" still ends the run as "denied", recorder or not. */
const path = require('path');

const dictatePath = path.join(path.join(__dirname, '../..'), 'dashboard/dictate.js');

const failed = [];
function check(label, passed, actual) {
  const detail = passed || actual === undefined ? '' : '  -> ' + JSON.stringify(actual);
  console.log((passed ? 'ok   ' : 'FAIL ') + label + detail);
  if (!passed) failed.push(label);
}

// Let a dozen macrotask turns pass so timers, promises and fake onend/onstop callbacks all run.
async function flushQueue() {
  for (let turn = 0; turn < 12; turn++) await new Promise((resolve) => setTimeout(resolve, 0));
}
const lastOf = (list) => list[list.length - 1];

// What each scenario records; reset by startDictation().
const seen = {
  recognizers: [],
  mediaRecorders: [],
  earRequests: [],
  uploadedDrafts: [],
  earKind: 'upload',
};

// Stand-in for SpeechRecognition. say() pushes an interim result, fail() errors then ends.
class StubRecognizer {
  constructor() {
    seen.recognizers.push(this);
  }
  start() {}
  stop() {
    setTimeout(() => this.onend && this.onend(), 0);
  }
  abort() {}
  say(text) {
    const result = Object.assign([{ transcript: text }], { isFinal: false });
    this.onresult({ resultIndex: 0, results: [result] });
  }
  fail(code) {
    if (this.onerror) this.onerror({ error: code });
    if (this.onend) this.onend();
  }
}

// Stand-in for MediaRecorder: hands out one chunk on start, fires onstop shortly after stop.
class StubMediaRecorder {
  constructor() {
    this.state = 'inactive';
    this.mimeType = 'audio/webm';
    seen.mediaRecorders.push(this);
  }
  start() {
    this.state = 'recording';
    this.ondataavailable({ data: new Blob([new Uint8Array(4000)]) });
  }
  stop() {
    this.state = 'inactive';
    setTimeout(() => this.onstop && this.onstop(), 0);
  }
}

const desktopChrome =
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36';
Object.defineProperty(globalThis, 'navigator', {
  value: {
    userAgent: desktopChrome,
    mediaDevices: { getUserMedia: () => Promise.resolve({ getTracks: () => [{ stop() {} }] }) },
  },
  configurable: true,
  writable: true,
});
global.window = { SpeechRecognition: StubRecognizer };
global.MediaRecorder = StubMediaRecorder;

const reply = (payload) => Promise.resolve({ json: () => Promise.resolve(payload) });
global.fetch = (target, init) => {
  const url = String(target);
  if (/\/stt$/.test(url)) seen.uploadedDrafts.push(init.body.get('draft'));
  if (url.includes('/voice/ear')) return reply({ kind: seen.earKind });
  if (url.includes('/stt/fix')) {
    seen.earRequests.push('fix');
    return reply({ ok: true, text: 'Naota đã nghe hết rồi.' });
  }
  if (url.includes('/stt')) {
    seen.earRequests.push('stt');
    return reply({ ok: true, text: 'naota đã nghe hết rồi' });
  }
  return reply({});
};

// Load dictate.js fresh, set which ear the server reports, and start one dictation run.
async function startDictation(earKind) {
  seen.recognizers = [];
  seen.mediaRecorders = [];
  seen.earRequests = [];
  seen.uploadedDrafts = [];
  seen.earKind = earKind;
  delete require.cache[require.resolve(dictatePath)];
  const Dictate = require(dictatePath);
  const run = { states: [], texts: [], errors: [] };
  await Dictate.warm();
  run.d = Dictate.create({
    onText: (text, isFinal) => run.texts.push([text, !!isFinal]),
    onState: (state) => run.states.push(state),
    onError: (code) => run.errors.push(code),
  });
  run.d.start();
  await flushQueue();
  return run;
}

async function recognizerDiesWhileRecording() {
  const run = await startDictation('upload');
  check(
    'Web Speech and the recorder both run',
    seen.recognizers.length === 1 &&
      seen.mediaRecorders.length === 1 &&
      lastOf(run.states) === 'listening',
  );
  const [recognizer] = seen.recognizers;
  recognizer.say('naota đã nghe');
  recognizer.fail('network');
  await flushQueue();
  check('a network error shows no failure while the recorder runs', run.errors.length === 0);
  check(
    'still listening after the recognizer ended',
    lastOf(run.states) === 'listening' && run.d.active(),
  );
  check(
    'the recorder is still recording',
    seen.mediaRecorders.length === 1 && seen.mediaRecorders[0].state === 'recording',
  );
  check('nothing was sent to the ear yet', seen.earRequests.length === 0);
  check('the recognizer was not started again', seen.recognizers.length === 1);

  run.d.stop();
  await flushQueue();
  const uploads = seen.earRequests.filter((request) => request === 'stt').length;
  const transcribing = run.states.filter((state) => state === 'transcribing').length;
  const finalText = lastOf(run.texts);
  check('stop sends the recording once', uploads === 1);
  check('stop goes transcribing, then idle', transcribing === 1 && lastOf(run.states) === 'idle');
  check(
    "the ear's text lands as the final text",
    finalText[1] && finalText[0] === 'Naota đã nghe hết rồi.',
  );
  check('still no error after stop', run.errors.length === 0);
  check(
    'the partial draft is not sent with the recording',
    seen.uploadedDrafts.length === 1 && seen.uploadedDrafts[0] === '',
    seen.uploadedDrafts,
  );
}

async function cleanRunKeepsDraft() {
  const run = await startDictation('upload');
  seen.recognizers[0].say('naota đã nghe hết rồi');
  run.d.stop();
  await flushQueue();
  check(
    'no error: the draft is sent with the recording',
    seen.uploadedDrafts.length === 1 && seen.uploadedDrafts[0] === 'naota đã nghe hết rồi',
    seen.uploadedDrafts,
  );
}

async function webSpeechOnlyFails() {
  const run = await startDictation('');
  check('no ear: no recorder', seen.recognizers.length === 1 && seen.mediaRecorders.length === 0);
  seen.recognizers[0].fail('network');
  await flushQueue();
  check('no ear: the network error shows failed', run.errors.includes('failed'));
  check('no ear: the run ends idle', lastOf(run.states) === 'idle' && !run.d.active());
}

async function micRefusedEndsRun() {
  const run = await startDictation('upload');
  seen.recognizers[0].fail('not-allowed');
  await flushQueue();
  check('not-allowed still shows denied', run.errors.includes('denied'));
  check(
    'not-allowed still ends the run',
    !run.d.active() &&
      seen.mediaRecorders[0].state === 'inactive' &&
      lastOf(run.states) !== 'listening',
  );
}

(async () => {
  await recognizerDiesWhileRecording();
  await cleanRunKeepsDraft();
  await webSpeechOnlyFails();
  await micRefusedEndsRun();

  console.log(failed.length ? '\nFAILED (' + failed.length + ')' : '\nALL PASS');
  process.exit(failed.length ? 1 : 0);
})();
