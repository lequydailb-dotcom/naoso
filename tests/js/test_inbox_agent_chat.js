// "Bàn với Agent" and the comment-thread fixes on the Conversations page.
//
//   node tests/js/test_inbox_agent_chat.js
//
// The approved mockup: tabs "Thông tin | Bàn với Agent" where the panel title was, a quick button in the chat head, a
// wider panel for the agent tab, reply and rule cards whose buttons the owner presses. Comment threads: the customer's
// name on every comment, Reply and Message privately under each one, a private message living in the private chat.
const fs = require('fs');
const path = require('path');
const ROOT = path.join(__dirname, '..', '..');
const read = (f) => fs.readFileSync(path.join(ROOT, f), 'utf8');
const CV = read('dashboard/conversations.js');
const AG = read('dashboard/inbox-agent-chat.js');
const CSS = read('dashboard/inbox-v5.css');
const HTML = read('dashboard/index.html');
const LIST = read('dashboard/chat-list.js');
const vi = JSON.parse(read('dashboard/i18n/vi.json'));
const en = JSON.parse(read('dashboard/i18n/en.json'));

let fails = 0;
function check(name, ok, extra) {
  console.log((ok ? 'ok   ' : 'FAIL ') + name + (!ok && extra ? '  [' + extra + ']' : ''));
  if (!ok) fails++;
}
// A function's source, from `head` to the closing brace at the same indent (spaces or a tab).
const fn = (src, head) => {
  const i = src.indexOf(head);
  if (i < 0) return '';
  const indent = head.match(/^\s*/)[0];
  return src.slice(i, src.indexOf('\n' + indent + '}\n', i) + indent.length + 2);
};
// conversations.js is indented with tabs: its functions end at "\n\t}\n".
const fnT = (src, head) => {
  const i = src.indexOf(head);
  return i < 0 ? '' : src.slice(i, src.indexOf('\n\t}\n', i) + 4);
};

// ---- loading ----
const lazy = HTML.indexOf('"/static/inbox-agent-chat.js'),
  conv = HTML.indexOf('"/static/conversations.js');
check(
  "the agent tab's file loads with the Conversations page, before conversations.js",
  lazy > 0 && lazy < conv,
);

// ---- the head and the panel ----
const vt = CV.slice(CV.indexOf('\tfunction drawThread() {'), CV.indexOf('\tfunction setSheet('));
check(
  'a quick button in the chat head, only when the chat has a bot, with a spoken label',
  /\(conv\.bot_id\s*\? '<button type="button" class="s-btn-ghost ib-agent-btn" aria-expanded="'/.test(
    vt,
  ) && /'" aria-label="' \+\s*esc\(window\.t\('ib\.ag_open'\)\)/.test(vt),
);
check(
  'Info and the quick button each open their own tab; the button of the tab showing closes the panel',
  /var infoBtn = threadEl\.querySelector\('\.ib-info-btn'\);\s*if \(infoBtn\)\s*infoBtn\.onclick = function \(\) \{\s*openPanel\('info'\);\s*\};/.test(
    vt,
  ) &&
    /openPanel\('agent'\)/.test(vt) &&
    /if \(infoOpen\(\) && _infoTab === tabId\) \{\s*setInfo\(false\);\s*return;\s*\}/.test(
      fnT(CV, '\tfunction openPanel(tabId) {'),
    ),
);
check(
  'the panel head holds the two tabs (only with a bot), then the close button',
  /tabHtml\('info', 'user-round', t\('ib\.info'\)\) \+\s*tabHtml\('agent', 'messages-square', t\('ib\.ag_tab'\)\)/.test(
    CV,
  ) && /role="tab" data-tab="/.test(CV),
);
const pa = fnT(CV, '\tfunction paintAgentTab(panel, conv) {');
check(
  "the agent tab is drawn once per chat and kept across the chat's 5-second redraws",
  /var existing = panel\.querySelector\('\.ag-pane\[data-conv="' \+ conv\.id \+ '"\]'\);/.test(
    pa,
  ) && /if \(existing\) \{\s*agentApi\.refresh\(conv\);\s*return;\s*\}/.test(pa),
);
check(
  'a message sent from a reply card shows in the chat at once',
  /onSent: function \(\) \{\s*refreshChat\(\);\s*\}/.test(pa) && !/onDraft/.test(pa),
);
check(
  "other ways into Info (tags, the phone's sheet) open the Info tab",
  /_tagErr = '';\s*_infoTab = 'info';\s*setInfo\(true\);/.test(CV) &&
    /ib-mso-info'\)\) \{\s*_infoTab = 'info';\s*setInfo\(true\);\s*\}/.test(CV),
);
check('the agent tab is wider', /\.ib-v5 \.ht-info\.ag-on \{ width: 420px;/.test(CSS));

// ---- the agent module ----
check(
  'its box is the shared reply box: list continuation (chat-list.js) covers it',
  AG.includes('<div class="ib-cin">') &&
    AG.includes('<textarea') &&
    LIST.includes('.ib-cin textarea'),
);
check(
  'Enter follows the main chat (NaotaActs.enterSends), the mic goes through NaotaDictate',
  /acts\.enterSends\(ev, composing\(\)\)/.test(AG) && /window\.NaotaDictate/.test(AG),
);
check(
  "no robot icon in the inbox: the agent's own icon or the A.I. sparkles",
  !/ic\(['"]bot['"]\)/.test(AG) && /'sparkles'/.test(AG),
);
const face = fn(AG, '\tfunction agentFace(id, size) {');
check(
  "the head and every answer show the agent's own face (NaotaAvatar, its slug and avatar), not the bot's icon first",
  /avatars\.html\(\s*\{ slug: agent\.slug, avatar: agent\.avatar \|\| undefined \},\s*size,\s*'idle',?\s*\)/.test(face) &&
    face.indexOf('avatars.html(') < face.indexOf('bot_icon') &&
    /agentFace\(c\.id, 38\)/.test(AG) &&
    /agentFace\(c\.id, 24\)/.test(AG) &&
    /agentFace\(discussion\.id, 24\)/.test(AG),
);
check(
  'the face fills its box without the tinted tile; small faces stand still',
  /\.ag-ava\.is-face \{ background: none;/.test(CSS) &&
    /\.ag-ava\.is-face \.agent-avatar svg \{ width: 100%; height: 100%; \}/.test(CSS) &&
    /\.ag-ava\.sm\.is-face \.aa-eyes \{ animation: none; \}/.test(CSS),
);
check(
  'every opening of the tab reads the agent again, so a face changed on the Partners page shows without a reload',
  /if \(!discussion\.loading\) load\(c\);/.test(fn(AG, '\tfunction mount(box, c, deps) {')) &&
    !/if \(!discussion\.loaded && !discussion\.loading\) load\(c\);/.test(AG),
);
check(
  "the 5-second redraw keeps an unchanged head, and the running turn's tick only updates its words",
  /if \(head\._drawn !== html\) \{\s*head\._drawn = html;\s*head\.innerHTML = html;\s*\}/.test(AG) &&
    /stageText\.textContent = workStage\(discussion\);/.test(fn(AG, '\tfunction paintWork(id) {')),
);
check(
  'a turn streams its stages, as Naota soạn',
  /\/agent-chat', \{\s*method: 'POST',\s*body: ctx\.fd\(\{ text: words, stream: '1',/.test(AG) &&
    /ctx\.readStream\(res,/.test(AG),
);
// ---- + and Stop (third pass) ----
check(
  "+ and its picker live in the box (iOS keeps a picker that is in the page), with the reply box's chips",
  /'<button type="button" class="s-btn-ghost ' \+\s*classes/.test(AG) &&
    AG.includes("ghostIconButton('ib-plus ag-plus', 'ht.file_add', 'plus')") &&
    AG.includes('<input type="file" class="ag-plus-in" hidden multiple>') &&
    AG.includes('class="ib-files ag-files"') &&
    /addFiles\(c, Array\.prototype\.slice\.call\(picker\.files/.test(AG),
);
check(
  'files go to /upload and their staged paths ride with the message',
  /fetch\('\/upload', \{ method: 'POST'/.test(AG) &&
    /var paths = atts\.length\s*\? JSON\.stringify\(\s*atts\.map\(function \(att\) \{\s*return att\.path;\s*\}\),?\s*\)/.test(
      AG,
    ) &&
    /files: paths \}/.test(AG),
);
check(
  'a pasted picture joins the files',
  /area\.onpaste = function \(ev\)/.test(AG) && /addFiles\(c, pasted\)/.test(AG),
);
check(
  'a file still uploading or failed holds the send back, never dropped silently',
  /ctx\.toast\(tr\('ib\.ag_att_wait'\)\);\s*return false;/.test(AG) &&
    /ctx\.toast\(tr\('ib\.ag_att_failed'\)\);\s*return false;/.test(AG) &&
    /if \(!attachmentsReady\(discussion\)\) return;/.test(AG) &&
    /if \(!spoken && !attachmentsReady\(discussion\)\) return;/.test(AG),
);
check("the owner's bubble shows the files it carried", /filesSentHtml\(message\.files\)/.test(AG));
const ps = fn(AG, '\tfunction paintSend(id) {');
check(
  'while the agent answers, Send turns into Stop (square, red) and calls the stop route',
  /ctx\.ic\('square'\)/.test(ps) &&
    /classList\.toggle\('is-stop', stop\)/.test(ps) &&
    /if \(stateOf\(c\.id\)\.busy && !hasDraft\(c\.id\)\) stop\(c\);\s*else send\(c, area\.value\);/.test(
      AG,
    ) &&
    /agent-chat\/stop', \{ method: 'POST' \}/.test(AG) &&
    /\.ib-v5 \.ib-cin \.ag-send\.is-stop \{ background: var\(--red\);/.test(CSS),
);
check(
  'a stopped turn says so instead of showing an error',
  /body\.code === 'stopped'/.test(AG) && /'ib\.ag_stopped'/.test(AG),
);
check(
  'the + and Stop labels exist in both languages',
  [
    'ib.ag_stop',
    'ib.ag_stopping',
    'ib.ag_stopped',
    'ib.ag_att_wait',
    'ib.ag_att_failed',
    'ib.ag_att_max',
  ].every((k) => vi[k] && en[k]),
);
check(
  'reply card: Send to the customer and Copy; rule card: every customer or this one, Save, Dismiss, Undo',
  /agent-chat\/send/.test(AG) &&
    !/agent-chat\/reply/.test(AG) &&
    /agent-chat\/rule/.test(AG) &&
    /scopeOption\(groupName, 'all', 'ib\.ag_all', 'ib\.ag_all_d', true\)/.test(AG) &&
    /scopeOption\(groupName, 'one', 'ib\.ag_one', 'ib\.ag_one_d', false\)/.test(AG) &&
    /\(checked \? ' checked' : ''\)/.test(AG) &&
    /ag-undo/.test(AG) &&
    /ag-copy/.test(AG),
);
check('the long explanation sits behind (i)', /info\.body\(ctx\.esc\(tr\('ib\.ag_info'\)\)\)/.test(AG));
check(
  'the panel says when the chat has no bot or the bot has no agent',
  /'ib\.ag_no_bot' : 'ib\.ag_no_agent'/.test(AG),
);

check(
  'the Naota Gate block stays last in the context block list (its label reads it from the end)',
  /const CONTEXT_BLOCKS = \[[^\]]*'\[CUSTOMER CHAT:',\s*'\[GỬI QUA NAOTA GATE:',?\s*\];/.test(
    read('dashboard/app.js'),
  ),
);
check(
  "Info lists this chat's own rules, each removed with its X",
  /'<div class="ib-sec ib-rules">/.test(CV) &&
    /agent-chat\/rule', \{\s*method: 'POST',\s*body: fd\(\{ text: rule\.text, action: 'undo' \}\),?\s*\}\)/.test(
      CV,
    ),
);
// The reply card (second pass): edited in place, sent from the card, then kept faded with a Sent mark.
const ph = fn(AG, '\tfunction replyCardHtml(part, partIndex, messageIndex, c) {');
const sc = fn(AG, '\tasync function sendCard(c, messageIndex, partIndex, text) {');
check(
  'the reply card is edited in place, what is typed kept per card across redraws',
  /<textarea class="ag-q ag-edit"/.test(ph) &&
    /var hasEdit = key && discussion\.edits && discussion\.edits\[key\] != null;/.test(ph) &&
    /var wording = hasEdit \? discussion\.edits\[key\] : part\.text;/.test(ph) &&
    /stateOf\(c\.id\)\.edits\[part\.key\] = editor\.value;/.test(AG),
);
check(
  "Send sends the words in the card with the card's key, not the agent's first version",
  /var wording = editor \? editor\.value : part\.text;/.test(AG) &&
    /if \(has\('ag-sendc'\)\) \{\s*sendCard\(c, messageIndex, partIndex, wording\);/.test(AG) &&
    /ctx\.fd\(\{ text: words, key: part\.key \}\)/.test(sc),
);
check(
  'one send at a time; a refusal reloads the discussion',
  /if \(!part \|\| !part\.key \|\| !words \|\| discussion\.sending\) return;/.test(sc) &&
    /load\(c\);/.test(sc),
);
check(
  'once sent the card stays, faded, with the words that went out and a Sent mark',
  /cardAttrs\('ag-reply sent', messageIndex, partIndex\)/.test(ph) &&
    /'<div class="ag-card ' \+\s*kind \+/.test(AG) &&
    /part\.sent_text \|\| part\.text/.test(ph) &&
    /'ib\.ag_sent'\)\) \+/.test(ph) &&
    /\.ag-reply\.sent \{ opacity: \.62;/.test(CSS) &&
    /card\.state = 'sent';\s*card\.sent_text = answer\.sent_text;/.test(sc),
);
check(
  'on a comment thread the card says its Send replies publicly under the comment',
  /isPublic: function \(entry\) \{\s*return isComment\(entry\);\s*\}/.test(pa) &&
    /isPublic \? 'ib\.ag_send_pub' : 'ib\.ag_send'/.test(ph) &&
    /isPublic \? 'ib\.ag_sent_pub' : 'ib\.ag_sent'/.test(ph) &&
    vi['ib.ag_send_pub'] === 'Trả lời công khai' &&
    !!en['ib.ag_sent_pub'],
);
check(
  'a card being edited keeps its caret when the list is drawn again',
  /var editing = rememberEditor\(list\);\s*list\.innerHTML = html;[\s\S]*restoreEditor\(list, editing\);/.test(
    fn(AG, '\tfunction paintMsgs(id) {'),
  ) &&
    /editor\.focus\(\{ preventScroll: true \}\);\s*editor\.setSelectionRange\(saved\.range\[0\], saved\.range\[1\]\);/.test(
      fn(AG, '\tfunction restoreEditor(list, saved) {'),
    ),
);
check(
  'the head counts at most the 30 messages a turn carries',
  /Math\.min\(Number\(c\.message_count\) \|\| 0, 30\)/.test(AG),
);

// ---- comment threads ----
const rm = fnT(CV, '\tfunction renderMessage(msg) {');
check(
  'a comment thread names who wrote each comment',
  /var commentThread = !!\(_conv && isComment\(_conv\)\);/.test(rm) &&
    /_conv\.chat_type !== 'group' && !commentThread\)\s*senderLabel = '';/.test(rm),
);
check(
  'Reply and Message privately under every customer comment',
  /commentThread && align === 'khach' \? cmtActsHtml\(msg\)/.test(rm) &&
    /data-cmt-reply="/.test(CV) &&
    /data-cmt-priv="/.test(CV),
);
check(
  'Reply sends with the comment it answers',
  /fd\(replyTarget \? \{ text: text, reply_to: replyTarget\.mid \} : \{ text: text \}\)/.test(CV),
);
check(
  'Message privately opens the private chat when there is one, else starts it there',
  /\/private-chat\?comment_id=/.test(CV) &&
    /if \(resp && resp\.dm_conversation_id\) \{\s*await openConv\(resp\.dm_conversation_id\);\s*return;\s*\}/.test(
      CV,
    ) &&
    /comment_id: privTarget\.cid/.test(CV) &&
    /await openConv\(dmId\);/.test(CV),
);
// "Message privately" with no private chat yet (second pass): the chat pane becomes that private chat, apart
// from the comment thread, and says nothing was sent privately yet; no line over the comment's reply box any more.
const pvh = fnT(CV, '\tfunction privateViewHtml(conv, target) {');
check(
  'Message privately with no private chat yet turns the pane into that private chat, not a line over the reply box',
  /threadEl\.innerHTML = priv\s*\? privateViewHtml\(conv, priv\) \+ composeHtml\(conv\)\s*:/.test(
    vt,
  ) &&
    /var priv = privOn\(conv\);/.test(vt) &&
    /\(privTarget \? '' : cmtTargetHtml\(conv, replyTarget\)\)/.test(CV) &&
    !/ht-cmt-target' \+\s*\((priv|privTarget)\b/.test(CV),
);
check(
  'the private chat view says plainly that nothing was sent privately, by the owner or the A.I.',
  /t\('ht\.priv_none', \{ name: personName \}\)/.test(pvh) &&
    /t\('ht\.priv_none_d'\)/.test(pvh) &&
    /cả từ bạn lẫn A\.I\./.test(vi['ht.priv_none_d'] || '') &&
    /the A\.I\./.test(en['ht.priv_none_d'] || ''),
);
check(
  'it names the person, the network and the comment it answers, with the (i) on how private messages work',
  /chipOf\(dmConv\)/.test(pvh) &&
    /t\('ht\.priv_from', \{ name: personName \}\)/.test(pvh) &&
    /infoBody\(esc\(t\('ht\.priv_how'\)\)\)/.test(pvh),
);
check(
  'its back arrow returns to the comment thread (on every width), not out of the chat',
  /\.ht-back'\)\.onclick = priv \? closePrivate : closeThread;/.test(vt) &&
    /\.ib-v5 \.ht-priv-head \.ht-back \{ display: inline-flex;/.test(
      read('dashboard/inbox-compact.css'),
    ) &&
    /_privFor = null;\s*_threadSig = '';\s*drawThread\(\);/.test(
      fnT(CV, '\tfunction closePrivate() {'),
    ),
);
check(
  'opening another chat or going back to the list closes it',
  /_privFor = null;\s*_cmtReply = null;\s*_msheet = false;\s*dropMic\(\);\s*\}/.test(
    fnT(CV, '\tasync function openConv(convId) {'),
  ) &&
    /_infoN = false;\s*_msheet = false;\s*_privFor = null;\s*_cmtReply = null;/.test(
      fnT(CV, '\tfunction closeThread() {'),
    ),
);
check(
  "the private chat view never shows the thread's comments: new ones wait, older ones are not loaded into it",
  /if \(incoming\.length && !privOn\(_conv\)\) appendMessages\(incoming\);/.test(CV) &&
    /if \(_chon !== convId \|\| privOn\(_conv\)\) \{\s*_olderLoading = false;\s*return;\s*\}/.test(
      fnT(CV, '\tasync function loadOlder() {'),
    ),
);
check(
  'the public answer box and each private message box keep their own words: switching never carries them over',
  /data-box="' \+\s*esc\(boxKeyOf\(conv\)\) \+\s*'"/.test(CV) &&
    /function boxKeyOf\(conv\) \{\s*var priv = privOn\(conv\);\s*return \(conv && conv\.id\) \+ \(priv \? ':priv:' \+ priv\.cid : ':pub'\);\s*\}/.test(
      CV,
    ) &&
    /if \(prevKey !== nextKey\) \{/.test(vt) &&
    /if \(prevKey\) \{\s*if \(typedText\) _boxText\[prevKey\] = typedText;\s*else delete _boxText\[prevKey\];\s*\}/.test(
      vt,
    ) &&
    /typedText = _boxText\[nextKey\] \|\| '';/.test(vt),
);
check(
  "a chat's typed words stay with that chat: another chat or the list keeps them for its return",
  /stashBox\(\);\s*var threadEl = _host\.querySelector\('\.ht-thread'\);/.test(
    fnT(CV, '\tasync function openConv(convId) {'),
  ) &&
    /stashBox\(\);\s*var threadEl = _host\.querySelector\('\.ht-thread'\);/.test(
      fnT(CV, '\tfunction closeThread() {'),
    ),
);
check(
  'switching between the comment and its private view stops a recording, so dictated words stay in their box',
  /dropMic\(\);\s*_privFor = null;/.test(fnT(CV, '\tfunction closePrivate() {')) &&
    /dropMic\(\);\s*_cmtReply = null;\s*_privFor = \{/.test(
      fnT(CV, '\tasync function cmtPrivate(conv, msgId) {'),
    ),
);
const gs = fnT(CV, '\tasync function sendReply(conv) {');
check(
  'words that went out leave their box even if the owner left while they were sending (no second send on return)',
  /var fromBox = input\.getAttribute\('data-box'\) \|\| '';/.test(gs) &&
    /clearSent\(fromBox, text\);\s*input\.value = '';/.test(gs) &&
    /clearSent\(fromBox, text\);\s*text = '';\s*input\.value = '';/.test(gs) &&
    /if \(String\(_boxText\[boxKey\] \|\| ''\)\.trim\(\) === sentTrim\) delete _boxText\[boxKey\];/.test(
      fnT(CV, '\tfunction clearSent(boxKey, sentText) {'),
    ),
);
check(
  "answer now: a failed send's words go back to that chat's box, never to a box shown meanwhile",
  /var boxKey = boxKeyOf\(conv\);/.test(fnT(CV, '\tasync function askNow(conv) {')) &&
    /if \(input && input\.getAttribute\('data-box'\) === boxKey\) input\.value = result\.text;\s*else _boxText\[boxKey\] = String\(result\.text\);/.test(
      CV,
    ),
);
const air = fnT(CV, '\tasync function aiReply(conv, instruction, origin) {');
check(
  "the A.I.'s words go to the box it was asked from; another box showing meanwhile is never filled or cleared",
  /var boxKey = boxKeyOf\(conv\);/.test(air) &&
    /var sameBox = !!\(input && input\.getAttribute\('data-box'\) === boxKey\);/.test(air) &&
    /else if \(origin === 'ask'\) _boxText\[boxKey\] = String\(result\.text \|\| ''\);/.test(air) &&
    /if \(sameBox\) input\.value = '';/.test(air) &&
    !/if \(input\) input\.value = ['"]{2};/.test(air),
);
check(
  'an older private message written into the thread is one line that opens the private chat',
  /data-cmt-open="/.test(rm) && !/'<div class="ht-priv"/.test(CV),
);

// ---- sending more while the agent answers (the main chat's rule) ----
check(
  'words or a file in the box turn Stop back into Send while the agent answers; an empty box brings Stop back',
  /var addsToTurn = !!discussion\.busy && !discussion\.stopping && hasDraft\(id\);/.test(ps) &&
    /var stop = !!discussion\.busy && !addsToTurn/.test(ps) &&
    /'ib\.ag_steer_send'/.test(ps) &&
    /if \(discussion\.busy\) paintSend\(c\.id\);/.test(AG) &&
    /paintSend\(id\);\n\t\}/.test(fn(AG, '\tfunction paintAtts(id) {')),
);
const sd = fn(AG, '\tasync function send(c, text, follow, spoken) {');
const se = fn(AG, '\tfunction onStreamEvent(c, discussion, ev) {');
const st = fn(AG, '\tfunction settleTurn(c, discussion, result) {');
check(
  'Send while the agent answers goes to the work in progress, not a second turn',
  /if \(discussion\.busy\) \{\s*if \(!follow\) steer\(c, text, spoken\);\s*return;\s*\}/.test(sd) &&
    /fetch\('\/conversations\/' \+ c\.id \+ '\/agent-chat\/steer'/.test(
      fn(AG, '\tasync function steer(c, text, spoken) {'),
    ),
);
check(
  'its bubble says what became of it: read, run next, being done, or dropped by Stop',
  /onStreamEvent\(c, discussion, ev\);/.test(sd) &&
    /ev\.type === 'steer_read' \|\| ev\.type === 'steer_turn'/.test(se) &&
    /settleTurn\(c, discussion, result\)/.test(sd) &&
    /steerState\(discussion, body\.dropped, 'dropped'\);/.test(st) &&
    /'<div class="ag-steer-note">'/.test(AG) &&
    /\.ag-steer-note \{/.test(CSS),
);
check(
  'an answer the server gives before running what was sent meanwhile is drawn above those messages',
  /if \(ev\.type === 'answer' && ev\.body && ev\.body\.message\) \{\s*placeAnswer\(discussion, ev\.body\.message\);/.test(
    se,
  ) &&
    /var UNREAD_STEER = \['sent', 'live', 'after'\];/.test(AG) &&
    /UNREAD_STEER\.indexOf\(previous\.steer\.state\) < 0/.test(
      fn(AG, '\tfunction placeAnswer(discussion, answer) {'),
    ),
);
check(
  'sent in the moment the answer ended: it goes next as its own message, never lost',
  /discussion\.later\.push\(message\);/.test(AG) &&
    /return message\.steer\.body;\s*\}\)\s*\.join\('\\n\\n'\);\s*send\(c, joined, leftover\);/.test(sd),
);
const sk = [
  'ib.ag_steer_send',
  'ib.ag_steer_sent',
  'ib.ag_steer_live',
  'ib.ag_steer_after',
  'ib.ag_steer_read',
  'ib.ag_steer_turn',
  'ib.ag_steer_dropped',
  'ib.ag_steer_failed',
];
check(
  'the send-more words in both languages',
  sk.every((k) => vi[k] && en[k]),
  sk.filter((k) => !vi[k] || !en[k]).join(','),
);

// ---- typing (the box lagged) ----
check(
  'typing measures nothing per key: CSS field-sizing where the browser has it, one read per frame elsewhere',
  /CSS\.supports\('field-sizing', 'content'\)/.test(AG) &&
    /area\.oninput = function \(\) \{\s*discussion\.typed = area\.value;\s*growTyping\(area\);/.test(AG) &&
    /@supports \(field-sizing: content\) \{ \.ag-compose \.ib-cin textarea \{ field-sizing: content; \} \}/.test(
      CSS,
    ),
);
check(
  'the panel is its own layout island, so a keystroke never lays out the inbox beside it',
  /\.ag-pane \{[^}]*contain: strict;/.test(CSS),
);

// ---- model and effort of this discussion (the main chat's chips) ----
check(
  "two chips under the box open the main chat's own model list and effort slider, not a copy of them",
  /'<div class="ag-modes" hidden>'/.test(AG) &&
    /window\.NaotaModelList\.render\(options\)/.test(fn(AG, '\tfunction openModel(c) {')) &&
    /slider\.mount\(holder, \{/.test(fn(AG, '\tfunction openEffort(c) {')) &&
    /\.ag-modes \{/.test(CSS),
);
const sm = fn(AG, '\tasync function setMode(c, change) {');
const mr = fn(AG, '\tfunction modeRequest(change) {');
check(
  'a pick goes to this discussion only, and an empty pick follows the agent again',
  /var chatUrl = '\/conversations\/' \+ c\.id \+ '\/agent-chat';/.test(sm) &&
    /ctx\.api\(chatUrl \+ '\/mode'/.test(sm) &&
    /var request = modeRequest\(change\);/.test(sm) &&
    /follow\.push\('model'\)/.test(mr) &&
    /follow\.push\('effort'\)/.test(mr) &&
    /request\.follow = follow\.join\(','\)/.test(mr),
);
check(
  'the slider saves the level it rests on, not every stop it passes while dragged',
  /token\.timer = setTimeout\(token\.flush, 350\);/.test(fn(AG, '\tfunction openEffort(c) {')),
);
check(
  'the chips read 16px in the panel (the search box too: an iPhone zooms into a smaller one)',
  /\.ag-mode \{[^}]*font-size: 16px;/.test(CSS) &&
    /\.ag-modes \.mb-item, \.ag-modes \.mb-search, \.ag-modes \.mb-follow \{ font-size: 16px; \}/.test(
      CSS,
    ),
);
const mk = [
  'ib.ag_mode_model',
  'ib.ag_mode_eff',
  'ib.ag_mode_model_agent',
  'ib.ag_mode_model_own',
  'ib.ag_mode_eff_agent',
  'ib.ag_mode_eff_own',
  'ib.ag_mode_follow',
  'ib.ag_mode_follow_eff',
  'ib.ag_mode_failed',
];
check(
  'the chip words in both languages',
  mk.every((k) => vi[k] && en[k]),
  mk.filter((k) => !vi[k] || !en[k]).join(','),
);

// ---- a call with the agent ----
const APP = read('dashboard/app.js');
const cs = fn(AG, '\tfunction callStart(c) {');
check(
  "Call talks hands-free with the agent: the owner's own voice settings, the main chat's call ended first",
  /'<button type="button" class="ag-mode ag-call"/.test(AG) &&
    /new VoiceEngine\(\{/.test(cs) &&
    /if \(mainCall\) \{\s*try \{\s*mainCall\.click\(\);/.test(cs) &&
    /var settings = callVoiceSettings\(\);/.test(cs) &&
    /window\.NaotaVoiceMode\.voice/.test(fn(AG, '\tfunction callVoiceSettings() {')) &&
    /window\.NaotaVoiceMode = \{ refresh: loadVoiceSettings, get: \(\) => callMode, voice: voice \};/.test(
      APP,
    ),
);
check(
  'the mic opens inside the tap (an iPhone allows it only there), the screen stays awake',
  /voice\.startListening\(false\);/.test(cs) && /NaotaScreenAwake\.hold\(\)/.test(cs),
);
check(
  "a finished sentence is sent as the owner's message, and while the agent works it reaches the work in progress",
  /send\(callConv\(call\.id\), words, null, true\);/.test(cs) &&
    /if \(discussion\.busy\) \{\s*if \(!follow\) steer\(c, text, spoken\);/.test(AG),
);
check(
  'a spoken message leaves what is typed in the box and the waiting files alone',
  /if \(!follow && !spoken\) \{/.test(sd) &&
    /if \(!spoken\) clearComposer\(c, discussion\);/.test(sd) &&
    /var atts = spoken \? \[\] :/.test(fn(AG, '\tasync function steer(c, text, spoken) {')),
);
check(
  'the answer is read aloud (proposed messages and rules said as such), a failure is said too, then it listens again',
  /callAnswer\(discussion\.id, answer\);/.test(fn(AG, '\tfunction placeAnswer(discussion, answer) {')) &&
    /callAnswer\(c\.id, null, discussion\.err\);/.test(AG) &&
    /'ib\.ag_call_reply'/.test(fn(AG, '\tfunction spokenOf(msg) {')) &&
    /listenSoon\(call, 250\);/.test(cs),
);
check(
  'one mic at a time: a call in the main chat ends this one first (capture phase), leaving the panel hangs up',
  /document\.addEventListener\(\s*'click',\s*function \(ev\) \{\s*if \(activeCall && [^}]*closest\('#voiceBtn'\)\) callEnd\(\);\s*\},\s*true,\s*\);/.test(
    AG,
  ) &&
    /classList\.contains\('in-call'\)/.test(fn(AG, '\tfunction mainCallBtn() {')) &&
    /if \(call\.gone >= 2\) \{\s*callEnd\(\);\s*return;\s*\}/.test(cs),
);
check(
  'app.js, loaded when the app opens, only exposes its voice: no call code there',
  !/NaotaMainVoice|naota:main-call/.test(APP + AG),
);
check(
  "the call bar is the main chat's, readable at 16px, wrapping on a phone instead of cutting its status",
  /'<div class="call-bar ag-callbar" hidden><\/div>/.test(AG) &&
    /\.ag-callbar \{[^}]*font-size: 16px;[^}]*flex-wrap: wrap;/.test(CSS),
);
const ck = [
  'ib.ag_call',
  'ib.ag_call_title',
  'ib.ag_call_thinking',
  'ib.ag_call_speaking',
  'ib.ag_call_cut',
  'ib.ag_call_reply',
  'ib.ag_call_rule',
  'ib.ag_call_err',
  'ib.ag_call_unsupported',
  'ib.ag_call_mic',
  'ib.ag_call_busy_mic',
];
check(
  'the call words in both languages',
  ck.every((k) => vi[k] && en[k]),
  ck.filter((k) => !vi[k] || !en[k]).join(','),
);

// ---- words ----
const keys = [
  'ib.ag_tab',
  'ib.ag_open',
  'ib.ag_info',
  'ib.ag_send',
  'ib.ag_sent',
  'ib.ag_sent_took',
  'ib.ag_edit',
  'ib.ag_save',
  'ib.ag_all',
  'ib.ag_one',
  'ht.cmt_reply',
  'ht.cmt_priv_to',
  'ht.cmt_priv_open',
  'ags.where_customers',
  'ht.priv_back',
  'ht.priv_from',
  'ht.priv_none',
  'ht.priv_none_d',
];
check(
  'every new label in both languages',
  keys.every((k) => vi[k] && en[k]),
  keys.filter((k) => !vi[k] || !en[k]).join(','),
);
check(
  "the agent tab and the card's Send are named as approved",
  vi['ib.ag_tab'] === 'Bàn với Agent' &&
    vi['ib.ag_send'] === 'Gửi khách' &&
    vi['ib.ag_sent'] === 'Đã gửi khách' &&
    !vi['ib.ag_use'] &&
    !en['ib.ag_use'],
);

console.log(
  fails ? '\nFAIL - test_inbox_agent_chat: ' + fails : '\nOK - test_inbox_agent_chat: all pass',
);
process.exit(fails ? 1 : 0);
