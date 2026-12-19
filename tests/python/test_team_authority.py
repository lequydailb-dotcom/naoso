"""Team chat T3: a leader holding full authority ("Toàn quyền"), spec sections 13 and 15.2, TC31 to TC36.

    python tests/run.py team_authority -v

Stores and runner are the real ones over temporary SQLite files; engines replay a script and
admin commands arrive as NAOTA_TEAM blocks. Host-side actions (create an agent, edit a prompt,
turn on Cộng hưởng, issue a key) go to a stand-in that just records each call. No model runs.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-auth-')
TEMP = Path(tempfile.mkdtemp(prefix='naota-team-auth-w-'))

import sessions  # noqa: E402
import task_store  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{detail}")
    if not cond:
        failures.append(name)


def team_directive(**op):
    """The hidden NAOTA_TEAM comment the leader appends to issue a command."""
    payload = json.dumps(op, ensure_ascii=False)
    return f'\n<!-- NAOTA_TEAM: {payload} -->'


class FakeHost:
    """The host operations admin commands rely on, kept in memory: slug -> {name, prompt}."""

    def __init__(self):
        self.agents = {
            'lan': {'name': 'Lan', 'prompt': 'Bạn là Lan.'},
            'minh': {'name': 'Minh', 'prompt': 'Minh'},
            'hoa': {'name': 'Hoa', 'prompt': 'Hoa'},
            'tu': {'name': 'Tú', 'prompt': 'Tú'},
        }
        self.keys = {slug: f'ag_{slug}' for slug in self.agents}
        self.calls = []
        self.resonance = {}

    def register(self, root, slug):
        key = self.keys.setdefault(slug, f'ag_{slug}')
        return {'agent_key': key, 'slug': slug}

    def exists(self, root, slug):
        return slug in self.agents

    def create_agent(self, root, name, role, prompt):
        base = name.lower().replace(' ', '-')
        slug = base
        suffix = 2
        while slug in self.agents:
            slug = f'{base}-{suffix}'
            suffix += 1
        self.agents[slug] = {'name': name, 'prompt': prompt, 'role': role}
        self.calls.append(('create', slug))
        return slug

    def edit_prompt(self, root, slug, prompt):
        self.agents[slug]['prompt'] = prompt
        self.calls.append(('edit', slug))

    def set_resonance(self, root, slug, on, by):
        self.resonance[slug] = (on, by)
        self.calls.append(('resonance', slug, on))

    def slug_of(self, key):
        for slug, known_key in self.keys.items():
            if known_key == key:
                return slug
        return None


class ScriptedEngines:
    """Replays queued answers per (agent, role); an answer may be an async function of the request."""

    def __init__(self):
        self.script = {}
        self.calls = []

    def say(self, agent, role, *answers):
        self.script.setdefault((agent, role), []).extend(answers)

    def engine_for(self, team, agent_key, role):
        async def answer_turn(req):
            self.calls.append(req)
            waiting = self.script.get((agent_key, role)) or []
            answer = waiting.pop(0) if waiting else f'{agent_key} {role} xong'
            if callable(answer):
                answer = await answer(req)
            return {'text': answer}

        return 'aux', 'fake-model', answer_turn


world_counter = [0]


def build_world(label):
    """A numbered folder holding one team (Lan leads, Minh works) plus its runner and fakes."""
    world_counter[0] += 1
    folder = TEMP / f'{world_counter[0]:02d}-{label}'
    folder.mkdir()
    chats = sessions.SessionStore(db_path=folder / 'chat.db')
    tasks = task_store.TaskStore(folder / 'kanban.sqlite3')
    teams = team_store.TeamStore(folder / 'team.sqlite3')
    engines = ScriptedEngines()
    host = FakeHost()

    def describe_member(root, key):
        slug = host.slug_of(key)
        if not slug or slug not in host.agents:
            return None
        agent = host.agents[slug]
        return {
            'slug': slug,
            'name': agent['name'],
            'system': agent['prompt'],
            'model': '',
            'model_provider': '',
        }

    runner = TR.TeamRunner(
        teams=teams,
        tasks=tasks,
        sessions=chats,
        engine_for=engines.engine_for,
        agent_info=describe_member,
        admin=host,
    )
    team_id = team_store.new_team_id()
    session_id = chats.create_session(brain=str(folder), channel=f'team:{team_id}')
    teams.create_team(str(folder), label, '', session_id, team_id=team_id)
    for slug in ('lan', 'minh'):
        teams.add_member(team_id, host.keys[slug], slug)
    teams.set_leader(team_id, 'ag_lan')
    return runner, teams, tasks, chats, engines, host, teams.get(team_id)


def run_sync(coro):
    return asyncio.run(coro)


def team_messages(chats, team):
    return chats.get_team_messages_page(team['session_id'], limit=200)['messages']


def owner_says(runner, team, text, msg_key):
    """The owner writes in the team chat and the replies run to completion."""
    submitted = runner.submit(team['team_id'], text, client_msg_id=msg_key)
    return run_sync(runner.run_replies(submitted))


FULL_GRANT = {
    'caps': {'task_turns': {'unlimited': True}},
    'ceilings': {
        'task_turns': {'unlimited': True},
        'daily_turns': 200,
        'task_steps': 20,
        'help_depth': 3,
    },
    'can_interrupt': False,
    'providers_unlimited': ['aux'],
    'billing': 'subscription',
}

# TC31: the leader cannot grant itself full authority; the owner can, it is recorded, and every
# admin command leaves an event.
runner, teams, tasks, chats, engines, host, team = build_world('tc31')
engines.say(
    'ag_lan',
    'leader_reply',
    'Tôi tự bật Toàn quyền.'
    + team_directive(op='set_authority', mode='full')
    + team_directive(op='add_member', slug='hoa'),
)
owner_says(runner, team, 'Chào', 'c1')
check(
    'TC31 giới hạn: trưởng nhóm không tự bật Toàn quyền (không có op nào làm được)',
    teams.active_authority(team['team_id']) is None,
)
check(
    'TC31 giới hạn: lệnh quản trị bị bỏ, có ghi chú, không thêm thành viên',
    not teams.is_active_member(team['team_id'], 'ag_hoa')
    and any('Toàn quyền' in n for n in team_messages(chats, team)[-1]['meta']['notes']),
    team_messages(chats, team)[-1]['meta']['notes'],
)
check(
    'TC31 giới hạn: lời nhắc của trưởng nhóm không có khối Toàn quyền',
    '## Toàn quyền' not in engines.calls[-1]['prompt'],
)
granted = runner.grant_authority(team['team_id'], FULL_GRANT, by='owner')
owner_says(runner, team, 'Có gì mới?', 'c1b')
leader_prompt = engines.calls[-1]['prompt']
check(
    'TC31 Toàn quyền: lời nhắc của trưởng nhóm liệt kê lệnh quản trị và trần (không có ngắt việc khi chưa cho)',
    '## Toàn quyền' in leader_prompt
    and '"op": "open_job"' in leader_prompt
    and '"op": "add_member"' in leader_prompt
    and '"op": "interrupt"' not in leader_prompt
    and 'lượt mỗi việc: Không giới hạn' in leader_prompt,
    leader_prompt[-1500:],
)
authority_row = teams.active_authority(team['team_id'])
check(
    'TC31 chủ bật: ghi team_authority gắn đúng trưởng nhóm, có sự kiện',
    authority_row
    and authority_row['leader_key'] == 'ag_lan'
    and authority_row['granted_by'] == 'owner'
    and any(e['kind'] == 'authority_granted' for e in teams.events(team['team_id'])),
    authority_row,
)
engines.say(
    'ag_lan',
    'leader_reply',
    'Thêm Hoa, tạo người viết, ưu tiên việc.'
    + team_directive(op='add_member', slug='hoa')
    + team_directive(
        op='create_agent', name='Viet Bai', role='Người viết', prompt='Bạn viết bài ngắn.'
    ),
)
owner_says(runner, team, 'Sắp xếp nhóm giúp', 'c2')
check(
    'TC31 Toàn quyền: trưởng nhóm thêm thành viên có sẵn',
    teams.is_active_member(team['team_id'], 'ag_hoa'),
)
created_calls = [c for c in host.calls if c[0] == 'create']
check(
    'TC31 Toàn quyền: trưởng nhóm tạo agent mới, agent vào nhóm và do nhóm quản lý',
    created_calls
    and teams.is_active_member(team['team_id'], host.keys[created_calls[0][1]])
    and teams.member(team['team_id'], host.keys[created_calls[0][1]])['managed_by_team'] == 1,
    host.calls,
)
matching_events = [e for e in teams.events(team['team_id']) if e['by'] == 'leader:ag_lan']
check(
    'TC31 mọi thao tác quản trị có sự kiện by=leader:<key>',
    {e['kind'] for e in matching_events} >= {'member_added', 'agent_created'},
    [e['kind'] for e in matching_events],
)
check(
    'TC31 thao tác quản trị hiện trong nhóm (tin hệ thống)',
    any(
        last_message['author_kind'] == 'system' and 'Hoa' in last_message['content']
        for last_message in team_messages(chats, team)
    ),
    [last_message['content'] for last_message in team_messages(chats, team)],
)
runner.submit(team['team_id'], 'Việc A', as_job=True, client_msg_id='ja')
job_b = runner.submit(team['team_id'], 'Việc B', as_job=True, client_msg_id='jb')['task_id']
engines.say(
    'ag_lan',
    'leader_reply',
    'Ưu tiên B.' + team_directive(op='reprioritize', task_id=job_b, on=True),
)
owner_says(runner, team, 'B gấp hơn', 'c3')
queue = tasks.team_queue(team['team_id'])
check(
    'TC31 Toàn quyền: trưởng nhóm đổi thứ tự việc chờ (CAS như chủ)',
    [task['id'] for task in queue['waiting']][0] == job_b,
    [task['title'] for task in queue['waiting']],
)
engines.say(
    'ag_lan',
    'leader_reply',
    'Mở việc.' + team_directive(op='open_job', title='Viết thông cáo', brief='Ngắn gọn'),
)
owner_says(runner, team, 'Có việc gì cần làm?', 'c4')
check(
    'TC31 Toàn quyền: trưởng nhóm mở việc không cần chủ bấm',
    any(task['title'] == 'Viết thông cáo' for task in tasks.team_queue(team['team_id'])['waiting']),
)
engines.say(
    'ag_lan',
    'leader_reply',
    'Mở lại.' + team_directive(op='open_job', title='Viết thông cáo', brief='Ngắn gọn'),
)
owner_says(runner, team, 'Còn gì?', 'c5')
check(
    'TC31 mở việc trùng trong lượt khác vẫn là việc khác (khoá theo lượt), không trùng trong cùng lượt',
    len(
        [
            task
            for task in tasks.team_queue(team['team_id'])['waiting']
            if task['title'] == 'Viết thông cáo'
        ]
    )
    == 2,
)

# TC32: "unlimited" is stored as null plus a flag; server and provider limits stay visible.
caps = runner.effective_caps(team['team_id'], provider='aux')
check(
    'TC32 Không giới hạn lưu null + cờ, không phải số lớn',
    caps['task_turns'] is None
    and teams.active_authority(team['team_id'])['grant']['caps']['task_turns']
    == {'unlimited': True},
    caps,
)
check(
    'TC32 trần trần là số thì trưởng nhóm chưa đặt vẫn theo mặc định', caps['task_steps'] == 8, caps
)
check(
    'TC32 trần tối đa daily_turns trong hộp cấp quyền không áp (17/11/2026: không còn trần ngày)',
    caps['daily_turns'] is None
    and 'daily_turns' not in teams.active_authority(team['team_id'])['grant']['ceilings'],
    caps,
)
check(
    'TC32 provider không được tích (D6): Không giới hạn lượt model không áp, dùng mặc định',
    runner.effective_caps(team['team_id'], provider='anthropic-api')['task_turns'] == 12,
)
authority = runner.authority_view(team['team_id'])
check(
    'TC32 hộp cấp quyền luôn hiện các trần không bỏ được',
    {'server_call_ceiling', 'provider_quota', 'account', 'technical'}
    <= set(authority['fixed_limits']),
    authority,
)
engines.say(
    'ag_lan',
    'leader_reply',
    'Nâng trần.'
    + team_directive(op='set_cap', cap='task_turns', value=30)
    + team_directive(op='set_cap', cap='daily_turns', value=150)
    + team_directive(op='set_cap', cap='task_steps', value=50)
    + team_directive(op='set_cap', cap='help_depth', unlimited=True),
)
owner_says(runner, team, 'Đặt trần', 'c6')
caps = runner.effective_caps(team['team_id'], provider='aux')
check('TC32 trưởng nhóm đặt trần trong trần trần', caps['task_turns'] == 30, caps)
check(
    'TC32 trưởng nhóm không đặt được trần ngày (đã bỏ), vẫn không giới hạn',
    caps['daily_turns'] is None,
    caps,
)
check(
    'TC32 vượt trần trần bị từ chối (task_steps 50 > 20), Không giới hạn ngoài trần trần bị từ chối',
    caps['task_steps'] == 8 and caps['help_depth'] == 2,
    caps,
)
reservations = [
    teams.reserve_turn(
        team['team_id'], 't_x', None, 'ag_lan', 'work', daily_cap=None, day_start=0, task_cap=None
    )
    for _ in range(15)
]
check('TC32 trần None = không có trần khi giữ chỗ (15 lượt > 12 mặc định)', len(reservations) == 15)

# TC33: agents the team does not manage are off limits; editing a managed one tells its other teams.
other_team_id = team_store.new_team_id()
other_session_id = chats.create_session(brain='B', channel=f'team:{other_team_id}')
teams.create_team(team['brain_id'], 'Nhóm khác', '', other_session_id, team_id=other_team_id)
new_slug = created_calls[0][1]
teams.add_member(other_team_id, host.keys[new_slug], new_slug)
teams.add_member(other_team_id, 'ag_minh', 'minh')
engines.say(
    'ag_lan',
    'leader_reply',
    'Sửa.'
    + team_directive(op='edit_agent', agent='minh', prompt='Minh mới')
    + team_directive(op='set_resonance', agent='minh', on=True)
    + team_directive(op='edit_agent', agent=new_slug, prompt='Viết thật ngắn'),
)
owner_says(runner, team, 'Chỉnh trợ lý', 'c7')
check(
    'TC33 agent không do nhóm quản lý: không sửa được lời nhắc hay Cộng hưởng (D5)',
    host.agents['minh']['prompt'] == 'Minh' and 'minh' not in host.resonance,
)
check(
    'TC33 agent do nhóm quản lý: sửa được lời nhắc',
    host.agents[new_slug]['prompt'] == 'Viết thật ngắn',
)
latest = team_messages(chats, team)
check(
    'TC33 sửa agent đang ở nhóm khác: tin báo liệt kê nhóm bị ảnh hưởng',
    any(
        last_message['author_kind'] == 'system' and 'Nhóm khác' in last_message['content']
        for last_message in latest
    ),
    [last_message['content'] for last_message in latest][-4:],
)
runner.set_managed(team['team_id'], 'ag_minh', True, by='owner')
try:
    runner.set_managed(other_team_id, 'ag_minh', True, by='owner')
    second_manager_ok = True
except team_store.TeamError:
    second_manager_ok = False
check(
    'TC33 chủ giao agent cho nhóm quản lý; mỗi agent tối đa một nhóm quản lý',
    not second_manager_ok and teams.member(team['team_id'], 'ag_minh')['managed_by_team'] == 1,
)

# TC34: the owner revokes authority while a turn is in flight.
runner, teams, tasks, chats, engines, host, team = build_world('tc34')
runner.grant_authority(team['team_id'], FULL_GRANT, by='owner')


async def revoke_mid_turn(req):
    runner.revoke_authority(team['team_id'], by='owner', reason='chủ thu hồi')
    return 'Nội dung vẫn đúng.' + team_directive(op='add_member', slug='hoa')


engines.say('ag_lan', 'leader_reply', revoke_mid_turn)
owner_says(runner, team, 'Thêm người', 'r1')
last_message = team_messages(chats, team)[-1]
check(
    'TC34 thu hồi giữa lượt: lệnh quản trị sau mốc thu hồi bị từ chối',
    not teams.is_active_member(team['team_id'], 'ag_hoa'),
)
check(
    'TC34 nội dung vẫn đăng như ở Quyền giới hạn',
    last_message['content'].startswith('Nội dung vẫn đúng') and last_message['meta']['applied'],
)
check(
    'TC34 trần về mức giới hạn',
    runner.effective_caps(team['team_id'], provider='aux')['task_turns'] == 12,
)
runner.grant_authority(team['team_id'], FULL_GRANT, by='owner')
job_id = runner.submit(
    team['team_id'], 'Việc dài', mentions=['ag_minh'], as_job=True, client_msg_id='long'
)['task_id']
tasks.claim_team_next(team['team_id'], 'w')
for _ in range(13):
    turn_id = teams.reserve_turn(team['team_id'], job_id, None, 'ag_minh', 'work')
    teams.mark_engine(turn_id, 'aux', 'm')
    teams.settle_turn(turn_id, 'ok')
tasks.team_requeue(job_id)
runner.revoke_authority(team['team_id'], by='owner', reason='chủ thu hồi')
run_sync(runner.dispatch_once())
task = tasks.get_task(job_id)
check(
    'TC34 việc đang chạy vượt trần mới vào cap_reached, chờ chủ',
    task['status'] == 'team_blocked' and task['block_kind'] == 'cap_reached',
    task,
)
runner.grant_authority(team['team_id'], FULL_GRANT, by='owner')
teams.set_leader(team['team_id'], 'ag_minh')
check(
    'TC34 đổi trưởng nhóm: Toàn quyền không chuyển theo (M11)',
    teams.active_authority(team['team_id']) is None
    and any(e['kind'] == 'authority_revoked' for e in teams.events(team['team_id'])),
)

# TC35: without the interrupt right, a running job cannot be stopped by the leader.
runner, teams, tasks, chats, engines, host, team = build_world('tc35')
runner.grant_authority(team['team_id'], FULL_GRANT, by='owner')
job_id = runner.submit(
    team['team_id'], 'Việc', mentions=['ag_minh'], as_job=True, client_msg_id='j'
)['task_id']
tasks.claim_team_next(team['team_id'], 'w')
engines.say(
    'ag_lan',
    'leader_reply',
    'Ngắt.' + team_directive(op='interrupt', task_id=job_id, reason='đổi hướng'),
)
owner_says(runner, team, 'Dừng việc kia', 'i1')
check(
    'TC35 không có quyền ngắt: việc đang chạy vẫn chạy',
    tasks.get_task(job_id)['status'] == 'team_running',
)
grant = dict(FULL_GRANT, can_interrupt=True)
runner.grant_authority(team['team_id'], grant, by='owner')
engines.say(
    'ag_lan',
    'leader_reply',
    'Ngắt.' + team_directive(op='interrupt', task_id=job_id, reason='đổi hướng'),
)
owner_says(runner, team, 'Dừng việc kia', 'i2')
matching_events = [e for e in teams.events(team['team_id']) if e['kind'] == 'job_interrupted']
check(
    'TC35 có quyền ngắt: việc bị huỷ, lý do ghi vào sự kiện và hiện trong nhóm',
    tasks.get_task(job_id)['status'] == 'cancelled'
    and matching_events
    and matching_events[0]['after']['reason'] == 'đổi hướng'
    and any(
        last_message['author_kind'] == 'system' and 'đổi hướng' in last_message['content']
        for last_message in team_messages(chats, team)
    ),
)

# TC36: with every cap unlimited, a loop that makes no progress is paused and reported.
runner, teams, tasks, chats, engines, host, team = build_world('tc36')
inbox = []
runner._notify_fn = lambda team_id, text: inbox.append(text)
EVERY_CAP_UNLIMITED = {
    'task_turns': {'unlimited': True},
    'task_steps': {'unlimited': True},
    'help_depth': {'unlimited': True},
    'daily_turns': {'unlimited': True},
}
grant = dict(FULL_GRANT, caps=dict(EVERY_CAP_UNLIMITED), ceilings=dict(EVERY_CAP_UNLIMITED))
runner.grant_authority(team['team_id'], grant, by='owner')
for cap_name in ('task_turns', 'task_steps', 'help_depth', 'daily_turns'):
    runner._apply_admin(
        team['team_id'], 'ag_lan', {'op': 'set_cap', 'cap': cap_name, 'unlimited': True}, [], 'test'
    )
check(
    'TC36 mọi trần lượt đều Không giới hạn',
    all(
        limit is None
        for cap_name, limit in runner.effective_caps(team['team_id'], provider='aux').items()
        if cap_name in ('task_turns', 'task_steps', 'help_depth', 'daily_turns')
    ),
)
repeated_answer = 'Vẫn kết quả cũ' + team_directive(
    op='request_help', agent='ag_lan', question='giúp'
)
engines.say('ag_minh', 'work', repeated_answer, repeated_answer)
engines.say('ag_lan', 'help', 'Đây')
job_id = runner.submit(
    team['team_id'], 'Việc lặp', mentions=['ag_minh'], as_job=True, client_msg_id='loop'
)['task_id']
run_sync(runner.dispatch_once())
task = tasks.get_task(job_id)
check(
    'TC36 không tiến triển ở Không giới hạn: việc tạm dừng (chặn no_progress) và báo, không chạy tiếp âm thầm',
    task['status'] == 'team_blocked' and task['block_kind'] == 'no_progress' and inbox,
    (task['status'], task['block_kind'], inbox),
)
check(
    'TC36 số lượt có hạn dù Không giới hạn',
    len(teams.turns(team['team_id'])) <= 4,
    len(teams.turns(team['team_id'])),
)

# Review of T3.
# #1: removing a member drops its managed flag, re-adding does not bring it back, and another team
# may then take over management.
runner, teams, tasks, chats, engines, host, team = build_world('rv1')
team_b_id = team_store.new_team_id()
teams.create_team(
    team['brain_id'],
    'B',
    '',
    chats.create_session(brain='B', channel=f'team:{team_b_id}'),
    team_id=team_b_id,
)
runner.set_managed(team['team_id'], 'ag_minh', True)
teams.remove_member(team['team_id'], 'ag_minh')
teams.add_member(team_b_id, 'ag_minh', 'minh')
try:
    runner.set_managed(team_b_id, 'ag_minh', True)
    handover_ok = True
except team_store.TeamError:
    handover_ok = False
check('review #1: bỏ khỏi nhóm A thì nhóm B giao quản lý được', handover_ok)
teams.add_member(team['team_id'], 'ag_minh', 'minh')
check(
    'review #1: thêm lại vào A không tự sống lại cờ quản lý',
    teams.member(team['team_id'], 'ag_minh')['managed_by_team'] == 0,
)

# #2: the provider of a turn is whatever engine_for really returns, never guessed separately.
runner, teams, tasks, chats, engines, host, team = build_world('rv2')
provider_by_agent = {'ag_lan': 'anthropic-cli'}
base_engine_for = engines.engine_for
engines.engine_for = lambda team, key, role: (provider_by_agent.get(key, 'aux'),) + tuple(
    base_engine_for(team, key, role)[1:]
)
runner.engine_for = engines.engine_for
runner.grant_authority(
    team['team_id'],
    dict(
        FULL_GRANT,
        caps={'task_turns': {'unlimited': True}},
        ceilings={'task_turns': {'unlimited': True}},
        providers_unlimited=['aux'],
    ),
)
check(
    'review #2: agent chạy anthropic-cli (theo engine) không được Không giới hạn khi chủ chỉ tích aux',
    runner._caps(teams.get(team['team_id']), 'ag_lan')['task_turns'] == 12
    and runner._caps(teams.get(team['team_id']), 'ag_minh')['task_turns'] is None,
)

# #3: since 17/11/2026 there is no daily turn cap. A 1 sent by an old page is not stored and the
# owner's second message still gets a reply, with no full authority or ticked provider needed.
runner, teams, tasks, chats, engines, host, team = build_world('rv3')
plain_engine_for = engines.engine_for
runner.engine_for = lambda team, key, role: ('anthropic-cli',) + tuple(
    plain_engine_for(team, key, role)[1:]
)
teams.set_caps(team['team_id'], {'daily_turns': 1})
check(
    'review #3: set_caps nhận daily_turns nhưng trần ngày vẫn không giới hạn',
    teams.get(team['team_id'])['caps']['daily_turns'] is None,
)
owner_says(runner, team, 'Một', 'd1')
submitted = runner.submit(team['team_id'], 'Hai', client_msg_id='d2')
check(
    'review #3: không còn trần ngày chặn tin của chủ',
    submitted['replies'] == ['ag_lan'] and 'daily_cap' not in submitted['notes'],
    submitted,
)

# #4: a job the leader opens does not point at a bogus source message.
runner, teams, tasks, chats, engines, host, team = build_world('rv4')
runner.grant_authority(team['team_id'], FULL_GRANT)
engines.say(
    'ag_lan',
    'leader_reply',
    'Mở.' + team_directive(op='open_job', title='Việc mở', brief='x', agent='minh'),
)
owner_says(runner, team, 'Mở việc đi', 'o1')
opened_job = [
    task for task in tasks.team_queue(team['team_id'])['waiting'] if task['title'] == 'Việc mở'
][0]
check(
    'review #4: nguồn của việc trưởng nhóm mở không thành số tin giả',
    runner._source_id(opened_job) == [],
    opened_job['source_ref'],
)

# #7: the owner may set a fixed cap with no ceiling, and the leader then cannot change it.
runner, teams, tasks, chats, engines, host, team = build_world('rv7')
runner.grant_authority(team['team_id'], dict(FULL_GRANT, caps={'task_steps': 4}, ceilings={}))
check(
    'review #7: chủ đặt trần không kèm trần tối đa',
    runner.effective_caps(team['team_id'])['task_steps'] == 4,
)
admin_notes = []
with runner.accept_lock:
    runner._apply_admin(
        team['team_id'],
        'ag_lan',
        {'op': 'set_cap', 'cap': 'task_steps', 'value': 6},
        admin_notes,
        'x',
    )
check(
    'review #7: trưởng nhóm không đổi được trần không có trần tối đa',
    runner.effective_caps(team['team_id'])['task_steps'] == 4 and admin_notes,
    admin_notes,
)

# #8: at most 10 admin commands are applied per turn.
runner, teams, tasks, chats, engines, host, team = build_world('rv8')
runner.grant_authority(team['team_id'], FULL_GRANT)
engines.say(
    'ag_lan',
    'leader_reply',
    'Nhiều.' + ''.join(team_directive(op='open_job', title=f'V{i}', brief='x') for i in range(14)),
)
owner_says(runner, team, 'Nhiều việc', 'm1')
check(
    'review #8: tối đa 10 lệnh quản trị mỗi lượt, phần thừa có ghi chú',
    len(tasks.team_queue(team['team_id'])['waiting']) == 10
    and any('10 lệnh' in n for n in team_messages(chats, team)[-1]['meta']['notes']),
    len(tasks.team_queue(team['team_id'])['waiting']),
)

print(f"\n{'FAIL' if failures else 'PASS'} - test_team_authority: {len(failures)} lỗi")
raise SystemExit(1 if failures else 0)
