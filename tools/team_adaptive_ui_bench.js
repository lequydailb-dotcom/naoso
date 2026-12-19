// Pure render cost of the Teams page under node (T4). This is NOT a browser measurement: there is
// no layout, no paint and no real DOM, only the time the render functions of dashboard/teams.js and
// dashboard/reactions.js take to build their HTML strings. Playwright for Python is not in .venv,
// so the Python bench runs this script instead and records that limit.
//
//     node tools/team_adaptive_ui_bench.js --teams 12 --messages 200 --runs 10
//
// Prints ONE JSON line at the end.
'use strict';
const path = require('path');

const ROOT = path.join(__dirname, '..');
const TM = require(path.join(ROOT, 'dashboard', 'teams.js'));
const RX = require(path.join(ROOT, 'dashboard', 'reactions.js'));

function numberFlag(name, fallback) {
  const at = process.argv.indexOf('--' + name);
  return at > 0 ? Number(process.argv[at + 1]) : fallback;
}

const N_TEAMS = numberFlag('teams', 12);
const N_MSGS = numberFlag('messages', 200);
const RUNS = numberFlag('runs', 10);
const EVENTS = 20;
const BASE_TS = 1760500000;
const REACTIONS = ['like', 'love', 'haha', 'wow', 'sad', 'angry'];

function summary(samples) {
  const sorted = [...samples].sort((a, b) => a - b);
  const last = sorted.length - 1;
  const at = (share) => sorted[Math.min(last, Math.max(0, Math.round(share * last)))];
  const ms = (value) => +value.toFixed(3);
  return {
    p50_ms: ms(at(0.5)),
    p95_ms: ms(at(0.95)),
    max_ms: ms(sorted[last]),
    runs: sorted.length,
  };
}

function elapsedMs(work) {
  const started = process.hrtime.bigint();
  work();
  return Number(process.hrtime.bigint() - started) / 1e6;
}

function repeat(work) {
  const samples = [];
  for (let run = 0; run < RUNS; run++) samples.push(elapsedMs(work));
  return summary(samples);
}

function ownerReaction(value, fields) {
  return Object.assign(
    {
      value,
      reasons: [],
      axis: '',
      comment: '',
      stale: false,
      status: 'pending_review',
      status_reason: '',
      source_kind: 'owner',
      revision: 1,
      updated_at: BASE_TS,
    },
    fields,
  );
}

const members = [0, 1, 2, 3].map((n) => ({
  agent_key: 'ag_' + n,
  slug: 'tro-ly-' + n,
  name: 'Trợ lý ' + n,
  role: n ? 'member' : 'leader',
  status: 'active',
  resonance_enabled: n % 2 === 0,
  agent_status: 'active',
}));

const teams = Array.from({ length: N_TEAMS }, (_, n) => ({
  team_id: 'tm_' + n,
  name: 'Nhóm ' + n,
  description: '',
  leader_key: 'ag_0',
  status: 'active',
  caps: { mentions: 3, daily_turns: 100, task_turns: 12, task_steps: 8 },
  members,
  counts: { running: n % 2, waiting: n % 3, blocked: n % 4 === 0 ? 1 : 0 },
  running: [],
  busy: {},
  last: { content: 'Tin cuối của nhóm ' + n, ts: BASE_TS + n },
}));

function fakeMessage(k) {
  const fromAgent = k % 2 === 1;
  const lead = fromAgent ? 'Trả lời số ' : 'Câu hỏi số ';
  const leaderVote = {
    agent_key: 'ag_0',
    name: 'Trợ lý 0',
    source_kind: 'leader',
    value: 'like',
    reasons: [],
    comment: '',
  };
  return {
    id: k + 1,
    author_kind: fromAgent ? 'agent' : 'owner',
    author_ref: fromAgent ? 'ag_' + (k % 4) : '',
    content: lead + k + ': doanh thu, kế hoạch, việc cần làm. '.repeat(3),
    ts: BASE_TS + k,
    meta: {},
    content_sha: 'x' + k,
    reaction: fromAgent && k % 3 === 0 ? ownerReaction(REACTIONS[k % 6]) : null,
    agent_reactions: fromAgent && k % 5 === 0 ? [leaderVote] : [],
  };
}

function fakeMessages(count) {
  return Array.from({ length: count }, (_, k) => fakeMessage(k));
}

const renderCtx = { members, authors: {}, picker: null, jumped: null };
const renderAll = (list) => list.map((m) => TM.messageHtml(m, renderCtx)).join('');

const report = {
  available: true,
  kind: 'pure_render_node_no_browser',
  note: 'Thời gian dựng chuỗi HTML bằng hàm vẽ thật của dashboard dưới node; KHÔNG gồm layout, paint, DOM thật.',
  node: process.version,
  teams: N_TEAMS,
  messages_rendered: N_MSGS,
};

// The team list.
report.team_list = repeat(() => TM.teamListHtml(teams, 'tm_0', 1760600000));

// One message pane of N messages, redrawn whole the way drawMsgs does.
const pane = fakeMessages(N_MSGS);
let paneHtml = '';
report.message_page = repeat(() => {
  paneHtml = renderAll(pane);
});
report.message_page_html_kb = Math.round(paneHtml.length / 1024);

// SIMULATION of two tabs receiving the same run of reaction packets over WS. The loop repeats what
// teams.js onTeamEvent does (swap the message in the list, then drawMsgs redraws the whole pane)
// with the real messageHtml renderer; onTeamEvent itself is NOT called (it needs a real DOM). The
// redraw count comes from this simulated loop, not from the dashboard.
const tabs = [fakeMessages(N_MSGS), fakeMessages(N_MSGS)];
let redraws = 0;
const simulated = repeat(() => {
  for (let e = 0; e < EVENTS; e++) {
    const target = 2 * ((e * 7) % (N_MSGS / 2)) + 2;
    for (const tab of tabs) {
      const slot = tab.findIndex((m) => Number(m.id) === target);
      if (slot < 0) continue;
      const reaction = ownerReaction(REACTIONS[e % 6], {
        status: 'received',
        revision: e,
        updated_at: 1,
      });
      tab[slot] = Object.assign({}, tab[slot], { reaction });
      renderAll(tab);
      redraws++;
    }
  }
});
report.two_tabs_ws_reactions_simulated = Object.assign(simulated, {
  events_per_run: EVENTS,
  tabs: 2,
  simulated_full_list_redraws: redraws / RUNS,
  note: 'mô phỏng, không gọi onTeamEvent: theo mã teams.js mỗi gói team_message vẽ lại cả khung tin của mỗi tab (O(số tin đang hiện)), cộng một lần đọc lại danh sách, hàng đợi, nhóm sau 300 ms (gộp)',
});

// The reaction corner and the six-emoji pill (reactions.js, which replaced the old chip and picker).
report.reaction_corner_and_bar_x500 = repeat(() => {
  for (let k = 0; k < 500; k++) {
    RX.cornerHtml(k, { value: REACTIONS[k % 6] }, { prefix: 'tm', last: k === 499 });
    RX.barHtml(k, '', { prefix: 'jr' });
  }
});

console.log(JSON.stringify(report));
