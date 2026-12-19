/* Each dictation finishes with the main brain rewriting it, using the chat as context.

       node tests/js/test_dictate_polish.js

   The owner's ask, kept as said: "nói xong ấn Enter hoặc ấn tắt thì nó tự dùng mô hình viết
   lại thành câu đúng ngữ cảnh, không phải câu nghe được", "đừng chỉ sửa vài từ, hãy sửa cả cấu
   trúc", "dùng ngay chính mô hình chính". This drives dictate.js create() with a stub
   recognizer, recorder and server, and pins down: at the end the words go to POST /stt/fix with
   `final` and the recent chat messages; the run stays "transcribing" until the rewrite returns,
   and onText receives the REWRITTEN sentence before idle; with an ear (Groq/OpenAI) the ear's
   text is what gets rewritten; a failing or slow server leaves the words as heard; X during the
   rewrite drops everything; recentMessages reads the latest messages. */
const path = require('path');

const DICTATE_PATH = path.join(__dirname, '../..', 'dashboard/dictate.js');
const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}
// Let the stubs' zero-delay timers and promise chains run out.
async function drain() {
  for (let round = 0; round < 12; round++) await new Promise((done) => setTimeout(done, 0));
}

const DESKTOP_UA =
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36';
const REWRITTEN = 'Bạn kiểm tra giúp anh NAOTA đã nghe đúng chưa.';
const EAR_TEXT = 'NAOTA đã nghe được rồi.';

// Shared stub state; each scenario resets it through prepare().
const stub = { recognizers: [], earKind: '', requests: [], fixBehaviour: 'ok' };

class StubRecognizer {
  constructor() {
    stub.recognizers.push(this);
  }
  start() {}
  stop() {
    setTimeout(() => this.onend && this.onend(), 0);
  }
  abort() {}
  say(transcript) {
    const result = Object.assign([{ transcript }], { isFinal: true });
    this.onresult({ resultIndex: 0, results: [result] });
  }
}
class StubRecorder {
  constructor() {
    this.state = 'inactive';
    this.mimeType = 'audio/webm';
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

const fakeStream = { getTracks: () => [{ stop() {} }] };
Object.defineProperty(globalThis, 'navigator', {
  value: {
    userAgent: DESKTOP_UA,
    mediaDevices: { getUserMedia: () => Promise.resolve(fakeStream) },
  },
  configurable: true,
  writable: true,
});
global.window = { SpeechRecognition: StubRecognizer };
global.MediaRecorder = StubRecorder;

const reply = (body) => Promise.resolve({ json: () => Promise.resolve(body) });
global.fetch = (rawUrl, init) => {
  const url = String(rawUrl);
  if (url.includes('/voice/ear')) return reply({ kind: stub.earKind });
  if (url.includes('/stt/fix')) {
    stub.requests.push(JSON.parse(init.body));
    if (stub.fixBehaviour === 'fail') return Promise.reject(new Error('down'));
    if (stub.fixBehaviour === 'hang') return new Promise(() => {});
    return reply({ ok: true, text: REWRITTEN });
  }
  if (url.includes('/stt')) {
    stub.requests.push({ stt: true });
    return reply({ ok: true, text: EAR_TEXT });
  }
  return reply({});
};

// A freshly loaded dictate.js, so module level caches (the ear lookup) start clean.
function loadDictate() {
  delete require.cache[require.resolve(DICTATE_PATH)];
  return require(DICTATE_PATH);
}
function prepare(earKind, fixBehaviour) {
  stub.earKind = earKind;
  stub.recognizers = [];
  stub.requests = [];
  stub.fixBehaviour = fixBehaviour;
}
const chatContext = () => ['Anh vừa thêm Groq', 'Dạ, em đã thấy khoá Groq.'];

// Start a dictation with the given create() options, recording every onText and onState.
async function startDictation(lib, extraOptions) {
  const run = { states: [], texts: [] };
  await lib.warm();
  run.session = lib.create(
    Object.assign(
      {
        onText: (text, isFinal) => run.texts.push([text, !!isFinal]),
        onState: (state) => run.states.push(state),
      },
      extraOptions,
    ),
  );
  run.session.start();
  await drain();
  run.lastText = () => run.texts[run.texts.length - 1];
  run.lastState = () => run.states[run.states.length - 1];
  return run;
}
async function speakThenStop(run, words) {
  stub.recognizers[0].say(words);
  run.session.stop();
  await drain();
}

(async () => {
  /* 1. Browser recognition only, no ear: stop, rewrite returns, then idle. */
  prepare('', 'ok');
  let lib = loadDictate();
  let run = await startDictation(lib, { context: chatContext });
  const heard = 'bạn kiểm tra giúp anh nauta os đã nghe đúng chưa';
  stub.recognizers[0].say(heard);
  check(
    'heard words reach onText while speaking, not marked final',
    run.texts.length === 1 && run.texts[0][0] === heard && !run.texts[0][1],
  );
  run.session.stop();
  await drain();
  const [firstRequest] = stub.requests;
  check(
    'one /stt/fix request carries final and the chat context',
    stub.requests.length === 1 &&
      firstRequest.final === true &&
      firstRequest.text === heard &&
      firstRequest.context.length === 2 &&
      firstRequest.context[0] === 'Anh vừa thêm Groq',
  );
  check('the run sits in transcribing during the rewrite', run.states.includes('transcribing'));
  check(
    'onText receives the rewritten sentence as final',
    run.lastText()[0] === REWRITTEN && run.lastText()[1],
  );
  check(
    'idle comes last, after the rewrite',
    run.lastState() === 'idle' &&
      run.states.lastIndexOf('transcribing') < run.states.lastIndexOf('idle'),
  );

  /* 2. With an ear: the ear's transcript is what gets rewritten. */
  prepare('upload', 'ok');
  lib = loadDictate();
  run = await startDictation(lib, { context: chatContext });
  await speakThenStop(run, 'tra vít ô ét');
  const rewriteRequests = stub.requests.filter((request) => request.final);
  check(
    'ear: /stt goes first, then the rewrite',
    stub.requests[0] && stub.requests[0].stt && rewriteRequests.length === 1,
  );
  check(
    "ear: the rewrite is given the ear's text, not the browser draft",
    rewriteRequests[0] && rewriteRequests[0].text === EAR_TEXT,
  );
  check('ear: the rewritten sentence is the final text', run.lastText()[0] === REWRITTEN);

  /* 3. Server down: the words as heard are kept, never lost. */
  prepare('', 'fail');
  lib = loadDictate();
  run = await startDictation(lib, {});
  await speakThenStop(run, 'giữ nguyên câu này');
  check(
    'failed rewrite: the heard words land as final',
    run.lastText()[0] === 'giữ nguyên câu này' && run.lastText()[1],
  );
  check('failed rewrite: the run still ends idle', run.lastState() === 'idle');

  /* 4. X while the rewrite is outstanding: nothing lands, a single idle. */
  prepare('', 'hang');
  lib = loadDictate();
  run = await startDictation(lib, {});
  await speakThenStop(run, 'bỏ câu này đi');
  check(
    'pending rewrite: the session is busy',
    run.session.busy() && run.lastState() === 'transcribing',
  );
  const textsBeforeCancel = run.texts.length;
  run.session.cancel();
  await drain();
  check(
    'X during the rewrite: idle right away, no final text',
    run.lastState() === 'idle' && run.texts.length === textsBeforeCancel,
  );

  /* 5. polish: false never calls the server (for callers that want the raw words). */
  prepare('', 'ok');
  lib = loadDictate();
  run = await startDictation(lib, { polish: false, onState: () => {} });
  await speakThenStop(run, 'không cần viết lại');
  check(
    'polish: false keeps the words and requests no rewrite',
    stub.requests.length === 0 && run.lastText()[0] === 'không cần viết lại',
  );

  /* 6. polishText stops waiting after its timeout and returns the words. */
  stub.fixBehaviour = 'hang';
  lib = loadDictate();
  const startedAt = Date.now();
  const polished = await lib.polishText('câu chậm', [], 60);
  check(
    'polishText: a slow server gives the words back after the wait',
    polished === 'câu chậm' && Date.now() - startedAt < 1000,
  );

  /* 7. recentMessages: the latest n, trimmed, oldest first. */
  const messageNodes = ['một', '  hai  ba ', '', 'bốn', 'x'.repeat(400)].map((textContent) => ({
    textContent,
  }));
  const recent = lib.recentMessages({ querySelectorAll: () => messageNodes }, '.m', 3);
  check(
    'recentMessages: last 3 non-empty, whitespace folded, long ones cut',
    recent.length === 2 && recent[0] === 'bốn' && recent[1].length === 303,
  );
  check('recentMessages: a missing root gives []', lib.recentMessages(null, '.m').length === 0);

  if (failed.length) {
    console.log('\nFAIL - test_dictate_polish: ' + failed.length);
    process.exit(1);
  }
  console.log('\nOK - test_dictate_polish: all pass');
  process.exit(0);
})();
