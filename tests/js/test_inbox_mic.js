/* The mic in the Chatbot reply box ("thêm cho anh một nút chép lời nhé, để mà anh có thể nói bằng
   giọng nói, sau đó là chép lại để khỏi phải gõ"). It reuses dictate.js, the engine of the team chat mic: the words
   land in the box, nothing is sent by itself.

       node tests/js/test_inbox_mic.js
*/
'use strict';
const fs = require('fs');
const path = require('path');
const D = path.join(__dirname, '..', '..', 'dashboard');
const CV = fs.readFileSync(path.join(D, 'conversations.js'), 'utf8');
const CSS = fs.readFileSync(path.join(D, 'inbox-compact.css'), 'utf8');
const HTML = fs.readFileSync(path.join(D, 'index.html'), 'utf8');
const VI = JSON.parse(fs.readFileSync(path.join(D, 'i18n', 'vi.json'), 'utf8'));
const EN = JSON.parse(fs.readFileSync(path.join(D, 'i18n', 'en.json'), 'utf8'));
const Dict = require(path.join(D, 'dictate.js'));

const fails = [];
const check = (name, cond) => {
  console.log((cond ? 'ok   ' : 'FAIL ') + name);
  if (!cond) fails.push(name);
};

const comp = CV.slice(
  CV.indexOf('\tfunction composeHtml(conv) {'),
  CV.indexOf('\tasync function sendReply(conv) {'),
);
check(
  'the reply box draws the mic next to the A.I. and Send buttons',
  /micHtml\(conv\) \+/.test(comp) &&
    comp.indexOf('micHtml(conv)') < comp.indexOf('ib-ask') &&
    comp.indexOf('micHtml(conv)') < comp.indexOf('ht-send'),
);
check(
  'the mic shows for every chat, with or without a bot (not inside the hasBot branch)',
  /'"><\/textarea>' \+\s*\n\s*micHtml\(conv\) \+/.test(comp),
);

const vt = CV.slice(CV.indexOf('\tfunction drawThread() {'), CV.indexOf('\tfunction setSheet('));
check(
  'the redraw wires the mic and keeps the box read only while listening',
  /micBtn\.onclick = function \(\) \{\s*toggleMic\(conv\);\s*\}/.test(vt) &&
    /input\.readOnly = dictOn\(conv\)/.test(vt),
);

const tm = CV.slice(
  CV.indexOf('\tfunction toggleMic(conv) {'),
  CV.indexOf('\tfunction dropMic() {'),
);
check(
  'it uses the shared engine and joins the words after what was typed',
  /window\.NaotaDictate/.test(tm) &&
    /dictate\.create\(/.test(tm) &&
    /dictate\.joinText\(_dictBase, heardText\)/.test(tm) &&
    /context: dictContext/.test(tm),
);
check('words only land in the chat the recording started in', /_chon !== _dictConv/.test(tm));
check(
  'a second press stops listening',
  /_dictState === 'listening'\) \{\s*_dict\.stop\(\);\s*return;\s*\}/.test(tm),
);
check(
  'nothing is sent unless Send was pressed',
  /if \(sendAfter\) \{\s*sendReply\(_conv\);\s*return;\s*\}/.test(tm) &&
    !/sendReply\(/.test(tm.replace(/if \(sendAfter\) \{\s*sendReply\(_conv\);\s*return;\s*\}/, '')),
);
check(
  'errors use the shared dictation notes (iPhone gets its own)',
  /dict\.denied_ios/.test(tm) && /dict\.service_ios/.test(tm) && /dict\.nothing/.test(tm),
);

const g = CV.slice(
  CV.indexOf('\tasync function sendReply(conv) {'),
  CV.indexOf('\tasync function sendReply(conv) {') + 300,
);
check(
  'Send while listening stops first, then sends the final text',
  /if \(dictOn\(conv\)\) \{\s*_dictSend = true;/.test(g),
);
check(
  'opening another chat, closing it or leaving the page drops the recording',
  /_msheet = false;\s*dropMic\(\);\s*\}/.test(CV) &&
    /function closeThread\(\) \{\s*\n\s*dropMic\(\);/.test(CV) &&
    /closeRowMenu\(false\);\s*dropMic\(\);\s*return;/.test(CV),
);

check(
  'labels exist in both languages',
  ['ib.mic', 'ib.mic_stop', 'ib.mic_busy'].every((k) => VI[k] && EN[k] && VI[k] !== EN[k]),
);
check(
  'the mic is styled and turns red while listening',
  /\.ib-v5 \.ib-cin \.ib-mic \{/.test(CSS) && /\.ib-mic\.is-rec \{[^}]*--red/.test(CSS),
);
check(
  'dictate.js is on the page that hosts the Chatbot',
  /\/static\/dictate\.js/.test(HTML) && /\/static\/conversations\.js/.test(HTML),
);
check(
  'joinText appends after a typed start',
  Dict.joinText('Dạ chị', 'em gửi ạ') === 'Dạ chị em gửi ạ' &&
    Dict.joinText('', ' xin chào ') === 'xin chào',
);

const dashes = [String.fromCharCode(0x2014), String.fromCharCode(0x2013)];
check(
  'no em or en dash in the new code, strings or this test',
  ![
    fs.readFileSync(__filename, 'utf8'),
    tm,
    VI['ib.mic'],
    VI['ib.mic_stop'],
    VI['ib.mic_busy'],
    EN['ib.mic'],
    EN['ib.mic_stop'],
    EN['ib.mic_busy'],
  ].some((t) => dashes.some((d) => t.indexOf(d) >= 0)),
);

if (fails.length) {
  console.log('FAIL - test_inbox_mic: ' + fails.length + ' loi: ' + fails.join('; '));
  process.exit(1);
}
console.log('OK - test_inbox_mic: tat ca pass');
