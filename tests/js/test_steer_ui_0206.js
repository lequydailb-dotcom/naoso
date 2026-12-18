// send more while Naota is working. Typed text during a running turn goes to the server as action "steer"
// (no more silent return), the send button comes back next to Stop when there is text, and the message's status line
// follows steer_ack / steer_read / steer_turn.
const fs = require('fs');
const path = require('path');
const R = path.join(__dirname, '../..');
const app = fs.readFileSync(path.join(R, 'dashboard/app.js'), 'utf8');
const vi = JSON.parse(fs.readFileSync(path.join(R, 'dashboard/i18n/vi.json'), 'utf8'));
const en = JSON.parse(fs.readFileSync(path.join(R, 'dashboard/i18n/en.json'), 'utf8'));

let fails = 0;
function check(name, ok) {
  console.log((ok ? 'ok   ' : 'FAIL ') + name);
  if (!ok) fails++;
}

check(
  'typed text during a turn is sent as an add-on, not dropped',
  /if \(!\(fromVoice \|\| talkMode\)\) \{\s*const hasGoal = [^\n]*\n\s*if \(sendAddon\(note, files, hasGoal\)/.test(
    app,
  ) && !/if \(!\(fromVoice \|\| talkMode\)\) return;/.test(app),
);
// 2026-11-16: a running /goal round is no longer stopped by typed text; the text joins the goal.
check(
  'typed text during a /goal round joins the goal, no stop',
  /window\.NaotaLenh\.gopBoSung\(chatId, note\)/.test(app) &&
    !/dangCoMucTieu\(\) && !\(fromVoice \|\| talkMode\)\) \{\s*chatInput\.value = '';\s*chatInput\.style\.height = 'auto';\s*stopTurn\(\)/.test(
      app,
    ),
);
check(
  'steer_read tells the goal its round read the message',
  /window\.NaotaLenh\.boSungDaDoc\(pkt\.session_id\)/.test(app) &&
    /pkt\.mode === 'goal'\s*\? 'app\.steer_goal'/.test(app),
);
const g = app.slice(
  app.indexOf('function sendAddon(note, files, goalInfo) {'),
  app.indexOf('function addonStatus(pkt) {'),
);
check(
  'sendAddon sends action steer with the chat id',
  /action: 'steer',\s*session_id: chatId,\s*message: message,\s*client_id: clientId,\s*goal: !!goalInfo,/.test(g),
);
check(
  'the message shows at once with a status line, input cleared',
  /appendUserMessage\(note, fileAtts\)/.test(g) &&
    /steer-note/.test(g) &&
    /chatInput\.value = '';/.test(g),
);
check('files attached go along as their paths', /'\\uD83D\\uDCCE ' \+ item\.path/.test(g));
check(
  'the send button comes back next to Stop when there is text',
  // outside a turn send shows only with text (voice chat sits there otherwise); tested in test_composer_dictate.js.
  /sendBtn\.style\.display = \(busyNow \? canAddon : hasContent\) \? 'flex' : 'none';/.test(app) &&
    /if \(isBusyTurn\) syncBusyUi\(\);/.test(app),
);
check(
  'not in a voice call (that has its own queue)',
  /isBusyTurn &&\s*!handsFreeActive\(\)/.test(app),
);
check(
  'status frames handled and never revive a turn',
  /pkt\.type === 'steer_ack' \|\|\s*pkt\.type === 'steer_read' \|\|\s*pkt\.type === 'steer_turn' \|\|\s*pkt\.type === 'steer_dropped'/.test(
    app,
  ) && !/TURN_FRAMES = \[[^\]]*steer/.test(app),
);
// Stop ended the turn a message waited for (server steer_dropped): its line stops saying it runs next, found by steer id
// or, for a message queued without one, by the client_id it was sent with.
const tb = app.slice(
  app.indexOf('function addonStatus(pkt) {'),
  app.indexOf('function placeTurnLast(run) {'),
);
check(
  'steer_dropped relabels the message by steer id and by client id',
  /pkt\.type === 'steer_dropped'\s*\? 'app\.steer_dropped'/.test(tb) &&
    /addonStatusEls\['s' \+ sessId\], labelKey/.test(tb) &&
    /\(pkt\.client_ids \|\| \[\]\)\.forEach\(\(each\) => saveLabel\(addonStatusEls\[each\], labelKey\)\)/.test(tb),
);
const keys = [
  'app.steer_send',
  'app.steer_sent',
  'app.steer_live',
  'app.steer_after',
  'app.steer_goal',
  'app.steer_read',
  'app.steer_turn',
  'app.steer_dropped',
];
check(
  'strings in both languages',
  keys.every((k) => vi[k] && en[k]),
);
check(
  'no long dashes in the new strings',
  keys.every((k) => !/[–—]/.test(vi[k] + en[k])),
);

if (fails) {
  console.log(`\n${fails} FAILED`);
  process.exit(1);
}
console.log('\nPASS');
