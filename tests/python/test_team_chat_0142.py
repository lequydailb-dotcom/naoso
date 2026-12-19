"""The team chat must never go silent (incident notes team-chat-0142).

Two root causes:
1. Team turns built their engine through the Cộng hưởng contract (`_resonance_engine`), which
   uses the background model and accepts only Claude or an API engine. A machine whose
   background model was Codex had every turn refused before any model was called.
2. `run_replies` threw failed outcomes away, so not a single line showed up in the chat.

Covered here: the interactive contract (`team_engine`) takes the member's own model first and
the main model second; Codex runs text-only behind `read-only` even when the machine turned the
sandbox off; each reply's outcome is stored durably (queued, answering, done, error with a
reason); Retry never duplicates a message, a turn or a result; a restart leaves nothing spinning.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-0142-')
TEMP = Path(tempfile.mkdtemp(prefix='naota-team-0142-w-'))

import aux_engine  # noqa: E402
import main  # noqa: E402
import sessions  # noqa: E402
import task_store  # noqa: E402
import team_engine  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{detail}")
    if not cond:
        failures.append(name)


def run_sync(coro):
    return asyncio.run(coro)


# Part 1: picking the model. The member's own comes first, then the main one; never the
# background model.

ALWAYS_READY = lambda spec: (True, '')  # noqa: E731
resolve_model = main._agent_model_provider
MAIN_MODEL = {'provider': 'anthropic-cli', 'model': 'opus'}

spec = team_engine.choose_spec('gpt-5.5', 'openai-oauth', MAIN_MODEL, resolve_model, ALWAYS_READY)
check(
    'model riêng của trợ lý (Codex) được dùng',
    spec['provider'] == 'openai-oauth'
    and spec['model'] == 'gpt-5.5'
    and spec['source'] == 'agent'
    and not spec['note'],
    spec,
)
spec = team_engine.choose_spec('', '', MAIN_MODEL, resolve_model, ALWAYS_READY)
check(
    'trợ lý không đặt model: theo model chính',
    spec['provider'] == 'anthropic-cli' and spec['source'] == 'main',
    spec,
)
spec = team_engine.choose_spec(
    'deepseek-chat',
    'deepseek',
    MAIN_MODEL,
    resolve_model,
    lambda retry: (False, 'Chưa có API key') if retry['provider'] == 'deepseek' else (True, ''),
)
check(
    'model riêng chưa cấu hình được: theo model chính, kèm ghi chú vì sao',
    spec['provider'] == 'anthropic-cli'
    and spec['source'] == 'main'
    and 'Chưa có API key' in spec['note'],
    spec,
)

# Background model Codex, main model Claude: team turns follow the main model and the Cộng hưởng
# contract never gets a say.
SETTINGS = {
    'model': {
        'main': {'provider': 'anthropic-cli', 'model': 'sonnet'},
        'auxiliary': {'provider': 'openai-oauth', 'model': 'gpt-5.5'},
    }
}
AGENT_INFO = {
    'agent-one': {
        'slug': 'one',
        'name': 'One',
        'system': 'You are One.',
        'model': '',
        'model_provider': '',
    },
    'agent-two': {
        'slug': 'two',
        'name': 'Two',
        'system': 'You are Two.',
        'model': '',
        'model_provider': '',
    },
    'agent-dup': {
        'slug': 'one-2',
        'name': 'One',
        'system': 'You are One too.',
        'model': 'gpt-5.5',
        'model_provider': 'openai-oauth',
    },
}


def agent_identity(root, key):
    return AGENT_INFO.get(key)


with (
    patch.object(main.cfgmod, 'read_settings', return_value=SETTINGS),
    patch.object(main, '_team_agent_info', side_effect=agent_identity),
    patch.object(
        main,
        '_resonance_engine',
        side_effect=AssertionError('không được đi qua hợp đồng Cộng hưởng'),
    ),
    patch.object(aux_engine, 'availability', return_value=(True, '')),
):
    provider, model, engine_fn = main._team_engine_for(
        {'brain_id': 'b', 'team_id': 'tm_x'}, 'agent-one', 'leader_reply'
    )
    check(
        'model việc nền là Codex: lượt nhóm KHÔNG dùng model việc nền, chạy model chính',
        provider == 'anthropic-cli' and model == 'sonnet',
        (provider, model),
    )
    provider, model, engine_fn = main._team_engine_for(
        {'brain_id': 'b', 'team_id': 'tm_x'}, 'agent-dup', 'leader_reply'
    )
    check(
        'trợ lý có model Codex riêng: lượt nhóm chạy Codex của trợ lý',
        provider == 'openai-oauth' and model == 'gpt-5.5',
        (provider, model),
    )

# Part 2: building a text-only engine for each provider.


class SandboxBase:
    def __init__(self):
        self.allowed_tools = ['naota_reply_policy_khong_cong_cu']
        self.system_prompt = 'SYS'
        self.cwd = str(TEMP / 'team_cwd')
        self.model = None


engine = team_engine.build(
    {'provider': 'anthropic-cli', 'model': 'haiku'}, SandboxBase(), 'team-x', {}
)
check(
    'Claude: dùng engine hộp cát có cổng chặn công cụ, đúng model',
    engine.allowed_tools and engine.model == 'haiku',
)
bare = SandboxBase()
bare.allowed_tools = []
try:
    team_engine.build({'provider': 'anthropic-cli', 'model': ''}, bare, 'team-x', {})
    check('Claude không có cổng chặn công cụ: từ chối', False)
except team_engine.TeamEngineUnavailable:
    check('Claude không có cổng chặn công cụ: từ chối', True)

saved_sandbox = os.environ.get('NAOTA_CODEX_SANDBOX')
os.environ['NAOTA_CODEX_SANDBOX'] = 'off'
try:
    with patch.object(aux_engine, 'availability', return_value=(True, '')):
        codex = team_engine.build(
            {'provider': 'openai-oauth', 'model': 'gpt-5.5'}, SandboxBase(), 'team-x', {}
        )
    codex_args = codex._build_args()
finally:
    if saved_sandbox is None:
        os.environ.pop('NAOTA_CODEX_SANDBOX', None)
    else:
        os.environ['NAOTA_CODEX_SANDBOX'] = saved_sandbox
check(
    'Codex: luôn --sandbox read-only, kể cả khi máy đặt NAOTA_CODEX_SANDBOX=off',
    '--sandbox' in codex_args
    and codex_args[codex_args.index('--sandbox') + 1] == 'read-only'
    and '--dangerously-bypass-approvals-and-sandbox' not in codex_args,
    codex_args,
)
check(
    'Codex: không profile (hub), MCP rỗng, tắt web search và công cụ native',
    '-p' not in codex_args
    and 'mcp_servers={}' in codex_args
    and 'web_search="disabled"' in codex_args
    and all(
        f'features.{feature}=false' in codex_args
        for feature in (
            'shell_tool',
            'unified_exec',
            'view_image',
            'multi_agent',
            'image_generation',
            'computer_use',
            'browser_use',
        )
    ),
    codex_args,
)
check(
    'Codex: lời nhắc của trợ lý đi kèm, model của trợ lý',
    codex.instructions == 'SYS' and codex.model == 'gpt-5.5',
)

with patch.object(aux_engine, 'availability', return_value=(True, '')):
    api_engine = team_engine.build(
        {'provider': 'openrouter', 'model': 'x/y'}, SandboxBase(), 'team-x', {}
    )
check(
    'engine API: no_tools, mức suggest, không vault',
    api_engine.no_tools is True
    and api_engine.naota_mode == 'suggest'
    and api_engine.vault_root is None,
)
for provider in ('grok-cli', 'antigravity-cli'):
    try:
        with patch.object(aux_engine, 'availability', return_value=(True, '')):
            team_engine.build({'provider': provider, 'model': ''}, SandboxBase(), 'team-x', {})
        check(f'{provider}: chưa có cơ chế chỉ chữ, báo rõ thay vì chạy', False)
    except team_engine.TeamEngineUnavailable as err:
        check(
            f'{provider}: chưa có cơ chế chỉ chữ, báo rõ thay vì chạy',
            provider in err.reason and 'Cộng sự' in err.reason,
        )
try:
    with patch.object(aux_engine, 'availability', return_value=(False, 'Chưa cài Codex CLI')):
        team_engine.build({'provider': 'openai-oauth', 'model': ''}, SandboxBase(), 'team-x', {})
    check('provider chưa sẵn sàng: lý do đi ra ngoài', False)
except team_engine.TeamEngineUnavailable as err:
    check('provider chưa sẵn sàng: lý do đi ra ngoài', 'Chưa cài Codex CLI' in err.reason)

# Part 3: reply outcomes show in the chat, survive a reload, and Retry never doubles anything.

world_counter = [0]


def build_world(label, engine_for, members=('agent-one', 'agent-two', 'agent-dup')):
    """One team whose first member leads; every event the runner publishes lands in a list."""
    world_counter[0] += 1
    folder = TEMP / f'{world_counter[0]:02d}-{label}'
    (folder / 'agents').mkdir(parents=True)
    chats = sessions.SessionStore(db_path=folder / 'chat.db')
    tasks = task_store.TaskStore(folder / 'kanban.sqlite3')
    teams = team_store.TeamStore(folder / 'team.sqlite3')
    team_id = team_store.new_team_id()
    session_id = chats.create_session(brain=str(folder), channel=f'team:{team_id}')
    teams.create_team(str(folder), label, '', session_id, team_id=team_id)
    for agent_key in members:
        teams.add_member(team_id, agent_key, AGENT_INFO[agent_key]['slug'])
    teams.set_leader(team_id, members[0])
    events = []
    runner = TR.TeamRunner(
        teams=teams,
        tasks=tasks,
        sessions=chats,
        engine_for=engine_for,
        agent_info=agent_identity,
        publish=events.append,
    )
    return runner, teams, tasks, chats, teams.get(team_id), events


class ScriptedReplies:
    """A stand-in engine_for. Each turn of an agent consumes the next word of its plan:
    "ok" answers, "unavailable" fails while building the engine, "error" fails after the call.
    """

    def __init__(self, plan):
        self.plan = {agent_key: list(steps) for agent_key, steps in plan.items()}
        self.calls = []

    def __call__(self, team, key, role):
        async def answer_turn(req):
            pending = self.plan.get(key)
            behaviour = pending.pop(0) if pending else 'ok'
            if behaviour == 'unavailable':
                raise TR.EngineUnavailable(
                    'engine openai-oauth chưa sẵn sàng (kiểm tra trang Models)'
                )
            await req['engine_started']()
            self.calls.append((key, role))
            if behaviour == 'error':
                raise TR.EngineOutcomeError('final_error', 'rate limit')
            return {'text': f'{key} trả lời'}

        answer_turn.marks_engine = True
        return 'openai-oauth', 'gpt-5.5', answer_turn


def reply_rows(teams, team, mid):
    return {row['agent_key']: row for row in teams.replies_of(team['team_id'], mid)}


def agent_messages(chats, team):
    return [
        m
        for m in chats.get_team_messages_page(team['session_id'], limit=200)['messages']
        if m['author_kind'] == 'agent'
    ]


# A plain message: exactly one turn, taken by the coordinator.
engine = ScriptedReplies({})
runner, teams, tasks, chats, team, events_seen = build_world('plain', engine)
submitted = runner.submit(team['team_id'], 'Chào cả nhóm', client_msg_id='p1')
check('tin thường gọi đúng một người điều phối', submitted['replies'] == ['agent-one'], submitted)
check(
    "lượt trả lời ghi 'queued' ngay khi gửi (tải lại vẫn thấy đang chờ)",
    reply_rows(teams, team, submitted['message_id'])['agent-one']['status'] == 'queued',
)
run_sync(runner.run_replies(submitted))
reply_state = reply_rows(teams, team, submitted['message_id'])['agent-one']
check(
    'xong: status done, trỏ đúng tin trả lời, ghi engine thật',
    reply_state['status'] == 'done'
    and reply_state['result_msg_id']
    and reply_state['engine'] == 'openai-oauth'
    and reply_state['model'] == 'gpt-5.5',
    reply_state,
)
pushes = [e for e in events_seen if e.get('type') == 'team_replies']
check(
    'đẩy trạng thái qua WS: chờ, đang trả lời, xong',
    [row['replies'][0]['status'] for row in pushes][:1] == ['queued']
    and any(
        row['replies'][0]['status'] == 'running' and row['replies'][0]['reason'] == 'answering'
        for row in pushes
    )
    and pushes[-1]['replies'][0]['status'] == 'done',
    [row['replies'][0]['status'] for row in pushes],
)

# Two members share a display name: the @ goes to the agent_key that was picked.
engine = ScriptedReplies({})
runner, teams, tasks, chats, team, events_seen = build_world('dup', engine)
submitted = runner.submit(team['team_id'], '@One ơi', mentions=['agent-dup'], client_msg_id='d1')
run_sync(runner.run_replies(submitted))
check(
    '@ trùng tên: chỉ đúng agent_key được @ trả lời',
    submitted['replies'] == ['agent-dup']
    and [m['author_ref'] for m in agent_messages(chats, team)] == ['agent-dup']
    and engine.calls == [('agent-dup', 'member_reply')],
)

# An engine that cannot be built (the old Codex case) and an engine that fails both surface with
# a reason, and the turn after them still runs.
engine = ScriptedReplies({'agent-one': ['unavailable'], 'agent-two': ['error']})
runner, teams, tasks, chats, team, events_seen = build_world('errors', engine)
submitted = runner.submit(
    team['team_id'],
    'Hai bạn ơi',
    mentions=['agent-one', 'agent-two', 'agent-dup'],
    client_msg_id='e1',
)
results = run_sync(runner.run_replies(submitted))
reply_state = reply_rows(teams, team, submitted['message_id'])
check(
    'lỗi dựng engine: error, lý do engine_unavailable, chi tiết đi kèm',
    reply_state['agent-one']['status'] == 'error'
    and reply_state['agent-one']['reason'] == 'engine_unavailable'
    and 'chưa sẵn sàng' in reply_state['agent-one']['detail'],
    reply_state['agent-one'],
)
check(
    'lỗi engine sau khi gọi model: error, lý do engine',
    reply_state['agent-two']['status'] == 'error'
    and reply_state['agent-two']['reason'] == 'engine'
    and 'rate limit' in reply_state['agent-two']['detail'],
    reply_state['agent-two'],
)
check(
    'một lượt lỗi không làm mất lượt sau',
    reply_state['agent-dup']['status'] == 'done' and len(results) == 3,
)
turns_before = len(teams.turns(team['team_id']))
owner_before = [
    m
    for m in chats.get_team_messages_page(team['session_id'], limit=200)['messages']
    if m['author_kind'] == 'owner'
]

# Retry makes one new turn without a new owner message; clicking twice does nothing extra.
first_retry = runner.retry_reply(team['team_id'], submitted['message_id'], 'agent-one')
second_retry = runner.retry_reply(team['team_id'], submitted['message_id'], 'agent-one')
check(
    'Thử lại: lần bấm thứ hai khi lượt đang chờ không tạo lượt nào',
    first_retry is not None and second_retry is None,
)
run_sync(runner.run_replies(first_retry))
reply_state = reply_rows(teams, team, submitted['message_id'])
owner_after = [
    m
    for m in chats.get_team_messages_page(team['session_id'], limit=200)['messages']
    if m['author_kind'] == 'owner'
]
check(
    'Thử lại xong: done, attempt=2, đúng một tin trả lời mới, không thêm tin của chủ',
    reply_state['agent-one']['status'] == 'done'
    and reply_state['agent-one']['attempt'] == 2
    and [m['author_ref'] for m in agent_messages(chats, team)].count('agent-one') == 1
    and len(owner_after) == len(owner_before) == 1,
    reply_state['agent-one'],
)
check('Thử lại chỉ thêm đúng một lượt model', len(teams.turns(team['team_id'])) == turns_before + 1)
check(
    'lượt đã xong không Thử lại được',
    runner.retry_reply(team['team_id'], submitted['message_id'], 'agent-one') is None
    and runner.retry_reply(team['team_id'], submitted['message_id'], 'agent-dup') is None,
)
run_sync(runner.run_replies(dict(submitted)))
check(
    'chạy lại cùng tin (gửi lại sau rớt mạng) không thêm lượt hay kết quả',
    len(teams.turns(team['team_id'])) == turns_before + 1 and len(agent_messages(chats, team)) == 2,
)
# Posting again with the same client_msg_id stores nothing and starts no turn.
resent = runner.submit(team['team_id'], 'Hai bạn ơi', mentions=['agent-one'], client_msg_id='e1')
check(
    'gửi lại cùng client_msg_id: trả tin cũ, không có lượt',
    resent['created'] is False and resent['replies'] == [],
)

# A paused team does not stay quiet: the turn records an error with its reason.
engine = ScriptedReplies({})
runner, teams, tasks, chats, team, events_seen = build_world('paused', engine)
teams.update(team['team_id'], status='paused')
submitted = runner.submit(team['team_id'], 'Có ai không', client_msg_id='z1')
reply_state = reply_rows(teams, team, submitted['message_id'])
check(
    'nhóm tạm dừng: lượt ghi lỗi team_paused, không chạy model',
    reply_state['agent-one']['status'] == 'error'
    and reply_state['agent-one']['reason'] == 'team_paused'
    and engine.calls == [],
    reply_state,
)

# A restart mid-turn turns queued and running replies into a `restart` error that can be retried.
engine = ScriptedReplies({})
runner, teams, tasks, chats, team, events_seen = build_world('restart', engine)
submitted = runner.submit(
    team['team_id'], 'Chào', mentions=['agent-one', 'agent-two'], client_msg_id='r1'
)
teams.claim_reply(team['team_id'], submitted['message_id'], 'agent-one')
fresh_runner = TR.TeamRunner(
    teams=teams, tasks=tasks, sessions=chats, engine_for=engine, agent_info=agent_identity
)
fresh_runner.recover()
reply_state = reply_rows(teams, team, submitted['message_id'])
check(
    "restart: đang chờ và đang trả lời đều thành lỗi 'restart'",
    all(
        reply_state[agent_key]['status'] == 'error'
        and reply_state[agent_key]['reason'] == 'restart'
        for agent_key in ('agent-one', 'agent-two')
    ),
    reply_state,
)
retry = fresh_runner.retry_reply(team['team_id'], submitted['message_id'], 'agent-two')
run_sync(fresh_runner.run_replies(retry))
check(
    'restart rồi Thử lại: chạy đúng một lượt',
    reply_rows(teams, team, submitted['message_id'])['agent-two']['status'] == 'done'
    and engine.calls == [('agent-two', 'member_reply')],
)

# The message page carries the outcomes too, read straight from the store as the route does.
by_message = teams.replies_for(team['team_id'], [submitted['message_id']])
check(
    'replies_for trả kết cục theo tin',
    [row['agent_key'] for row in by_message[submitted['message_id']]] == ['agent-one', 'agent-two'],
)

# A blocked background job posts a system line in the chat, not only in the inbox.
engine = ScriptedReplies({'agent-one': ['error']})
runner, teams, tasks, chats, team, events_seen = build_world('job', engine)
job_id = runner.submit(
    team['team_id'], 'Viết tóm tắt', mentions=['agent-one'], as_job=True, client_msg_id='j1'
)['task_id']
run_sync(runner.dispatch_once())
system_notes = [
    m
    for m in chats.get_team_messages_page(team['session_id'], limit=200)['messages']
    if m['author_kind'] == 'system' and (m.get('meta') or {}).get('kind') == 'job_blocked'
]
check(
    'việc bị chặn: có tin hệ thống trong chat kèm lý do',
    tasks.get_task(job_id)['status'] == 'team_blocked'
    and len(system_notes) == 1
    and 'rate limit' in system_notes[0]['content']
    and system_notes[0]['task_id'] == job_id,
    system_notes,
)

# Review findings.
# #3: an old attempt that finishes late cannot overwrite the newer attempt's outcome.
engine = ScriptedReplies({})
runner, teams, tasks, chats, team, events_seen = build_world('stale', engine)
submitted = runner.submit(team['team_id'], 'Chào', client_msg_id='s1')
first_attempt = teams.claim_reply(team['team_id'], submitted['message_id'], 'agent-one')
teams.interrupt_open_replies()  # a new process treats running replies as interrupted
retried = runner.retry_reply(team['team_id'], submitted['message_id'], 'agent-one')
late_write = teams.settle_reply(
    team['team_id'],
    submitted['message_id'],
    'agent-one',
    'done',
    attempt=first_attempt,
    result_msg_id=999,
)
reply_state = reply_rows(teams, team, submitted['message_id'])['agent-one']
check(
    'review #3: lượt cũ (attempt 1) về muộn không ghi đè lần thử 2',
    first_attempt == 1
    and retried is not None
    and late_write is False
    and reply_state['status'] == 'queued'
    and reply_state['attempt'] == 2
    and reply_state['result_msg_id'] is None,
    reply_state,
)
# #3: recovery only touches replies of the previous process, not one sent in this process.
engine = ScriptedReplies({})
runner, teams, tasks, chats, team, events_seen = build_world('scoped', engine)
submitted = runner.submit(team['team_id'], 'Chào', client_msg_id='s2')
late_runner = TR.TeamRunner(
    teams=teams, tasks=tasks, sessions=chats, engine_for=engine, agent_info=agent_identity
)
late_runner.started_at = 0.0  # a start time older than every reply: none of them is "previous"
late_runner.recover()
check(
    "review #3: lượt gửi sau mốc khởi động không bị đánh 'restart'",
    reply_rows(teams, team, submitted['message_id'])['agent-one']['status'] == 'queued',
)
# #4: cancelled half way, the replies still waiting behind also become retryable errors.


class HangingEngine:
    def __call__(self, team, key, role):
        async def answer_turn(req):
            await req['engine_started']()
            await asyncio.sleep(30)
            return {'text': 'x'}

        answer_turn.marks_engine = True
        return 'fake', 'm', answer_turn


runner, teams, tasks, chats, team, events_seen = build_world('cancel', HangingEngine())
submitted = runner.submit(
    team['team_id'], 'Hai bạn', mentions=['agent-one', 'agent-two'], client_msg_id='c1'
)


async def cancel_mid():
    task = asyncio.ensure_future(runner.run_replies(submitted))
    for _ in range(100):
        await asyncio.sleep(0.02)
        if reply_rows(teams, team, submitted['message_id'])['agent-one']['reason'] == 'answering':
            break
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


run_sync(cancel_mid())
reply_state = reply_rows(teams, team, submitted['message_id'])
check(
    'review #4: huỷ giữa chừng: lượt đang chạy và lượt chưa chạy đều thành lỗi có Thử lại',
    reply_state['agent-one']['status'] == 'error'
    and reply_state['agent-two']['status'] == 'error'
    and reply_state['agent-two']['reason'] == 'interrupted',
    reply_state,
)
# #4: a reply stuck in "queued" for too long may be retried; a fresh one may not.
engine = ScriptedReplies({})
runner, teams, tasks, chats, team, events_seen = build_world('stuck', engine)
submitted = runner.submit(team['team_id'], 'Chào', client_msg_id='k1')
check(
    'lượt mới chờ: chưa cho Thử lại',
    teams.retry_reply(team['team_id'], submitted['message_id'], 'agent-one') is None,
)
check(
    'lượt chờ quá lâu: Thử lại được',
    teams.retry_reply(team['team_id'], submitted['message_id'], 'agent-one', stuck_after_s=-1)
    is not None,
)
# #2: an old "unlimited" grant does not stretch to turns on the main model.
runner, teams, tasks, chats, team, events_seen = build_world('grant', ScriptedReplies({}))
runner.grant_authority(
    team['team_id'],
    {'caps': {'daily_turns': {'unlimited': True}}, 'providers_unlimited': ['anthropic-cli']},
)
check(
    'quyền mới (providers_v=2) vẫn cho Không giới hạn với provider đã tích',
    runner.effective_caps(team['team_id'], 'anthropic-cli')['daily_turns'] is None,
)
import sqlite3  # noqa: E402

with sqlite3.connect(str(teams.path)) as conn:
    stored = conn.execute(
        'SELECT grant_json FROM team_authority WHERE team_id=?', (team['team_id'],)
    ).fetchone()
    grant = json.loads(stored[0])
    grant.pop('providers_v', None)
    conn.execute(
        'UPDATE team_authority SET grant_json=? WHERE team_id=?',
        (json.dumps(grant), team['team_id']),
    )
check(
    'review #2: quyền cũ (không providers_v) không cho provider nào Không giới hạn',
    runner.effective_caps(team['team_id'], 'anthropic-cli')['daily_turns']
    == team['caps']['daily_turns'],
)

print(('FAIL' if failures else 'PASS') + f' - test_team_chat_0142: {len(failures)} lỗi')
raise SystemExit(1 if failures else 0)
