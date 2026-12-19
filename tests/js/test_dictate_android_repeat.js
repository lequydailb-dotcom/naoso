/* Dictation on Android builds the text from the whole result list instead of appending each
   draft of a sentence.

   Run: node tests/js/test_dictate_android_repeat.js

   Speaking "tôi bị học chữ ở đây" used to fill the box with
   "tôi tôi tôi tôi bị tôi bị tôi bị học tôi bị học chữ ...". On some phones Chrome for Android
   delivers each new result as the full sentence so far, often marked final, and dictate.js added
   every one of them. The cases below replay that pattern, and also confirm that on a computer
   separate results are still appended unchanged. */
const path = require('path');

const DICTATE_JS = path.join(__dirname, '../..', 'dashboard/dictate.js');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}
const nextTurn = () => new Promise((resolve) => setTimeout(resolve, 0));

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

let recognizers = [];
// Behaves like a real session: results accumulate, and resultIndex marks the first entry that
// changed (an interim entry is overwritten, a final one is followed by a new entry).
class GrowingRecognizer {
  constructor() {
    recognizers.push(this);
    this.list = [];
  }
  start() {}
  stop() {
    this.endSoon();
  }
  abort() {
    this.endSoon();
  }
  endSoon() {
    Promise.resolve().then(() => this.onend && this.onend());
  }
  emit(text, isFinal) {
    const tail = this.list[this.list.length - 1];
    const slot = tail && !tail.isFinal ? this.list.length - 1 : this.list.length;
    this.list[slot] = Object.assign([{ transcript: text }], { isFinal: !!isFinal });
    this.onresult({ resultIndex: slot, results: this.list.slice() });
  }
}

function useDevice(device) {
  Object.defineProperty(globalThis, 'navigator', {
    value: { ...device },
    configurable: true,
    writable: true,
  });
}
global.window = { SpeechRecognition: GrowingRecognizer };
global.fetch = () => Promise.resolve({ json: () => Promise.resolve({ kind: '' }) });
useDevice(MAC);

function loadFresh() {
  delete require.cache[require.resolve(DICTATE_JS)];
  return require(DICTATE_JS);
}
const Dictate = loadFresh();

// ===== buildRun(): the text of one run, computed from its full result list =====

// Entries are either a string (a final result) or [text, isFinal].
function textOf(entries, android) {
  const results = entries.map((entry) => {
    const [text, isFinal] = Array.isArray(entry) ? entry : [entry, true];
    return Object.assign([{ transcript: text }], { isFinal: isFinal !== false });
  });
  return Dictate.buildRun(results, android);
}

// The drafts seen in the owner's screenshot.
const SCREENSHOT_DRAFTS = [
  'tôi',
  'tôi',
  'tôi',
  'tôi bị',
  'tôi bị',
  'tôi bị học',
  'tôi bị học chữ',
  'tôi bị học chữ ở',
  'tôi bị học chữ ở đây',
  'tôi bị học chữ ở đây',
];
check(
  'Android: the drafts from the screenshot collapse into one sentence',
  textOf(SCREENSHOT_DRAFTS, true) === 'tôi bị học chữ ở đây',
);
check(
  'Android: a different sentence after the first is appended',
  textOf(['tôi bị', 'tôi bị học', 'mai gửi nhé'], true) === 'tôi bị học mai gửi nhé',
);
check(
  'Android: a shorter sentence after a longer one stays (it used to disappear)',
  textOf(['tôi về rồi', 'tôi'], true) === 'tôi về rồi tôi',
);
check(
  'Android: drafts that differ only in case or punctuation count as the same',
  textOf(['tôi bị học', 'Tôi bị học chữ.'], true) === 'Tôi bị học chữ.',
);
check(
  'Android: a word merely starting like the previous one is not taken as its draft',
  textOf(['tôi', 'tôii'], true) === 'tôi tôii',
);
check(
  'Android: an interim draft extending the last final replaces it',
  textOf(
    [
      ['tôi bị', true],
      ['tôi bị học chữ', false],
    ],
    true,
  ) === 'tôi bị học chữ',
);
check(
  'computer: every entry stays, repeats included',
  textOf(['alo', 'alo', 'một', 'một hai'], false) === 'alo alo một một hai',
);
check(
  'empty or whitespace entries are dropped, and a null list gives ""',
  textOf(['', '  ', 'xin chào'], true) === 'xin chào' && Dictate.buildRun(null) === '',
);
check('isAndroid() recognises Android only', Dictate.isAndroid(ANDROID) && !Dictate.isAndroid(MAC));

// Start a live dictation on the given device; returns the controller and the texts it reported.
async function startLive(device) {
  recognizers = [];
  useDevice(device);
  const texts = [];
  const ctl = loadFresh().create({ onText: (text) => texts.push(text) });
  ctl.start();
  await nextTurn();
  return { ctl, texts, last: () => texts[texts.length - 1] };
}

async function androidLiveRun() {
  const live = await startLive(ANDROID);
  const first = recognizers[0];
  const replay = [
    ['tôi', false],
    ['tôi', true],
    ['tôi', true],
    ['tôi bị', false],
    ['tôi bị', true],
    ['tôi bị học', true],
    ['tôi bị học chữ', false],
    ['tôi bị học chữ', true],
  ];
  for (const [text, isFinal] of replay) first.emit(text, isFinal);
  check(
    'Android live: the growing draft replaces the last sentence, nothing repeats on screen',
    live.texts.includes('tôi bị học chữ') &&
      !live.texts.some((text) => /tôi tôi|bị tôi/.test(text)),
  );
  first.emit('tôi bị học chữ ở đây', true);
  first.emit('tôi bị học chữ ở đây', true);
  check(
    'Android live: the box ends with the sentence just once',
    live.last() === 'tôi bị học chữ ở đây',
  );
  // Silence makes the browser end the run; the next run keeps what was said and adds to it.
  first.onend();
  recognizers[1].emit('mai gửi nhé', true);
  check(
    'Android: after a restart the earlier sentence stays and the new one follows',
    live.last() === 'tôi bị học chữ ở đây mai gửi nhé',
  );
  live.ctl.cancel();
  await nextTurn();
}

// Computers send separate results; all of them are kept, even an exact repeat.
async function computerLiveRun() {
  const live = await startLive(MAC);
  const run = recognizers[0];
  run.emit('alo', true);
  run.emit('alo', true);
  run.emit('nghe rõ không', false);
  check(
    'computer live: each separate result is kept, the interim comes after them',
    live.last() === 'alo alo nghe rõ không',
  );
  live.ctl.cancel();
  await nextTurn();
}

(async () => {
  await androidLiveRun();
  await computerLiveRun();

  if (failed.length) {
    console.log('\nFAIL - test_dictate_android_repeat: ' + failed.length);
    process.exit(1);
  }
  console.log('\nOK - test_dictate_android_repeat: all pass');
})();
