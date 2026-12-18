"""Shipping team chat: a team store written by an earlier build (the T1 schema, before the later
columns existed) is upgraded in place when the release code opens it, keeps its data, and accepts
every new operation.

    python tests/run.py team_release -v

Columns added after T1: `team_turns.committed_at` (a lesson is written once), `teams.pinned_at`
(pinning), `team_members.identity_json` (historical identity per agent_key). The T1 schema is
copied verbatim below so the test needs no git history. The database is a throwaway SQLite file.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-release-')

import team_store  # noqa: E402
import ui_targets  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


# The team store schema as it was at T1, verbatim.
T1_SCHEMA = """
CREATE TABLE IF NOT EXISTS teams(
  team_id TEXT PRIMARY KEY, brain_id TEXT NOT NULL, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
  session_id TEXT NOT NULL, leader_key TEXT, leader_mode TEXT NOT NULL DEFAULT 'limited',
  status TEXT NOT NULL DEFAULT 'active', caps_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS teams_brain ON teams(brain_id, updated_at);
CREATE TABLE IF NOT EXISTS team_members(
  team_id TEXT NOT NULL, agent_key TEXT NOT NULL, slug_at_join TEXT NOT NULL DEFAULT '',
  role TEXT NOT NULL DEFAULT 'member', status TEXT NOT NULL DEFAULT 'active',
  managed_by_team INTEGER NOT NULL DEFAULT 0, joined_at REAL NOT NULL, left_at REAL,
  PRIMARY KEY(team_id, agent_key));
CREATE INDEX IF NOT EXISTS team_members_agent ON team_members(agent_key, status);
CREATE TABLE IF NOT EXISTS team_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, team_id TEXT NOT NULL, kind TEXT NOT NULL, by TEXT NOT NULL DEFAULT '',
  before_json TEXT NOT NULL DEFAULT '{}', after_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS team_events_team ON team_events(team_id, id);
CREATE TABLE IF NOT EXISTS team_steps(
  step_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, team_id TEXT NOT NULL, seq INTEGER NOT NULL, kind TEXT NOT NULL,
  agent_key TEXT NOT NULL, job_revision INTEGER NOT NULL, brief TEXT NOT NULL DEFAULT '',
  input_refs_json TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'queued', parent_step TEXT,
  result_msg_id INTEGER, applied INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL, updated_at REAL NOT NULL, UNIQUE(task_id, seq));
CREATE TABLE IF NOT EXISTS team_turns(
  turn_id TEXT PRIMARY KEY, team_id TEXT NOT NULL, task_id TEXT, step_id TEXT, agent_key TEXT NOT NULL,
  role TEXT NOT NULL, engine TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'reserved', engine_at REAL, tokens_in INTEGER, tokens_out INTEGER, cost_usd REAL,
  created_at REAL NOT NULL, settled_at REAL);
CREATE INDEX IF NOT EXISTS team_turns_team ON team_turns(team_id, created_at);
CREATE INDEX IF NOT EXISTS team_turns_task ON team_turns(task_id);
CREATE TABLE IF NOT EXISTS agent_busy(
  agent_key TEXT PRIMARY KEY, team_id TEXT NOT NULL, turn_id TEXT NOT NULL, lease_until REAL NOT NULL);
"""

# One team from the T1 era: a leader, a member who left, one settled turn and its creation event.
now = time.time()
T1_ROWS = (
    (
        "INSERT INTO teams VALUES('tm_old','B','Nhóm cũ','mô tả','s1','ag_lan','limited','active',"
        '\'{"daily_turns": 40, "task_turns": 30}\',?,?)',
        (now - 100, now - 100),
    ),
    (
        "INSERT INTO team_members VALUES('tm_old','ag_lan','lan','leader','active',0,?,NULL)",
        (now - 100,),
    ),
    (
        "INSERT INTO team_members VALUES('tm_old','ag_cu','cu','member','removed',0,?,?)",
        (now - 100, now - 50),
    ),
    (
        'INSERT INTO team_turns(turn_id,team_id,agent_key,role,status,created_at) '
        "VALUES('tu_1','tm_old','ag_lan','leader_reply','ok',?)",
        (now - 90,),
    ),
    (
        "INSERT INTO team_events(team_id,kind,by,created_at) VALUES('tm_old','created','owner',?)",
        (now - 100,),
    ),
)

db_path = Path(tempfile.mkdtemp(prefix='naota-team-release-store-')) / 'team.sqlite3'
with closing(sqlite3.connect(str(db_path))) as db:
    db.executescript(T1_SCHEMA)
    for sql, params in T1_ROWS:
        db.execute(sql, params)
    db.commit()

teams = team_store.TeamStore(db_path)
with closing(sqlite3.connect(str(db_path))) as db:
    columns = {
        table: {row[1] for row in db.execute(f'PRAGMA table_info({table})').fetchall()}
        for table in ('teams', 'team_members', 'team_turns')
    }
check(
    'a T1 store opened by the release code gains pinned_at, identity_json and committed_at',
    'pinned_at' in columns['teams']
    and 'identity_json' in columns['team_members']
    and 'committed_at' in columns['team_turns'],
    columns,
)

old_team = teams.get('tm_old')
check(
    'the old team is intact: name, leader, the changed cap, not pinned',
    old_team
    and old_team['name'] == 'Nhóm cũ'
    and old_team['leader_key'] == 'ag_lan'
    and old_team['caps']['task_turns'] == 30
    and old_team['pinned_at'] is None,
    old_team,
)
check(
    'the stored daily cap of 40 no longer applies (17/11/2026): unlimited',
    old_team['caps']['daily_turns'] is None,
    old_team['caps'],
)

roster = teams.members('tm_old', include_removed=True)
check(
    'old members are intact (the one who left too), with no identity snapshot yet',
    {m['agent_key']: m['status'] for m in roster} == {'ag_lan': 'active', 'ag_cu': 'removed'}
    and all(m['identity'] is None for m in roster),
    roster,
)
check('the old turn still counts (daily cap)', teams.count_team_turns('tm_old', now - 1000) == 1)
check('the team list can be read', [x['team_id'] for x in teams.list_teams('B')] == ['tm_old'])

teams.set_pinned('tm_old', True)
teams.set_identity('tm_old', 'ag_cu', {'slug': 'cu', 'name': 'Cũ', 'avatar': None})


def departed_member():
    roster_now = teams.members('tm_old', include_removed=True)
    return next(m for m in roster_now if m['agent_key'] == 'ag_cu')


check(
    'new operations work on the old store: pinning and the identity snapshot',
    teams.get('tm_old')['pinned_at'] is not None and departed_member()['identity']['name'] == 'Cũ',
)
check(
    'the per-job block record works on the old store (None when there is none)',
    teams.cap_record('tm_old', 't_x') is None,
)
reopened = team_store.TeamStore(db_path)
check(
    'opening a second time: no error, the new data is there',
    reopened.get('tm_old')['pinned_at'] is not None,
)

# Integration review: the snapshot and the kept copy of EVERY upgraded store (holding all chats
# and jobs) must stay out of git when Naota runs with the default state folder server/ (a fork
# has to stay clean).
upgrade_leftovers = [
    f'server/{base}{suffix}'
    for base in ('conversations.db', 'kanban.sqlite3', 'team.sqlite3')
    for suffix in ('.pre-team-chat', '.post-team-chat-20261014-120000')
]
tracked = [
    name
    for name in upgrade_leftovers
    if subprocess.run(['git', 'check-ignore', '-q', name], cwd=str(ROOT)).returncode != 0
]
check(
    'the .pre-team-chat snapshot and the .post-team-chat-* copy of all three stores are gitignored',
    not tracked,
    tracked,
)

# Integration review: a bare "nhom" alias for the Teams page matched as a sub-phrase and hijacked
# phrases about sidebar GROUPS ("nhóm việc", "nhóm code"...). Those must land where they used to;
# only phrases that really ask for the Teams page go there.
# Kanban became the Tasks page, so "việc" now resolves to "tasks" (same place, new id).
UNCHANGED_SINCE_0137 = {
    'nhóm việc': 'tasks',
    'nhóm code': 'terminal',
    'mở nhóm trợ lý': 'workspace',
    'nhóm hệ thống': '',
    'nhóm kết nối': 'mcp',
    'nhóm bộ não': 'models',
    'mở cộng sự': 'workspace',
    'trang việc': 'tasks',
}
resolved = {phrase: ui_targets.resolve_page(phrase) for phrase in UNCHANGED_SINCE_0137}
check(
    'voice: phrases about sidebar groups keep their old page',
    resolved == UNCHANGED_SINCE_0137,
    {
        p: (resolved[p], UNCHANGED_SINCE_0137[p])
        for p in resolved
        if resolved[p] != UNCHANGED_SINCE_0137[p]
    },
)
TEAMS_PAGE_PHRASES = [
    'nhóm',
    'mở trang nhóm',
    'trang nhóm',
    'nhóm chat',
    'mở nhóm chat',
    'team',
    'teams',
    'mở trang teams',
]
resolved = {phrase: ui_targets.resolve_page(phrase) for phrase in TEAMS_PAGE_PHRASES}
check(
    'voice: asking for the Teams page lands on the Teams page',
    all(page == 'teams' for page in resolved.values()),
    resolved,
)

print(f'\n{"FAIL" if failures else "PASS"} - test_team_release: {len(failures)} lỗi')
raise SystemExit(1 if failures else 0)
