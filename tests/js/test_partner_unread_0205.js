// private partner chats behave like messenger threads: the list re-sorts by the newest message, each row
// shows its unread count, and a partner's notifications can be muted for 1h, 4h, until 8:00 or until turned back on.
const fs = require('fs');
const path = require('path');
const R = path.join(__dirname, '../..');
const read = (f) => fs.readFileSync(path.join(R, f), 'utf8');
const ws = read('dashboard/workspace.js');
const app = read('dashboard/app.js');
const css = read('dashboard/console.css');
const vi = JSON.parse(read('dashboard/i18n/vi.json'));
const en = JSON.parse(read('dashboard/i18n/en.json'));

let fails = 0;
function check(name, ok) {
  console.log((ok ? 'ok   ' : 'FAIL ') + name);
  if (!ok) fails++;
}

// One request for partners AND workflows, leaving out the chats running or open on screen (as the history).
check(
  'unread read with the list, one request per brain',
  /fetchUnread\(\)\.then\(function \(fresh\) \{\s*if \(fresh && pageShown\) \{\s*if \(view\.el\) paintTabDots\(view\.el\);\s*drawList\(\);\s*\}\s*\}\);/.test(
    ws,
  ) &&
    /getJson\(\s*'\/agents\/unread\?brain=' \+ encodeURIComponent\(brainAtStart\) \+ unreadSkipQuery\(\),?\s*\)/.test(
      ws,
    ) &&
    ws.includes('view.unWf = reply.workflows || {};'),
);
const lu = ws.slice(
  ws.indexOf('async function fetchUnread()'),
  ws.indexOf('function scheduleUnread()'),
);
check(
  'newest message moves a partner up (re-sort)',
  /agent\.last_chat_at = Number\(mark\.last_at\)/.test(lu) &&
    /view\.agents = sortByRecent\(view\.agents, 'last_chat_at'\);/.test(lu),
);
const td = ws.slice(
  ws.indexOf('function turnEnded(sessionId) {'),
  ws.indexOf('function turnEnded(sessionId) {') + 900,
);
check(
  'a reply just written re-sorts too, and every finished turn recounts',
  /view\.agents = sortByRecent\(view\.agents, 'last_chat_at'\);/.test(td) &&
    /if \(sessionId\) scheduleUnread\(\);/.test(td),
);
// A chat read, marked unread or answered anywhere recounts; a plain chat switch still does not.
check(
  'events read the counts again',
  /\[\s*'naota:sessions-changed',\s*'naota:agent-read',\s*'naota:session-read',\s*'naota:chat-activity',\s*\]\.forEach\(function \(eventName\) \{\s*window\.addEventListener\(eventName, function \(evt\) \{\s*if \(!isPlainSwitch\(evt\)\) scheduleUnread\(\);\s*\}\);/.test(
    ws,
  ) &&
    /pkt\.type === 'agent_read'/.test(app) &&
    /pkt\.type === 'session_read'/.test(app),
);
// Only when something is unread (or the counts are not loaded yet): a zero count skips the POST.
// Opening a partner no longer marks the
// whole partner read; opening a chat reads that chat (sessions-ui.js), and the count follows.
check(
  'opening a partner does not mark the partner read',
  !ws.includes("getJson('/agents/opened'") && !/function daDoc\(/.test(ws),
);
check(
  'muted mark in the corner cluster',
  ws.includes('${timeHtml(member.last_chat_at)}${muteMarkHtml(member)}${toggle}'),
);
// 2026-11-18: the count sits on the avatar's bottom left corner, not in the corner cluster.
check(
  'unread pill on the avatar',
  ws.includes("avatarHtml(member, 40) + unreadPillHtml(member, 'agent')") &&
    !/timeHtml\(member\.last_chat_at\)\}\$\{unreadPillHtml/.test(ws) &&
    /\.ws-av-unread \{ position: absolute; left: -4px; bottom: -4px;/.test(css) &&
    /\.ws-item-ic \{ position: relative; \}/.test(css),
);
check(
  'the workflow row gets the same pill',
  /picture = flowIcon \+ unreadPillHtml\(member, 'workflow'\);/.test(ws) &&
    /: iconHtml\('workflow'\);/.test(ws),
);
check(
  'menu item and the four lengths',
  /menuButton\('bell-off', t\('ws\.mute'\), 'tb'\)/.test(ws) &&
    ['1h', '4h', '8am', 'forever'].every((c) => ws.includes("['" + c + "', 'ws.mute_")) &&
    ws.includes("setMute(entry, 'off')"),
);
const keys = [
  'ws.mute',
  'ws.unmute',
  'ws.muted',
  'ws.muted_until',
  'ws.mute_1h',
  'ws.mute_4h',
  'ws.mute_8am',
  'ws.mute_forever',
  'ws.unread_n',
  'ws.mute_err',
];
check(
  'strings in both languages',
  keys.every((k) => vi[k] && en[k]),
);
check(
  'no long dashes in the new strings',
  keys.every((k) => !/[–—]/.test(vi[k] + en[k])),
);
check('unread rows read in full ink', css.includes('.ws-item-wrap.has-unread .ws-item-top strong'));

// tinHtml renders from the state alone (no DOM): load the module under a tiny window stub.
global.window = { addEventListener() {}, t: (k, v) => (k === 'ws.unread_n' ? v.n + ' unread' : k) };
global.document = { hidden: false, addEventListener() {} };
require(path.join(R, 'dashboard/workspace.js'));
const W = window.NaotaWorkspace;
const S = W.state();
S.un = {
  a: { n: 3, last_at: 1, muted_until: 0 },
  b: { n: 120, last_at: 1, muted_until: -1 },
  c: { n: 0, muted_until: 0 },
};
const a = W.soTinHtml({ slug: 'a' }) + W.tinHtml({ slug: 'a' }),
  b = W.soTinHtml({ slug: 'b' }),
  bm = W.tinHtml({ slug: 'b' });
const c = W.soTinHtml({ slug: 'c' }) + W.tinHtml({ slug: 'c' });
check(
  'count pill',
  /notification-badge tm-unread ws-av-unread"[^>]*>3</.test(a) && !a.includes('tm-muted'),
);
check(
  'muted: grey pill, bell-off mark, 99+',
  b.includes('ws-av-unread is-muted') &&
    bm.includes('tm-muted') &&
    !bm.includes('tm-unread') &&
    b.includes('>99+<'),
);
check('nothing unread draws nothing', c === '');
check(
  'mute until turned back on reads as muted',
  W.tatDen({ muted_until: -1 }) === -1 && W.tatDen({ muted_until: 1 }) === 0,
);

// The partner on screen still shows a count while ANOTHER chat of its history has a dot (the server leaves
// the open chat out), and workflows carry their own count, never muted.
S.loai = 'agent';
S.chon.agent = 'a';
S.agents = [{ slug: 'a' }];
check(
  'the partner on screen keeps the count of its other chats',
  W.soTinHtml({ slug: 'a' }, 'agent').includes('>3<'),
);
S.unWf = { w: { n: 2, chats: 1 } };
const wf = W.soTinHtml({ slug: 'w' }, 'workflow');
check('workflow pill', /tm-unread ws-av-unread"[^>]*>2</.test(wf) && !wf.includes('is-muted'));
// Unread rows form their own block under the pinned ones, out of their group (never folded away or on a later page).
const isUnread = (x) => x.slug === 'u';
const blocks = W.gomNhom(
  [
    { slug: 'p', pinned: true },
    { slug: 'u', group: 'B' },
    { slug: 'r', group: 'B' },
  ],
  '',
  [],
  null,
  isUnread,
);
check(
  'unread block under the pinned ones',
  blocks[0].ghim &&
    blocks[1].unread &&
    blocks[1].items[0].slug === 'u' &&
    blocks.slice(2).every((b) => !b.items.some((x) => x.slug === 'u')),
);
check(
  'tab and filter dots',
  ws.includes('function paintTabDots(root)') &&
    ws.includes('paintFilterDot(root);') &&
    vi['ws.unread_hidden'] &&
    en['ws.unread_hidden'] &&
    /\.wspage\.ws-mini \.ws-tab-unread/.test(css),
);

if (fails) {
  console.log(`\n${fails} FAILED`);
  process.exit(1);
}
console.log('\nPASS');
