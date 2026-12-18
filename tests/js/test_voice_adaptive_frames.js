const fs = require('fs'),
  vm = require('vm'),
  assert = require('node:assert/strict');
const source = fs.readFileSync('dashboard/app.js', 'utf8');
const start = source.indexOf('function onServerMessage(pkt) {');
const end = source.indexOf("\tif (pkt.type === 'ui_action') {", start);
const context = {
  adaptiveLive: new Map(),
  adaptiveDropped: new Set(),
  activeSid: 'A',
  queuedFiller: null,
};
vm.runInNewContext(source.slice(start, end) + 'return "forward";\n}', context);
const frame = { type: 'stream', session_id: 'A', utterance_id: 'u1', content: 'Vâng anh' };
assert.equal(
  context.onServerMessage(frame),
  'forward',
  'rejoined tab accepts running job identity it has not sent itself',
);
context.adaptiveLive.set('A', 'u2');
assert.equal(context.onServerMessage(frame), undefined, 'old response cannot enter new turn');
context.adaptiveLive.set('A', 'u1');
context.adaptiveDropped.add('u1');
assert.equal(context.onServerMessage(frame), undefined, 'cancelled response cannot queue TTS');
console.log('adaptive response isolation passed');
