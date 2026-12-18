// Four Team chat fixes ported from the main chat:
//  (a) a revealed answer does not pull the reader down when they are up in the history;
//  (b) uploads use the main chat's progress and stall watch (chat-upload.js), retry, and say why they failed, so the
//      composer is never blocked forever;
//  (c) NAOTA_CARD buttons in the Team chat answer in the team (chat-card.js onSend registry), not in the hidden main chat;
//  (d) with the phone keyboard open the composer drops the safe-area gap (body.kb-open).
//
//     node tests/js/test_team_chat_fixes.js
'use strict';
const fs = require('fs');
const { napTruoc, coNap } = require('./_thu_tu_nap'); // load order that understands lazy groups
const path = require('path');
const vm = require('vm');
const D = path.join(__dirname, '..', '..', 'dashboard');
const T = require(path.join(D, 'teams.js'));
const teamsJs = fs.readFileSync(path.join(D, 'teams.js'), 'utf8');
const cardJs = fs.readFileSync(path.join(D, 'chat-card.js'), 'utf8');
const css = fs.readFileSync(path.join(D, 'console.css'), 'utf8');
const indexHtml = fs.readFileSync(path.join(D, 'index.html'), 'utf8');
const vi = JSON.parse(fs.readFileSync(path.join(D, 'i18n', 'vi.json'), 'utf8'));
let fails = 0;
function check(name, cond, extra) {
  console.log((cond ? 'ok   ' : 'FAIL ') + name + (cond || !extra ? '' : '  ' + extra));
  if (!cond) fails++;
}
function fnBody(name) {
  const i = teamsJs.indexOf('\tfunction ' + name + '(');
  return teamsJs.slice(i, teamsJs.indexOf('\n\t}\n', i) + 4);
}

// (a)
const nr = fnBody('nextRevealStep');
check(
  '(a) nextReveal asks whether the reader is at the end (chat-scroll.js) before revealing the next answer',
  /var isAtEnd = !state\.scroll \|\| state\.scroll\.stuck\(\);/.test(nr) &&
    nr.indexOf('var isAtEnd') < nr.indexOf('runReveal(msgList)'),
);
check(
  '(a) and scrolls only then',
  /if \(isAtEnd\) scrollToLatest\(false\);/.test(nr) && !/msgList\.scrollTop = msgList\.scrollHeight;/.test(nr),
);

// (b)
const up = fnBody('uploadFn');
check(
  '(b) Team upload goes through the shared NaotaUpload.send (progress + stall watch)',
  /UPLOAD\.send\(formData, function \(wasLoaded, totalVal\)/.test(up),
);
check(
  "(b) a stall or a dropped connection is retried, the server's silence is not",
  /\(kindName === 'stall' \|\| kindName === 'net'\) && attempts < UPLOAD\.RETRIES/.test(up),
);
check(
  '(b) progress updates the chip in place (no composer redraw that would steal the input focus)',
  /renderAttachStatus\(item\);/.test(up) && !/renderComposer\(\)/.test(up),
);
const err = (k, extra) => T.uploadError(Object.assign(new Error(k), { kind: k }, extra || {}));
check(
  '(b) failure words: stall, server silence, browser error, network',
  err('stall') === vi['app.att_stalled'] &&
    err('server') === vi['app.att_server_slow'] &&
    err('client', { detail: 'boom' }) === vi['app.att_client_err'].replace('{msg}', 'boom') &&
    err('net') === vi['teams.err_network'],
);
check(
  '(b) a failed chip keeps its File and offers Retry',
  /file: fileObj,\s*\};/.test(teamsJs) &&
    /data-att-retry="' \+\s*idx \+\s*'"/.test(teamsJs) &&
    /if \(reactAgents && reactAgents\.file && !reactAgents\.busy\) \{\s*beginUpload\(reactAgents\);\s*renderComposer\(\);\s*\}/.test(
      teamsJs,
    ),
);
check(
  '(b) Send with a failed file says so instead of dropping it silently',
  /if \(\s*state\.atts\.some\(function \(item\) \{\s*return item\.err;\s*\}\)\s*\) \{\s*showNote\(tr\('app\.att_failed_send'\)\);\s*return;\s*\}/.test(
    teamsJs,
  ),
);
check(
  '(b) chat-upload.js loads before app.js and teams.js',
  napTruoc('chat-upload.js', ['app.js', 'teams.js'], indexHtml),
);

// (c) chat-card.js with a fake document: presses inside a registered root go to that root's sender.
const listeners = [];
const sentMain = [];
const ctx = {
  window: { NaotaSend: (t) => sentMain.push(t) },
  document: {
    addEventListener: (n, fn) => {
      if (n === 'click') listeners.push(fn);
    },
  },
};
vm.createContext(ctx);
vm.runInContext(cardJs, ctx);
const JC = ctx.window.NaotaCard;
function btn(reply, inside) {
  const row = { querySelectorAll: () => [] };
  const b = {
    disabled: false,
    parentNode: row,
    classList: { add() {} },
    getAttribute: (k) => (k === 'data-reply' ? reply : null),
    closest: (s) => (s === '.nt-card-btn' ? b : null),
    _in: inside,
  };
  return b;
}
function press(b) {
  listeners.forEach((fn) => fn({ target: b, preventDefault() {} }));
}
const team = { contains: (n) => n._in === 'team' };
const got = [];
const off = JC.onSend(team, (text, b) => got.push(text));
press(btn('Làm tiếp đi', 'team'));
press(btn('Main chat answer', 'main'));
check(
  '(c) a card button inside the Team page answers in the team',
  got.join('|') === 'Làm tiếp đi',
  got.join('|'),
);
check(
  '(c) a card button elsewhere still answers in the main chat',
  sentMain.join('|') === 'Main chat answer',
  sentMain.join('|'),
);
off();
press(btn('After leave', 'team'));
check(
  '(c) leaving the page removes the registration',
  sentMain.join('|') === 'Main chat answer|After leave',
);
check(
  '(c) Team registers its root, unregisters on leave, and sends the press as a reply quoting that message',
  /state\.uncard = CARD_UI\.onSend\(node, function \(textVal, button\) \{\s*sendReplyFromCard\(button, textVal\);\s*\}\);/.test(
    teamsJs,
  ) &&
    /if \(state\.uncard\) \{\s*state\.uncard\(\);\s*state\.uncard = null;\s*\}/.test(teamsJs) &&
    /text: quotes \? quotes\.ghep\(targetEl\.quote, textVal\) : textVal,\s*mentions: targetEl\.key \? \[targetEl\.key\] : \[\]/.test(
      teamsJs,
    ),
);
check(
  '(c) the Team click handler leaves card buttons to chat-card.js (their data-reply is words, not an id)',
  /if \(tm\.classList && tm\.classList\.contains\('nt-card-btn'\)\) return;/.test(teamsJs),
);
check(
  '(c) hidden blocks never show in a preview or a quote',
  T.plainPreview('Chọn một:\n\n<!-- NAOTA_CARD: {"type":"buttons"} -->', 160) === 'Chọn một:',
);

// (d)
check(
  '(d) keyboard open: the Team composer drops the safe-area padding',
  /body\.kb-open \.tm-composer \{ padding-bottom: 8px; \}/.test(css),
);

if (fails) {
  console.log('\nFAIL - test_team_chat_fixes: ' + fails);
  process.exit(1);
}
console.log('\nOK - test_team_chat_fixes');
