"""Team chat GOAL T1 through the real host (main.py and the `/teams/*`, `/agents`,
`/resonance/agents/*` routes).

Run with `python tests/run.py team_t1_goal_host -v`.

Team turns go to a scripted engine (it replaces `deps.engine_for`), and building a real engine
(`team_engine.build`) stops the test on the spot, so a later API change cannot quietly reach a real
model. Cases:
- H5 the team view carries the limits table; the owner sets unlimited through the route; a server
  limit cannot be set.
- H6 a full-authority leader's `set_resonance`: switching on wakes the goals exactly like the
  owner's toggle route (`wake_agent_goals`) and logs by=leader; an assistant the owner switched off
  and this team does not manage stays off.
- H7 (GOAL 12.1) editing an assistant's tags (replace the set, add, rename, delete a tag) leaves
  membership, leadership and authority alone.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-goal-host-')
BRAIN = Path(tempfile.mkdtemp(prefix='naota-team-goal-host-brain-'))
(BRAIN / 'agents').mkdir()
for slug, display in (('lan', 'Lan'), ('minh', 'Minh'), ('hoa', 'Hoa')):
    (BRAIN / 'agents' / f'{slug}.md').write_text(
        f'---\nname: {display}\nrole: Thành viên\n---\nBạn là {display}.\n',
        encoding='utf-8',
        newline='\n',
    )

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

fails = []
QUERY = f'?brain={BRAIN}'


def check(name, cond, extra=''):
    shown = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        fails.append(name)


def directive(**op):
    return f'\n<!-- NAOTA_TEAM: {json.dumps(op, ensure_ascii=False)} -->'


class RealEngineUsed(AssertionError):
    pass


def refuse_real_engine(*args, **kwargs):
    raise RealEngineUsed('test tried to build a REAL team engine; the fake engine must be used')


# Guard: no path in this test may reach a real model.
main.team_engine.build = refuse_real_engine

published, spawned, engine_calls = [], [], []
leader_lines = {}  # (agent_key, role) -> queued answers


async def record_publish(event):
    published.append(event)


def scripted_engine_for(team, agent_key, role):
    async def answer(req):
        engine_calls.append(req)
        pending = leader_lines.get((agent_key, role)) or []
        text = pending.pop(0) if pending else f'{agent_key} {role} xong'
        return {'text': text, 'tokens_in': 1, 'tokens_out': 1}

    return 'fake', 'fake-model', answer


main._CHAT_RUNTIME.publish = record_publish
api = main._TEAM_API
api.deps.spawn = spawned.append
api.deps.notify = lambda session_id, text: None
api.deps.engine_for = scripted_engine_for


def drain():
    """Run whatever the routes handed to spawn, then wait for every job they started."""

    async def run_spawned():
        while spawned:
            work = spawned.pop(0)
            if asyncio.iscoroutine(work):
                await work
        await api.runner().wait_jobs()

    asyncio.run(run_spawned())


client = TestClient(main.app, base_url='http://127.0.0.1:8080')


def team_view():
    return client.get(f'/teams/{TEAM_ID}{QUERY}').json()['team']


def post_caps(caps):
    return client.post(f'/teams/{TEAM_ID}/caps{QUERY}', json={'caps': caps})


def resonance_agents():
    return {a['slug']: a for a in client.get(f'/resonance/agents{QUERY}').json()['agents']}


def toggle_auto(slug, enabled):
    return client.post(f'/resonance/agents/toggle{QUERY}', json={'slug': slug, 'enabled': enabled})


def leader_says_then_owner_writes(answer, text, client_msg_id):
    """Queue the leader's next chat answer, post the owner's message, and run the reply."""
    leader_lines[(KEYS['lan'], 'leader_reply')] = [answer]
    client.post(
        f'/teams/{TEAM_ID}/messages{QUERY}', json={'text': text, 'client_msg_id': client_msg_id}
    )
    drain()


def auto_on(slug):
    return directive(op='set_resonance', agent=slug, on=True)


created = client.post(
    f'/teams{QUERY}',
    json={'name': 'Vận hành', 'members': ['lan', 'minh', 'hoa'], 'leader_slug': 'lan'},
)
TEAM = created.json()['team']
TEAM_ID = TEAM['team_id']
KEYS = {m['slug']: m['agent_key'] for m in TEAM['members']}
check(
    'tạo nhóm qua route',
    created.status_code == 200 and TEAM['leader_key'] == KEYS['lan'],
    created.text,
)

# ----- H5: the limits table, and the owner's unlimited through the route -----
limits = TEAM['authority'].get('limits') or []
check(
    'H5 khung nhìn nhóm có bảng giới hạn đủ bốn nhóm',
    {row['category'] for row in limits} == {'owner', 'leader', 'server', 'provider'},
    limits,
)
saved = post_caps({'help_depth': {'unlimited': True}})
check(
    'H5 chủ đặt Không giới hạn qua route: lưu null',
    saved.status_code == 200 and saved.json()['team']['caps']['help_depth'] is None,
    saved.text,
)
# Since 17/11/2026 there is no daily turn cap. An old page that still sends one gets a 200, nothing
# is stored, and the "used today" row stays unlimited.
saved = post_caps({'daily_turns': 5})
check(
    'H5 gửi trần lượt mỗi ngày (đã bỏ) qua route: 200, vẫn không giới hạn',
    saved.status_code == 200
    and saved.json()['team']['caps']['daily_turns'] is None
    and saved.json()['team']['usage']['cap'] is None,
    saved.text,
)
saved = post_caps({'running_jobs': 2})
# 17/11/2026: running_jobs has no cap at all.
check(
    'H5 trần máy chủ (việc chạy cùng lúc mỗi nhóm) không đặt được qua route',
    saved.status_code in (400, 409) and team_view()['caps']['running_jobs'] is None,
    saved.text,
)
post_caps({'help_depth': 2})

# ----- H6: the leader's set_resonance wakes the goals; the managed-by rule -----
managed = client.post(f"/teams/{TEAM_ID}/members/{KEYS['minh']}/managed{QUERY}", json={'on': True})
check('H6 chủ giao Minh cho nhóm quản lý', managed.status_code == 200)
grant = {
    'caps': {},
    'ceilings': {'task_turns': 24, 'task_steps': 12, 'help_depth': 3, 'daily_turns': 200},
    'can_interrupt': False,
    'providers_unlimited': [],
    'billing': 'subscription',
}
granted = client.post(f'/teams/{TEAM_ID}/authority{QUERY}', json={'mode': 'full', 'grant': grant})
AUTHORITY_ID = granted.json()['team']['authority']['authority']['id']
check('H6 chủ bật Toàn quyền', granted.status_code == 200, granted.text)
# Switch Auto on and back off, so both assistants end up switched off by the owner.
for slug in ('minh', 'hoa'):
    toggle_auto(slug, True)
    toggle_auto(slug, False)

resonance = main._resonance_store()
woken = []
real_wake = resonance.wake_agent_goals


def recording_wake(brain_id, agent_key, *args, **kwargs):
    woken.append(agent_key)
    return real_wake(brain_id, agent_key, *args, **kwargs)


def failing_wake(brain_id, agent_key, *args, **kwargs):
    raise RuntimeError('database is locked')


resonance.wake_agent_goals = recording_wake

current = resonance_agents()
check(
    'H6 chủ đã tắt Auto của Minh và Hoa',
    not current['minh']['enabled'] and not current['hoa']['enabled'],
)
leader_says_then_owner_writes('Bật Auto cho Hoa.' + auto_on('hoa'), 'Bật Auto cho Hoa', 'h1')
hoa = resonance_agents()['hoa']
check(
    'H6 Hoa chỉ tham gia (nhóm không quản lý): trưởng nhóm Toàn quyền không bật lại được, không đánh thức gì',
    not hoa['enabled'] and KEYS['hoa'] not in woken,
    (hoa, woken),
)
leader_says_then_owner_writes('Bật Auto cho Minh.' + auto_on('minh'), 'Bật Auto cho Minh', 'h2')
minh_events = resonance.agent_events(main._brain_key(str(BRAIN)), KEYS['minh'])
minh = resonance_agents()['minh']
check(
    'H6 Minh do nhóm quản lý, Toàn quyền: bật được và mục tiêu được đánh thức NGAY (như route của chủ)',
    minh['enabled'] and woken == [KEYS['minh']],
    (minh, woken),
)
# The resonance store records the actor as "<role>:<by>" (the host's Principal acts for the
# owner), so the value ends in leader:<key>.
check(
    'H6 nhật ký: sự kiện bật của Cộng hưởng ghi by=leader:<mã trưởng nhóm>',
    minh_events
    and minh_events[-1]['kind'] == 'enabled'
    and minh_events[-1]['by'].endswith(f"leader:{KEYS['lan']}"),
    minh_events[-2:],
)
turn_engines = [t['engine'] for t in api.teams().turns(TEAM_ID)]
check(
    'H6 engine giả đã được dùng, không có lượt nào tới engine thật',
    len(engine_calls) >= 2 and all(engine == 'fake' for engine in turn_engines),
    turn_engines,
)


# ----- H7: tag edits change neither membership, leadership nor authority (GOAL 4.1, 12.1) -----
def team_snapshot():
    view = team_view()
    authority = view['authority']['authority'] or {}
    agents_now = resonance_agents()
    return {
        'members': sorted(
            (m['agent_key'], m['role'], m['status'], m['managed']) for m in view['members']
        ),
        'leader': view['leader_key'],
        'mode': view['leader_mode'],
        'auth': (authority.get('id'), authority.get('leader_key')),
        'teams': sorted(t['team_id'] for t in client.get(f'/teams{QUERY}').json()['teams']),
        'keys': {slug: agents_now[slug]['agent_key'] for slug in ('lan', 'minh', 'hoa')},
    }


brain_form = {'brain': str(BRAIN)}
snapshot_before = team_snapshot()
tag_edits = (
    client.post(
        '/capability/meta',
        data={'kind': 'agent', 'slug': 'minh', **brain_form, 'add_tags': '["Marketing"]'},
    ),
    client.post(
        '/agents',
        data={
            'slug': 'lan',
            'name': 'Lan',
            'role': 'Thành viên',
            'prompt': 'Bạn là Lan.',
            **brain_form,
            'tags': '["Bán hàng", "Vận hành"]',
        },
    ),
    client.post(
        '/agents/tags/rename', data={**brain_form, 'from_tag': 'Marketing', 'to_tag': 'Tiếp thị'}
    ),
    client.post('/agents/tags/delete', data={**brain_form, 'tag': 'Vận hành'}),
)
check(
    'H7 bốn thao tác tag thành công',
    all(resp.status_code == 200 for resp in tag_edits),
    [resp.status_code for resp in tag_edits],
)
tags_on_disk = {
    slug: (main._read_md(BRAIN / 'agents' / f'{slug}.md')[0] or {}).get('tags')
    for slug in ('lan', 'minh')
}
check(
    'H7 tag đã đổi thật trên file trợ lý',
    tags_on_disk['lan'] == ['Bán hàng'] and tags_on_disk['minh'] == ['Tiếp thị'],
    tags_on_disk,
)
snapshot_after = team_snapshot()
check(
    'H7 đổi tag: thành viên, vai, trạng thái, nhóm quản lý không đổi',
    snapshot_after['members'] == snapshot_before['members'],
    (snapshot_before['members'], snapshot_after['members']),
)


def leadership(snapshot):
    return snapshot['leader'], snapshot['mode'], snapshot['auth']


check(
    'H7 đổi tag: trưởng nhóm, chế độ quyền và dòng Toàn quyền không đổi',
    leadership(snapshot_after) == leadership(snapshot_before)
    and snapshot_after['auth'][0] == AUTHORITY_ID,
    (snapshot_before, snapshot_after),
)
check(
    'H7 đổi tag: không tạo hay ghép nhóm nào, mã bền của trợ lý giữ nguyên',
    snapshot_after['teams'] == snapshot_before['teams']
    and snapshot_after['keys'] == snapshot_before['keys'],
    (snapshot_before, snapshot_after),
)

# ----- H8 (T1 review #5): Auto is switched on and recorded even when the wake-up fails -----
toggle_auto('minh', False)
resonance.wake_agent_goals = failing_wake
leader_says_then_owner_writes(
    'Bật lại Auto cho Minh.' + auto_on('minh'), 'Bật lại Auto cho Minh', 'h8'
)
resonance.wake_agent_goals = recording_wake
team_events = api.teams().events(TEAM_ID)
event_kinds = [e['kind'] for e in team_events]
leader_answer = [
    m
    for m in client.get(f'/teams/{TEAM_ID}/messages{QUERY}').json()['messages']
    if m['author_kind'] == 'agent' and m['author_ref'] == KEYS['lan']
][-1]
minh = resonance_agents()['minh']
check(
    'H8 đánh thức lỗi: Auto của Minh VẪN bật (trạng thái thật, không cuộn lại)',
    minh['enabled'],
    minh,
)
check(
    'H8 nhật ký nhóm có agent_set_resonance và agent_wake_failed kèm nguyên nhân',
    event_kinds.count('agent_wake_failed') == 1
    and 'agent_set_resonance' in event_kinds
    and 'locked'
    in next(e for e in team_events if e['kind'] == 'agent_wake_failed')['after']['error'],
    [(e['kind'], e.get('after')) for e in team_events[:4]],
)
notes = leader_answer['meta']['notes']
check(
    'H8 ghi chú trên tin nói Auto đã bật, không báo lệnh thất bại',
    any('Auto đã bật' in n for n in notes)
    and not any('Không áp được lệnh' in n or 'lỗi' == n for n in notes),
    notes,
)

# ----- H9 (T1 review #7): NaN and infinity sent to the caps route get a 4xx, nothing is stored,
# and the error reply is valid JSON -----
caps_before = team_view()['caps']
for raw in (
    '{"caps": {"busy_wait_s": NaN}}',
    '{"caps": {"task_turns": Infinity}}',
    '{"caps": {"help_depth": -Infinity}}',
    '{"caps": {"mentions": 1e400}}',
    '{"caps": ["task_turns"]}',
):
    resp = client.post(
        f'/teams/{TEAM_ID}/caps{QUERY}', content=raw, headers={'content-type': 'application/json'}
    )
    try:
        error_json = resp.json().get('ok') is False
    except ValueError:
        error_json = False
    check(
        f'H9 caps {raw}: trả 4xx kèm JSON lỗi hợp lệ',
        400 <= resp.status_code < 500 and error_json,
        (resp.status_code, resp.text),
    )
caps_after = team_view()['caps']
check('H9 không giá trị hỏng nào được lưu', caps_after == caps_before, (caps_before, caps_after))

print(f'\n{len(fails)} FAIL' if fails else '\nALL OK')
raise SystemExit(1 if fails else 0)
