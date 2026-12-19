/* A background job reporting back must NOT lock up the chat box.

       node tests/js/test_viec_nen_khong_khoa_chat.js

   The bug as seen: once a background-run notice appeared, voice stopped answering, new chat
   messages went nowhere and the screen stayed stuck on "thinking".

   Three symptoms, one root, sitting in the line that routes WebSocket frames:

       const t = sid ? (turns[sid] || (turns[sid] = { ... running: true })) : null;

   The `push` frame (a background job dropping its result into the chat) went through that
   line as well. turn_done had already DELETED turns[sid] when the turn ended, so the line
   brought a dead turn back to life with running=true, and no later turn_done would ever clear
   it. The knock-on effects:
     - syncActiveUI read that flag, set isProcessing = true and disabled the send button;
     - sendMessage saw a session "still answering" and silently dropped every later message;
     - the mic hold loop in app.js needs !isProcessing, so the mic never reopened.

   This test RUNS the routing expression lifted from app.js rather than only matching text. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const appJs = fs.readFileSync(path.join(repoRoot, 'dashboard/app.js'), 'utf8');
const VoiceTurnModule = require('../../dashboard/voice-turn.js');

const failed = [];
function check(label, passed, detail) {
  const suffix = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failed.push(label);
}
const includesAction = (actions, type) => actions.some((action) => action.type === type);

// --- 1. lift the whole routing expression out and run it -------------------------------------
const routingMatch = appJs.match(
  /const TURN_FRAMES = \[[\s\S]*?\n\tconst run = !chatId[\s\S]*?: null\);/,
);
check('the frame routing expression is found in app.js', !!routingMatch);
const routingSource = (routingMatch ? routingMatch[0] : 'const run=null;') + '\nreturn run;';
const routeFrame = new Function('turns', 'chatId', 'pkt', routingSource);

const SESSION = 'abc123';
let turns;
let routed;

// The turn has just ended, so turn_done already removed turns[SESSION]; then a push arrives.
turns = {};
routed = routeFrame(turns, SESSION, { type: 'push', content: 'Kết quả việc nền' });
check('a push frame does NOT revive a finished turn', turns[SESSION] === undefined);
check('a push frame routes to null (its receiver draws the message itself)', routed === null);

turns = {};
routed = routeFrame(turns, SESSION, { type: 'inbox' });
check('an inbox frame does not create a turn either', turns[SESSION] === undefined);

// Frames of a REAL turn must still create the buffer and mark it running, even for a background
// session never seen before, because History needs to know that session is busy.
turns = {};
routed = routeFrame(turns, SESSION, { type: 'stream', content: 'xin' });
check(
  'a stream frame still creates a fresh buffer',
  !!turns[SESSION] && turns[SESSION].running === true,
);
check('and routes to the buffer it just created', routed === turns[SESSION]);

turns = {};
routeFrame(turns, SESSION, { type: 'status', content: 'đang nghĩ' });
check(
  'a status frame still creates a fresh buffer',
  !!turns[SESSION] && turns[SESSION].running === true,
);

// While a real turn is running, a push must leave that buffer alone: the background message
// only adds one bubble and the streaming turn carries on.
turns = {};
const liveTurn = { text: 'nửa câu', bubble: {}, spoke: false, running: true };
turns[SESSION] = liveTurn;
routed = routeFrame(turns, SESSION, { type: 'push', content: 'việc nền xong' });
check('with a turn running, push routes to that same buffer, not a new one', routed === liveTurn);
check(
  'with a turn running, push leaves the running flag as it was',
  turns[SESSION].running === true,
);

// The exact sequence the user hit: voice turn ends, turn_done deletes it, the job pushes back.
turns = {};
routeFrame(turns, SESSION, { type: 'stream', content: 'Ừ, để xem ngay.' });
routeFrame(turns, SESSION, { type: 'response', content: 'Ừ, để xem ngay.' });
delete turns[SESSION]; // this is precisely what turn_done does
routeFrame(turns, SESSION, { type: 'push', content: 'Xong việc nền rồi' });
check(
  'REAL CASE: after the background job the session is no longer seen as running',
  !(turns[SESSION] && turns[SESSION].running),
);

// --- 2. sendMessage must not silently drop mic input -----------------------------------------
check(
  'CANARY: the silent drop `if (turns[sid].running) return;` is gone',
  !/if \(turns\[sid\] && turns\[sid\]\.running\) return;/.test(appJs) &&
    !/if \(turns\[chatId\] && turns\[chatId\]\.running\) return;/.test(appJs),
);
// During a call the old turn is no longer stopped (it kept cutting the model off); the sentence
// is queued and sent once the turn ends. Outside a call (one-shot mic) it still stops and sends.
// Typed text goes to the running turn through sendAddon, which since 2026-11-16 also feeds a
// running /goal (sendAddon(note, files, hasGoal)), so the branch spans a few lines.
check(
  'mic input during a call is QUEUED instead of stopping the old turn',
  /if \(!\(fromVoice \|\| talkMode\)\) \{\s*const hasGoal = [^\n]*\n\s*if \(sendAddon\(note, files, hasGoal\)[\s\S]{0,120}?\n\t\t\treturn;\s*\}[\s\S]{0,400}if \(talkMode\) \{\s*queueTurnFiller\(note, options\);\s*return;\s*\}\s*\n\s*stopTurn\(\);/.test(
    appJs,
  ),
);

// --- 3. barging in only silences Naota; the running turn finishes writing --------------------
const turnState = new VoiceTurnModule.VoiceTurn();
turnState.micOn();
turnState.turnStart();
turnState.ttsStart();
check(
  'before the barge-in: processing and speaking',
  turnState.processing === true && turnState.speaking === true,
);
const bargeActions = turnState.bargeConfirmed('doanh thu tuần này');
check(
  'barge-in gives stop_tts and listen, NOT stop_turn',
  includesAction(bargeActions, 'stop_tts') &&
    includesAction(bargeActions, 'listen') &&
    !includesAction(bargeActions, 'stop_turn'),
);
check(
  'after barge-in the turn keeps running (processing unchanged) and Naota stops talking',
  turnState.processing === true && turnState.speaking === false,
);
check(
  'app.js: stop_tts during a running turn mutes the rest of that turn',
  /case 'stop_tts': \{[\s\S]{0,600}if \(openTurn && openTurn\.running\) \{\s*openTurn\.imLoa = true;\s*voiceChunker\.reset\(\);\s*\}/.test(
    appJs,
  ),
);
check(
  'app.js: a muted turn sends no more text to the speaker',
  /function speakChunks\(pieces, run\) \{\s*\n\s*if \(run && run\.imLoa\) return;/.test(appJs),
);

// --- 4. the in-call sentence queue: run the real queueTurnFiller/sendQueuedFiller pair --------
const queueSource = (appJs.match(
  /let fillerQueue = \[\],\s*fillerOpts = null;[\s\S]*?\nfunction sendQueuedFiller\(\) \{[\s\S]*?\n\}/,
) || [''])[0];
check(
  'the queued-sentence function pair can be lifted out',
  queueSource.indexOf('function sendQueuedFiller') > 0,
);

const sentMessages = [];
const draftUpdates = [];
const callState = { handsFree: true, running: true, speaking: false, queue: [] };
// The lifted code expects these app.js globals; the stand-ins read callState live.
const harness = [
  "let talkMode = env.handsFree; const activeSid = 's1';",
  'const turns = { get s1() { return { running: env.running }; } };',
  'const voice = { isSpeaking: () => env.speaking, isPaused: () => false, get speechQueue() { return env.queue; } };',
  queueSource,
  '\nreturn { queue: queueTurnFiller, flush: sendQueuedFiller, pending: () => fillerQueue.slice() };',
].join('');
const sentenceQueue = new Function('env', 'sendMessage', 'nhapGiong', harness)(
  callState,
  (text, opts) => sentMessages.push([text, opts]),
  (text) => draftUpdates.push(text),
);
const JOINED = 'Nói chung là cũng ổn còn cái này nữa';

sentenceQueue.queue('Nói chung là cũng ổn', { x: 1 });
sentenceQueue.queue('còn cái này nữa');
check(
  'two sentences spoken mid-answer are queued and shown as one joined draft',
  sentenceQueue.pending().length === 2 &&
    draftUpdates[draftUpdates.length - 1] === JOINED &&
    sentMessages.length === 0,
);
sentenceQueue.flush();
check('nothing is sent while the old turn still runs', sentMessages.length === 0);
callState.running = false;
callState.speaking = true;
sentenceQueue.flush();
check(
  'turn done but the speaker still talking: not sent yet (the answer is not cut off)',
  sentMessages.length === 0,
);
callState.speaking = false;
sentenceQueue.flush();
const [firstSent] = sentMessages;
check(
  'turn done and speaker quiet: exactly ONE joined message goes out',
  sentMessages.length === 1 && firstSent[0] === JOINED && firstSent[1] && firstSent[1].x === 1,
);
sentenceQueue.flush();
check('flushing again sends nothing twice', sentMessages.length === 1);
check(
  'both turn_done and the end of speech flush the queue',
  /if \(isViewed\) sendQueuedFiller\(\);/.test(appJs) &&
    /onSpeakEnd: \(\) => \{\s*applyActions\(turnTaker\.ttsEnd\(\)\);\s*setTimeout\(sendQueuedFiller, 0\);\s*\}/.test(
      appJs,
    ),
);
check(
  'hanging up drops any queued sentence',
  /fillerQueue = \[\];\s*fillerOpts = null; \/\/ hanging up drops the pending filler/.test(appJs),
);

// With no turn running (say, a background message being read out) no stop_turn is invented.
const idleTurn = new VoiceTurnModule.VoiceTurn();
idleTurn.micOn();
idleTurn.ttsStart();
const idleActions = idleTurn.bargeConfirmed('');
check(
  'no running turn means NO stop_turn',
  !includesAction(idleActions, 'stop_turn') && includesAction(idleActions, 'stop_tts'),
);

console.log(failed.length ? '\n' + failed.length + ' FAIL' : '\nTat ca OK');
process.exit(failed.length ? 1 : 0);
