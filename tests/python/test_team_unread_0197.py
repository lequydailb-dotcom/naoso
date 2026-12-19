"""Per-team unread count and @ mark, only the leader may call the owner, and notices per team with
a mute switch.

Run with `python tests/python/test_team_unread_0197.py`.

The owner asked for: a badge with the number of unread messages and whether they were @-mentioned;
the leader agent being the one allowed to tag the owner; team notices reaching the owner only when
they carry that tag; and a muted team never pinging the device, tag or not. This drives the real
host; no model is called.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sqlite3
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-unread-')
BRAIN_DIR = Path(tempfile.mkdtemp(prefix='naota-team-unread-brain-')).resolve()
(BRAIN_DIR / 'agents').mkdir()
for slug, display in (('lan', 'Lan'), ('minh', 'Minh')):
    (BRAIN_DIR / 'agents' / f'{slug}.md').write_text(
        f'---\nname: {display}\nrole: Thành viên\n---\nBạn là {display}.\n',
        encoding='utf-8',
        newline='\n',
    )

import main  # noqa: E402
import team_runner  # noqa: E402
import team_store  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

fails = []
BRAIN = {'brain': str(BRAIN_DIR)}
SAME_ORIGIN = {'origin': 'http://127.0.0.1:8080'}
CALL = '@Chủ nhóm'
NOTHING_UNREAD = {'n': 0, 'at': 0}


def check(name, cond, extra=''):
    shown = f'  {str(extra)[:500]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        fails.append(name)


api = main._TEAM_API
inbox = []
published = []


async def record_notice(session_id, text):
    inbox.append((session_id, text))


def run_only_inbox_delivery(coro):
    # Inbox delivery is the one background job run here; member turns (model calls) and socket
    # packets are closed unrun.
    if getattr(getattr(coro, 'cr_code', None), 'co_name', '') == 'deliver':
        return asyncio.run(coro)
    coro.close()


async def nothing():
    return None


def record_broadcast(event):
    published.append(event)
    return nothing()


api.deps.spawn = run_only_inbox_delivery
api.deps.notify = record_notice
api.deps.broadcast = record_broadcast

client = TestClient(main.app, base_url='http://127.0.0.1:8080')


def post(path, **kwargs):
    return client.post(path, params=BRAIN, headers=SAME_ORIGIN, **kwargs)


def create_team(body):
    return post('/teams', json=body).json()['team']


team = create_team({'name': 'Web bán hàng', 'members': ['lan', 'minh'], 'leader_slug': 'lan'})
TID, SID = team['team_id'], team['session_id']
keys = {m['slug_at_join']: m['agent_key'] for m in api.teams().members(TID)}
LEADER, MEMBER = keys['lan'], keys['minh']
runner = api.runner()


def list_row():
    rows = client.get('/teams', params=BRAIN).json()['teams']
    return {t['team_id']: t for t in rows}[TID]


def say(text, author, kind='agent', team_row=None):
    """Post into the team the way the runner does, and return the new message id."""
    target = team_row or api.teams().get(TID)
    if kind == 'system':
        return runner._post(target, text, author_kind='system', role='system')
    return runner._post(target, text, author_kind='agent', author_ref=author)


def message_meta(session_id, message_id):
    return api.deps.session_store().team_message(session_id, message_id)['meta']


def set_mute(team_id, on):
    return post(f'/teams/{team_id}/mute', json={'on': on})


def brief_pause():
    # Timestamps must move past the last read mark before the next posts.
    time.sleep(0.02)


first = list_row()
check(
    'a new team has nothing unread and is not muted',
    first['unread'] == NOTHING_UNREAD and first['muted'] is False,
    first,
)

# ---- unread ----
brief_pause()
say('Em đã xem xong bản nháp.', MEMBER)
say('Đã giao việc cho Minh.', None, kind='system')
post(f'/teams/{TID}/messages', json={'text': 'Ok', 'client_msg_id': 'u1'})
unread = list_row()['unread']
check(
    "the owner's own message reads the team: earlier messages are no longer unread",
    unread['n'] == 0,
    unread,
)
brief_pause()
say('Em đã xem xong bản nháp.', MEMBER)
say('Đã giao việc cho Minh.', None, kind='system')
unread = list_row()['unread']
check(
    'assistant and system messages after the owner read the team count as unread',
    unread == {'n': 2, 'at': 0},
    unread,
)

# ---- only the leader calls the owner ----
inbox.clear()
from_member = say(f'{CALL} anh chọn mẫu A hay B?', MEMBER)
check(
    'a member calling @Chủ nhóm is not flagged and does not notify',
    not message_meta(SID, from_member).get('asks_owner') and inbox == [],
    inbox,
)
from_leader = say(f'{CALL} anh chọn mẫu A hay B?', LEADER)
check(
    'the leader calling @Chủ nhóm is flagged',
    message_meta(SID, from_leader).get('asks_owner') is True,
)
check(
    "it reaches the owner's inbox once, with who called and the team name, without the raw @ tag",
    len(inbox) == 1
    and inbox[0][0] == SID
    and all(part in inbox[0][1] for part in ('Lan', 'Web bán hàng', 'mẫu A hay B'))
    and CALL not in inbox[0][1],
    inbox,
)
unread = list_row()['unread']
check('the list counts it and shows the @ mark', unread == {'n': 4, 'at': 1}, unread)
check('plain messages never notify (only a call to the owner does)', len(inbox) == 1)

# ---- read ----
published.clear()
opened = post(f'/teams/{TID}/opened')
after_open = list_row()
check(
    'opening the team reads it: no unread, no @',
    opened.status_code == 200 and after_open['unread'] == NOTHING_UNREAD,
    after_open,
)
check(
    'other pages and devices are told the team is read',
    any(e.get('type') == 'team_read' and e.get('team_id') == TID for e in published),
    published,
)

# ---- mute ----
updated_before = api.teams().get(TID)['updated_at']
muted = set_mute(TID, True)
check(
    'POST /mute turns notifications off',
    muted.status_code == 200 and muted.json().get('muted') is True and list_row()['muted'] is True,
    muted.text,
)
check(
    'muting is not an edit (list order stays) but is logged',
    api.teams().get(TID)['updated_at'] == updated_before
    and any(e['kind'] == 'muted' for e in api.teams().events(TID, 50)),
)
inbox.clear()
brief_pause()
say(f'{CALL} anh duyệt giúp em.', LEADER)
check('a muted team stays silent even when the leader calls the owner', inbox == [], inbox)
unread = list_row()['unread']
check('its unread count and @ still show on the list', unread == {'n': 1, 'at': 1}, unread)
runner._notify(TID, 'Việc nhóm "x" bị chặn: thiếu quyền')
check("a muted team's other notices (a blocked job) stay silent too", inbox == [], inbox)
set_mute(TID, False)
say(f'{CALL} xong rồi ạ.', LEADER)
check('unmuted again: the call reaches the owner', len(inbox) == 1, inbox)
check('muting an unknown team is a 404', set_mute('tm_nope', True).status_code == 404)

# ---- no leader: any member may call the owner ----
leaderless = create_team({'name': 'Không trưởng', 'members': ['lan', 'minh']})
if leaderless.get('leader_key'):
    api.teams().set_leader(leaderless['team_id'], None)
leaderless = api.teams().get(leaderless['team_id'])
someone = api.teams().members(leaderless['team_id'])[0]['agent_key']
call = say(f'{CALL} cần anh quyết.', someone, team_row=leaderless)
check(
    "a team with no leader: any member's call to the owner is flagged",
    not leaderless.get('leader_key')
    and message_meta(leaderless['session_id'], call).get('asks_owner') is True,
    leaderless,
)

# ---- prompt and migration ----
group_note = '\n'.join(team_runner.INTERNAL_GROUP_NOTE)
check(
    'members are told only the leader calls @Chủ nhóm and the others go through the leader',
    all(part in group_note for part in ('Chỉ trưởng nhóm', CALL, 'gọi trưởng nhóm')),
)
legacy_db = Path(tempfile.mkdtemp(prefix='naota-team-mig-')) / 'teams.db'
conn = sqlite3.connect(legacy_db)
conn.execute(
    'CREATE TABLE teams(team_id TEXT PRIMARY KEY, brain_id TEXT, name TEXT, description TEXT, session_id TEXT, '
    'leader_key TEXT, leader_mode TEXT, status TEXT, caps_json TEXT, created_at REAL, updated_at REAL)'
)
conn.execute("INSERT INTO teams VALUES('tm_old','b','Cũ','','s','','','active','{}',1.0,1.0)")
conn.commit()
conn.close()
upgraded_at = time.time()
legacy = team_store.TeamStore(legacy_db).get('tm_old')
check(
    'an existing team counts as read at the upgrade (no flood of old unread messages)',
    legacy is not None and legacy['read_at'] >= upgraded_at - 1 and legacy['muted'] is False,
    legacy,
)


def source(relative):
    return (ROOT / relative).read_text(encoding='utf-8')


teams_page = source('dashboard/teams.js')
check(
    'the page reads the open team as messages land and on returning to the tab',
    'readLater()' in teams_page and "'visibilitychange', handleVisible" in teams_page,
)
check(
    'the mute switch reuses the pin saver',
    'function toggleMute(' in teams_page
    and 'return pinTeamWith(ident, isOn, button, {' in teams_page,
)
check(
    'app.js hands team_read to the Teams page',
    "pkt.type === 'team_read'" in source('dashboard/app.js'),
)
for relative in (
    'server/team_store.py',
    'server/team_api.py',
    'server/team_runner.py',
    'server/sessions.py',
    'dashboard/teams.js',
):
    text = source(relative)
    check(f'{relative} has no long dash', '\u2014' not in text and '\u2013' not in text)

print()
print(('FAIL - ' + str(len(fails)) + ' check(s)') if fails else 'PASS - test_team_unread_0197')
raise SystemExit(1 if fails else 0)
