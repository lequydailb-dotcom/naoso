// Two fixes on the Partners page.
//   1. The name card shown on hover over the avatar strip no longer shows the unread number under its corner (the card
//      copied the avatar together with its unread pill).
//   2. The History and Jobs tabs of the right column show the same red dot as the partner row: History when another chat
//      of the chosen partner has unread replies, Jobs when one of its jobs waits for you or failed.
//
//     node tests/js/test_ws_rtab_dots_1128.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const R = path.join(__dirname, '../..');
const read = (f) => fs.readFileSync(path.join(R, f), 'utf8');
const ws = read('dashboard/workspace.js');
const css = read('dashboard/console.css');
const vi = JSON.parse(read('dashboard/i18n/vi.json'));
const en = JSON.parse(read('dashboard/i18n/en.json'));

let fails = 0;
function check(name, ok) {
  console.log((ok ? 'ok   ' : 'FAIL ') + name);
  if (!ok) fails++;
}

// 1. The hover card hides any unread pill it copied.
check(
  'hover card hides the copied unread pill',
  /\.ws-mini-tip \.notification-badge, \.ws-mini-tip \.ws-av-unread[^{]*\{ display: none !important; \}/.test(
    css,
  ),
);

// 2. Both tabs carry a dot, drawn with the list and on a tab switch.
// The right column's tabs come from one tab(name, icon, label, withDot) helper.
const tabMaker = /withDot \? rightTabDotMarkup\(name\) : ''/.test(ws);
check('history tab has a dot', tabMaker && /tab\('lichsu', '[^']+', '[^']+', true\)/.test(ws));
check('jobs tab has a dot', tabMaker && /tab\('viec', '[^']+', '[^']+', true\)/.test(ws));
const ve = ws.slice(ws.indexOf('function drawList()'), ws.indexOf('function drawList()') + 400);
check(
  'dots redrawn with the list (unread and job counts reload it)',
  ve.includes('paintRightTabDots(root);'),
);
const ct = ws.slice(
  ws.indexOf('function pickRightTab(tab)'),
  ws.indexOf('function pickRightTab(tab)') + 1200,
);
check('dots redrawn on a tab switch', ct.includes('paintRightTabDots(root);'));
check('jobs dot label in both languages', !!vi['ws.rtab_jobs_need'] && !!en['ws.rtab_jobs_need']);

// Behaviour of the helpers, cut out of workspace.js and run against a tiny fake.
const start = ws.indexOf('\tfunction rightTabDotMarkup(tab)'),
  end = ws.indexOf('\tfunction unreadFilteredOut()');
const doan = ws.slice(start, end);
const dots = {
  lichsu: { hidden: true, getAttribute: () => 'lichsu' },
  viec: { hidden: true, getAttribute: () => 'viec' },
};
const ctx = {
  view: { loai: 'agent', jc: {}, un: {} },
  chon: { slug: 'a' },
  selectedItem() {
    return this.chon;
  },
  unreadCount: (slug) => (ctx.view.un[slug] ? ctx.view.un[slug].n : 0),
  escapeHtml: (s) => String(s),
  t: (k) => k,
  window: {
    NaotaAgentJobs: {
      statusOf: (c) => (!c ? '' : c.needs_you || c.failed ? 'need' : c.running ? 'run' : ''),
    },
  },
};
ctx.selectedItem = ctx.selectedItem.bind(ctx);
vm.createContext(ctx);
vm.runInContext(doan, ctx);
const el = { querySelectorAll: () => [dots.lichsu, dots.viec] };

ctx.paintRightTabDots(el);
check('nothing waiting: both dots hidden', dots.lichsu.hidden && dots.viec.hidden);
ctx.view.un.a = { n: 2 };
ctx.paintRightTabDots(el);
check('unread in another chat: history dot shows', !dots.lichsu.hidden && dots.viec.hidden);
ctx.view.jc.a = { needs_you: 1 };
ctx.paintRightTabDots(el);
check('a job needs you: jobs dot shows', !dots.viec.hidden);
ctx.view.jc.a = { running: 1 };
ctx.paintRightTabDots(el);
check('a running job is not a red dot', dots.viec.hidden);
ctx.view.jc.a = { failed: 1 };
ctx.view.loai = 'workflow';
ctx.paintRightTabDots(el);
check('workflows have no jobs tab dot', dots.viec.hidden);
ctx.view.loai = 'agent';
ctx.chon = null;
ctx.paintRightTabDots(el);
check('no partner chosen: both dots hidden', dots.lichsu.hidden && dots.viec.hidden);
check(
  'dot markup starts hidden and is labelled',
  /hidden><\/span>/.test(ctx.rightTabDotMarkup('viec')) &&
    ctx.rightTabDotMarkup('viec').includes('ws.rtab_jobs_need'),
);

if (fails) {
  console.log('FAIL - ' + fails + ' check(s)');
  process.exit(1);
}
console.log('OK - ws rtab dots');
