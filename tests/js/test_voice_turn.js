/* The spoken conversation director (dashboard/voice-turn.js), pure logic run under node.

       node tests/js/test_voice_turn.js

   Voice V1 (voice-call-spec appendix A1). These checks pin the rules borrowed from
   livekit/agents:
     1. Two-level endpointing: a sentence ending in a conjunction or comma waits long, any
        other sentence waits short.
     2. HOLD phrases ("khoan", "đợi chút", "wait"): nothing is sent, the state becomes
        waiting_for_user and reading stops.
     3. STOP phrases ("thôi", "stop"): reading or the turn stops, nothing is sent.
     4. Barge-in pauses first; real words make it a hard stop that remembers what was read,
        no words means playback resumes.
     5. An empty turn is never committed.
     6. Background news is read only when idle, otherwise it waits.
     7. Losing the WebSocket shows reconnecting, above every other state. */
const voiceTurn = require('../../dashboard/voice-turn.js');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}
const hasAction = (actions, type) => actions.some((action) => action.type === type);
const findAction = (actions, type) => actions.find((action) => action.type === type);

// A fresh director with the mic on, after the given setup steps (method names).
function director(...steps) {
  const turn = new voiceTurn.VoiceTurn();
  turn.micOn();
  for (const step of steps) turn[step]();
  return turn;
}
const isWait = (text) => voiceTurn.isWaitPhrase(text);
const isStop = (text) => voiceTurn.isStopPhrase(text);
let actions;

/* ---- 1. Endpointing ---- */
const timing = new voiceTurn.VoiceTurn();
check(
  'defaults are minDelay 800 and maxDelay 2200',
  timing.opts.minDelay === 800 && timing.opts.maxDelay === 2200,
);
const delayCases = [
  ['a finished sentence waits short', 'mở trang việc', 800],
  ["ending in 'và' waits long", 'mở chrome và', 2200],
  ['ending in a comma waits long', 'mở chrome,', 2200],
  ["ending in English 'then' waits long", 'open chrome then', 2200],
];
for (const [label, text, ms] of delayCases) check(label, timing.delayFor(text) === ms);
check('looksUnfinished is false for an empty string', voiceTurn.looksUnfinished('') === false);
timing.micOn();
actions = timing.interim('mở trang');
check(
  'interim arms the endpoint with ms and sets user_speaking',
  hasAction(actions, 'arm_endpoint') && timing.state === 'user_speaking',
);
actions = timing.interim('mở trang việc và');
check('a new interim recomputes the ms (bounce)', findAction(actions, 'arm_endpoint').ms === 2200);

/* ---- 2. HOLD phrases ---- */
check(
  'normalize drops punctuation and lowercases',
  voiceTurn.normalize('  Khoan, ĐÃ! ') === 'khoan đã',
);
check("isWaitPhrase: 'khoan'", isWait('khoan'));
check("isWaitPhrase: 'Khoan đã nhé'", isWait('Khoan đã nhé'));
check("isWaitPhrase: 'Naota ơi, đợi anh chút'", isWait('Naota ơi, đợi anh chút'));
check("isWaitPhrase: 'để mình nghĩ đã'", isWait('để mình nghĩ đã'));
check("isWaitPhrase: 'hold on'", isWait('hold on'));
check("isWaitPhrase: the longer 'khoan, mở chrome' is NOT a hold", !isWait('khoan, mở chrome'));
check("isWaitPhrase: 'đợi' alone", isWait('đợi'));

const holding = director();
holding.interim('khoan');
actions = holding.endpoint('khoan');
check(
  'a HOLD endpoint holds and does not commit',
  hasAction(actions, 'hold') && !hasAction(actions, 'commit'),
);
check('a HOLD endpoint moves to waiting_for_user', holding.state === 'waiting_for_user');
holding.interim('mở trang việc');
check('speaking again while held returns to user_speaking', holding.state === 'user_speaking');
actions = holding.endpoint('mở trang việc');
check('and then it sends normally', hasAction(actions, 'commit') && holding.state === 'processing');

const holdWhileReading = director('ttsStart');
actions = holdWhileReading.endpoint('từ từ');
check(
  'HOLD while Naota reads stops reading and waits',
  hasAction(actions, 'stop_tts') &&
    hasAction(actions, 'hold') &&
    holdWhileReading.state === 'waiting_for_user',
);
holdWhileReading.waitTimeout();
check('after the 90 second wait it is back to listening', holdWhileReading.state === 'listening');

/* ---- 2b. V3: stutters and repeats still HOLD; thinking fillers wait long ---- */
check(
  "V3 isWaitPhrase: repeated 'từ từ đợi đợi đợi chút' still holds",
  isWait('từ từ đợi đợi đợi chút'),
);
check("V3 isWaitPhrase: 'khoan khoan đợi mình chút nhé'", isWait('khoan khoan đợi mình chút nhé'));
check(
  "V3 isWaitPhrase: 'đợi mình xem lại số liệu' has outside words, NOT a hold",
  !isWait('đợi mình xem lại số liệu'),
);
check("V3 isWaitPhrase: 'để mình' lacks a full phrase, NOT a hold", !isWait('để mình'));
check("V3 isStopPhrase: repeated 'thôi thôi dừng lại' is a STOP", isStop('thôi thôi dừng lại'));
check("V3 isStopPhrase: 'thôi dừng việc đó lại' is NOT a STOP", !isStop('thôi dừng việc đó lại'));
const fillerDelays = [
  ["V3 endpointing: ending in 'ừm' waits long", 'cho anh xem doanh thu ừm', 2200],
  ["V3 endpointing: ending in 'kiểu' waits long", 'anh muốn nó kiểu', 2200],
  ["V3 endpointing: 'vậy à' closes a question, waits short", 'hôm nay lỗ vậy à', 800],
  ['calling Naota by name alone waits for the request', 'Naota ơi', 2200],
];
for (const [label, text, ms] of fillerDelays) check(label, timing.delayFor(text) === ms);

/* ---- 3. STOP phrases ---- */
check("isStopPhrase: 'thôi'", isStop('thôi'));
check("isStopPhrase: 'dừng lại đi'", isStop('dừng lại đi'));
check("isStopPhrase: 'stop'", isStop('stop'));
check("isStopPhrase: 'thôi mở chrome' is NOT one", !isStop('thôi mở chrome'));
const stopReading = director('ttsStart');
actions = stopReading.endpoint('thôi');
check(
  'STOP while reading: stop_tts, no commit',
  hasAction(actions, 'stop_tts') &&
    !hasAction(actions, 'commit') &&
    stopReading.state === 'listening',
);
const stopWorking = director('turnStart');
actions = stopWorking.endpoint('dừng lại');
// During a call only pressing the mic again ends the turn; "dừng lại" silences Naota while the
// turn keeps writing.
check(
  'STOP while processing: only stop_tts, NO stop_turn, no commit',
  hasAction(actions, 'stop_tts') &&
    !hasAction(actions, 'stop_turn') &&
    !hasAction(actions, 'commit') &&
    stopWorking.processing === true,
);

/* ---- 4. Barge-in ---- */
const barging = director('turnStart', 'turnDone', 'ttsStart');
check('reading puts the state at speaking', barging.state === 'speaking');
actions = barging.bargeStart();
check(
  'bargeStart pauses tts, listens, state interrupted',
  hasAction(actions, 'pause_tts') &&
    hasAction(actions, 'listen') &&
    barging.state === 'interrupted',
);
check('a second bargeStart while interrupted does nothing', barging.bargeStart().length === 0);
actions = barging.bargeTimeout();
check(
  'no words: resume_tts plus abort_listen, back to speaking',
  hasAction(actions, 'resume_tts') &&
    hasAction(actions, 'abort_listen') &&
    barging.state === 'speaking',
);
barging.bargeStart();
actions = barging.interim('mở');
check(
  'words during the pause: stop_tts with interrupted=true',
  actions.some((action) => action.type === 'stop_tts' && action.interrupted) &&
    barging.state === 'user_speaking',
);
check('an interim during the pause also arms the endpoint', hasAction(actions, 'arm_endpoint'));
barging.setInterruptedAt('Doanh thu tháng này tăng');
actions = barging.endpoint('cho xem chi tiết');
check(
  'the commit carries interruptedAt and then clears it',
  findAction(actions, 'commit').interruptedAt === 'Doanh thu tháng này tăng' &&
    barging.interruptedAt === '',
);
const notReading = new voiceTurn.VoiceTurn();
check('bargeStart while NOT reading does nothing', notReading.bargeStart().length === 0);
check('bargeTimeout while not interrupted does nothing', notReading.bargeTimeout().length === 0);
const punctuationOnly = director('ttsStart', 'bargeStart');
actions = punctuationOnly.interim('...');
check(
  'text with no letters keeps the pause',
  actions.length === 0 && punctuationOnly.state === 'interrupted',
);

/* ---- 5. Empty turns are never committed ---- */
const empty = director();
actions = empty.endpoint('');
check(
  'an empty endpoint does not commit',
  !hasAction(actions, 'commit') && empty.state === 'listening',
);
actions = empty.endpoint('   ...  ');
check('a punctuation-only endpoint does not commit', !hasAction(actions, 'commit'));

/* ---- 6. Deferred background news ---- */
const deferring = director('ttsStart');
check('while speaking canSpeakNow is false', !deferring.canSpeakNow());
deferring.defer('Việc A xong');
actions = deferring.ttsEnd();
check(
  'when reading ends flush_deferred carries the right news',
  actions.some((action) => action.type === 'flush_deferred' && action.texts[0] === 'Việc A xong'),
);
check('the queue is empty after the flush', deferring.deferred.length === 0);
const userTalking = director();
userTalking.interim('đang nói');
check('while the user talks canSpeakNow is false', !userTalking.canSpeakNow());

/* ---- 6b. V3: a progress line when processing runs long ---- */
// Each case starts a turn at t=1000ms, runs its own setup, then asks fillerCheck at some time.
function startedTurn() {
  const turn = director();
  turn.turnStart(1000);
  return turn;
}
const slow = startedTurn();
check('filler: after 1 second with no words, stay quiet', slow.fillerCheck(2000).length === 0);
actions = slow.fillerCheck(3600);
check('filler: past 2.5 seconds with no words, speak_filler', hasAction(actions, 'speak_filler'));
check('filler: said only ONCE per turn', slow.fillerCheck(9000).length === 0);
const spoke = startedTurn();
spoke.noteSpoke();
check('filler: silent once words reached the speaker', spoke.fillerCheck(9000).length === 0);
const toolBusy = startedTurn();
toolBusy.toolCall('pos_statistics');
check(
  'filler: a running tool speaks earlier (1.2 seconds)',
  toolBusy.fillerCheck(2300).length === 1,
);
const finished = startedTurn();
finished.turnDone();
check('filler: silent once the turn is done', finished.fillerCheck(9000).length === 0);
const nextTurn = startedTurn();
nextTurn.fillerCheck(9000);
nextTurn.turnDone();
nextTurn.turnStart(20000);
check('filler: a new turn starts the count over', nextTurn.fillerCheck(23000).length === 1);

/* ---- 7. WebSocket and tools ---- */
const link = director('turnStart');
link.wsDown();
check('WebSocket lost: reconnecting overrides processing', link.state === 'reconnecting');
link.wsUp();
check('WebSocket back: processing again', link.state === 'processing');
actions = link.toolCall('naota_ui');
check(
  'tool_call: processing with the tool name',
  link.state === 'processing' && actions[actions.length - 1].tool === 'naota_ui',
);
link.turnDone();
check('turn_done: back to listening, tool cleared', link.state === 'listening' && link.tool === '');
link.errorMic('not-allowed');
check('mic error: state error', link.state === 'error');
link.clearError();
link.micOff();
check('micOff: idle', link.state === 'idle');
link.setBackground(2);
link.setSlow(true);
check(
  'side flags leave the state alone',
  link.state === 'idle' && link.background === 2 && link.slow === true,
);

if (failed.length) {
  console.log('\nFAIL:', failed.length, failed);
  process.exit(1);
}
console.log('\nOK - voice-turn');
