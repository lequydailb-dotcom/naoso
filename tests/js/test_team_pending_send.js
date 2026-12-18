// The owner's Team message shows at once as a pending bubble keyed by its client_msg_id, is replaced by the server's
// copy when that arrives (over the socket or the reload), and turns "Not sent" with Try again (same client id, so never
// twice) or Remove (the words go back into the composer) when the POST fails.
//
//     node tests/js/test_team_pending_send.js
'use strict';
const fs = require('fs');
const path = require('path');
const D = path.join(__dirname, '..', '..', 'dashboard');
const T = require(path.join(D, 'teams.js'));
const teamsJs = fs.readFileSync(path.join(D, 'teams.js'), 'utf8');
const css = fs.readFileSync(path.join(D, 'console.css'), 'utf8');
const vi = JSON.parse(fs.readFileSync(path.join(D, 'i18n', 'vi.json'), 'utf8'));
const en = JSON.parse(fs.readFileSync(path.join(D, 'i18n', 'en.json'), 'utf8'));
let fails = 0;
function check(name, cond, extra) {
  console.log((cond ? 'ok   ' : 'FAIL ') + name + (cond || !extra ? '' : '  ' + extra));
  if (!cond) fails++;
}
function fnBody(name) {
  const i = teamsJs.indexOf('\tfunction ' + name + '(');
  return teamsJs.slice(i, teamsJs.indexOf('\n\t}\n', i) + 4);
}

let h = T.pendingHtml({
  cid: 'c-1',
  text: '> Lan: câu cũ\n\nXin <chào>',
  ts: 1792000000,
  state: 'sending',
  atts: [],
});
check(
  'sending: an owner bubble marked pending, keyed by the client id, the words escaped, the quote on top',
  /^<div class="tm-msg tm-msg-owner tm-msg-pending" data-cid="c-1">/.test(h) &&
    h.includes('Xin &lt;chào&gt;') &&
    h.includes('<button type="button" class="tm-quote tm-quote-src" data-quote-src="1"'),
  h,
);
check(
  'sending: a quiet Sending... and no action buttons (nothing to reply to or pin yet)',
  h.includes(vi['app.sending']) && !/data-reply=|data-copy=|data-decision=/.test(h),
);
h = T.pendingHtml({
  cid: 'c-2',
  text: 'x',
  ts: 1,
  state: 'failed',
  err: 'No network',
  atts: [{ name: 'a.png', url: 'blob:1' }, { name: 'b.txt' }],
});
check(
  'failed: Not sent (the reason in the tooltip), Try again and Remove for that client id',
  /tm-msg-pending is-failed/.test(h) &&
    h.includes('title="No network">' + vi['teams.send_failed']) &&
    h.includes('data-out-retry="c-2"') &&
    h.includes('data-out-drop="c-2"') &&
    h.includes(vi['teams.retry_action']),
  h,
);
check(
  'pending files show from the local preview',
  h.includes('<img src="blob:1"') && h.includes('b.txt'),
);
check(
  'i18n: both languages',
  !!vi['teams.send_failed'] &&
    !!en['teams.send_failed'] &&
    !!vi['teams.send_remove'] &&
    !!en['teams.send_remove'],
);

const send = fnBody('sendFn');
check(
  'send: queues the message with a fresh client id and frees the composer before the POST',
  /var outboxEntry = \{\s*cid: newClientId\(\),/.test(send) &&
    /client_msg_id: outboxEntry\.cid/.test(send) &&
    /state\.outbox\.push\(outboxEntry\);/.test(send) &&
    send.indexOf("inputEl.value = '';") < send.indexOf('sendOutboxEntry(outboxEntry);') &&
    /renderMessages\(true\);/.test(send),
);
const post = fnBody('sendOutboxEntry');
check(
  "POST ok: kept as sent until the server's copy is really in the list (a failed or late reload no longer " +
    "takes the owner's message away)",
  /outboxEntry\.state = 'sent';/.test(post) &&
    /fetchMessages\(false\)\.then\(function \(\) \{\s*trimOutbox\(\);\s*renderMessages\(false\);\s*\}\);/.test(
      post,
    ) &&
    !/discardEntry\(outboxEntry, true\)/.test(post),
);
const prune = fnBody('trimOutbox');
check(
  'pruneOutbox drops only delivered entries whose copy is on screen',
  /part\.state === 'sent' && \(haveSet\[part\.cid\] \|\| \(part\.mid && idList\[Number\(part\.mid\)\]\)\)/.test(
    prune,
  ) && /discardEntry\(part, true\)/.test(prune),
);
h = T.pendingHtml({ cid: 'c-3', text: 'x', ts: 1, state: 'sent', atts: [] });
check(
  'delivered but not on screen yet: says Sent, never Sending... forever',
  h.includes(vi['teams.sent_ok']) &&
    !h.includes(vi['app.sending']) &&
    vi['teams.sent_ok'] === 'Đã gửi' &&
    en['teams.sent_ok'] === 'Sent',
  h,
);
check(
  'sending while one job is filtered goes back to the whole chat, where the message lands',
  /if \(state\.filterTask\) \{\s*state\.filterTask = '';\s*state\.taskDetail = null;\s*renderFilterbar\(\);\s*\}/.test(
    send,
  ) && send.indexOf("state.filterTask = ''") < send.indexOf('sendOutboxEntry(outboxEntry);'),
);
const lm = fnBody('fetchMessages');
check(
  'only the latest load of the newest page replaces the list (a late older load is ignored)',
  /var sequence = olderList \? state\.msgsSeq : \(state\.msgsSeq = \(state\.msgsSeq \|\| 0\) \+ 1\);/.test(lm) &&
    /sequence !== state\.msgsSeq\s*\)\s*return;/.test(lm),
);
check(
  'messages the socket brought while the load was on its way are kept',
  /received = received\.concat\(\s*state\.msgs\.filter\(function \(msg\) \{\s*return Number\(msg\.id\) > lastItem;\s*\}\),\s*\);/.test(
    lm,
  ),
);
check(
  'refused (4xx) with an empty composer: the draft goes back with the error, as before',
  /resp\.code >= 400 &&\s*resp\.code < 500 &&\s*field &&\s*!field\.value\.trim\(\)/.test(post) &&
    /field\.value = outboxEntry\.typed;/.test(post) &&
    /showError\(resp\);\s*renderHint\(\);/.test(post),
);
check(
  'network error, timeout or 5xx: Not sent',
  /hasFailed\(tr\('teams\.err_network'\)\)/.test(post) &&
    /outboxEntry\.state = 'failed';\s*outboxEntry\.err = whyVal;/.test(post),
);
check(
  "the server's copy replaces the bubble as soon as it is in the list (socket or reload), matched by client id or id",
  /if \(msg\.client_msg_id\) haveSet\[msg\.client_msg_id\] = true;/.test(fnBody('pendingRows')) &&
    /return state\.outbox\.filter\(function \(part\) \{\s*return !haveSet\[part\.cid\] && !\(part\.mid && idList\[Number\(part\.mid\)\]\);\s*\}\);/.test(
      fnBody('pendingRows'),
    ) &&
    /pendingRows\(\)\.forEach\(function \(part\) \{\s*itemList\.push\(\{ key: 'p' \+ part\.cid, html: pendingHtml\(part\) \}\);\s*\}\);/.test(
      teamsJs,
    ),
);
check(
  'Try again re-posts the same entry (same body, same client id)',
  /if \(openEl && openEl\.state === 'failed'\) \{\s*sendOutboxEntry\(openEl\);\s*renderMessages\(false\);\s*\}/.test(teamsJs),
);
check('Remove puts the words back into an empty composer', /optIdx\.value = openDetails\.typed;/.test(teamsJs));
check(
  'a team switch empties the outbox; a pending bubble is not swiped',
  /state\.outbox = \[\];\s*haltReveal\(\);/.test(teamsJs) &&
    /!msg\.classList\.contains\('tm-msg-pending'\)/.test(teamsJs),
);
check(
  'CSS: pending faded, failed in red, 16px on phones',
  /\.tm-msg-pending \.tm-bubble \{ opacity: \.72; \}/.test(css) &&
    /@media \(pointer: coarse\) \{ \.tm-pending-st \{ font-size: 16px; \} \}/.test(css),
);

if (fails) {
  console.log('\nFAIL - test_team_pending_send: ' + fails);
  process.exit(1);
}
console.log('\nOK - test_team_pending_send');
