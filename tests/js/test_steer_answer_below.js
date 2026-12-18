// A message sent while Naota works and read by the running turn (steer_read) gets its answer BELOW it.
// Before, the step block and answer bubble of that turn had been drawn above the message and stayed there, so the
// owner thought the add-on had not been done. The server stores the answer after the message, so a reload agrees.
const fs = require('fs');
const path = require('path');
const R = path.join(__dirname, '../..');
const app = fs.readFileSync(path.join(R, 'dashboard/app.js'), 'utf8');

let fails = 0;
function check(name, ok) {
  console.log((ok ? 'ok   ' : 'FAIL ') + name);
  if (!ok) fails++;
}

const branch = app.slice(
  app.indexOf("pkt.type === 'steer_ack' ||\n\t\tpkt.type === 'steer_read'"),
  app.indexOf("if (pkt.type === 'agent_read')"),
);
check(
  'steer_read on the open chat moves the running turn below the message',
  /pkt\.type === 'steer_read' && isViewed && run\) \{\s*try \{\s*placeTurnLast\(run\);\s*\} catch \(err\) \{\}\s*\}/.test(
    branch,
  ),
);
check(
  'steer_ack (only received, not read yet) does not move anything',
  !/steer_ack'[^\n]*placeTurnLast/.test(branch),
);

// Run the real function against a tiny chat list: [user1, steps, answer, add-on, chip].
const src = app.slice(
  app.indexOf('function placeTurnLast(run) {'),
  app.indexOf('// renders one automatic /goal round'),
);
const area = [];
const node = (name) => ({
  name,
  get isConnected() {
    return area.includes(this);
  },
});
function appendToChat(el) {
  const i = area.indexOf(el);
  if (i >= 0) area.splice(i, 1);
  area.push(el);
}
let scrolled = 0;
const stickToBottom = () => {
  scrolled++;
};
const user1 = node('user1'),
  steps = node('steps'),
  answer = node('answer'),
  addOn = node('addon');
let activityNode = node('chip');
area.push(user1, steps, answer, addOn, activityNode);
const placeTurnLast = new Function(
  'appendToChat',
  'stickToBottom',
  'getChip',
  src.replace(/activityNode/g, 'getChip()') + '\nreturn placeTurnLast;',
)(appendToChat, stickToBottom, () => activityNode);
placeTurnLast({ buocEl: steps, bubble: answer });
check(
  'order after: first message, add-on, steps, answer, chip',
  area.map((n) => n.name).join(',') === 'user1,addon,steps,answer,chip',
);
check('scrolls to follow', scrolled === 1);

// No bubble yet (still calling tools), no chip: only the step block moves, nothing detached is added.
area.length = 0;
activityNode = null;
const loose = node('loose');
area.push(user1, steps, addOn);
placeTurnLast({ buocEl: steps, bubble: loose });
check(
  'a bubble not in the chat is not added, step block moves',
  area.map((n) => n.name).join(',') === 'user1,addon,steps',
);

if (fails) {
  console.log(`\n${fails} FAILED`);
  process.exit(1);
}
console.log('\nPASS');
