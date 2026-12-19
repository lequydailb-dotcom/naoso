"""Resonance M2 hooked into the real chat path: the naota-goal plugin, the running-turn ledger, and
the branch taken after a turn.

    python tests/run.py resonance_mvp_wiring -v

Uses the real plugins_host (bundled plugins loaded from system/plugins), the real luot_dang_chay
ledger and the real SQLite store. No model is called: the brain is stood in for by calling the
tool directly, the way an engine would.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

state_dir = tempfile.mkdtemp(prefix='naota-resonance-m2w-')
os.environ['NAOTA_STATE_DIR'] = state_dir

import luot_dang_chay as ledger  # noqa: E402
import plugins_host  # noqa: E402
import resonance as R  # noqa: E402
import resonance_store as RS  # noqa: E402

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


brain = str(Path(tempfile.mkdtemp(prefix='brain-w-')).resolve())
other_brain = str(Path(tempfile.mkdtemp(prefix='brain-w2-')).resolve())
REQUEST = 'Mỗi sáng gom giúp anh việc đang dở vào một ghi chú, làm tới hết tuần này.'


import turn_context  # noqa: E402

# A1: Resonance is on per agent and the turn identity comes from turn_context.
import _resonance_agent as RA  # noqa: E402

agent = {}


def set_agent(on=True):
    toggle = RA.enable if on else RA.disable
    agent.update(toggle(RS.GoalStore(), brain))


def tool_names(target):
    tools, route = plugins_host.plugin_tools('full', target, scope_vault=False)
    return {t['fn'] for t in tools}, route


def guessed_mid(target):
    return (ledger.doan_luot(target) or {}).get('msg_id')


# Section: the ledger carries the message id and the user's words.
first_turn = ledger.bat_dau('web:s1', brain, msg_id=41, user_text=REQUEST)
guess = ledger.doan_luot(brain)
check(
    'ledger: returns the right session, message id and user words',
    guess
    and guess['chat_id'] == 'web:s1'
    and guess['msg_id'] == 41
    and guess['user_text'] == REQUEST,
)
check('ledger: the old chat_id guess still works', ledger.doan_chat_id(brain) == 'web:s1')
second_turn = ledger.bat_dau('web:s2', brain, msg_id=42, user_text='khác')
check('ledger: two chats running on one brain means no guess', ledger.doan_luot(brain) is None)
ledger.ket_thuc(second_turn)
check('ledger: once the other turn ends the guess comes back', guessed_mid(brain) == 41)
foreign_turn = ledger.bat_dau('web:s9', other_brain, msg_id=9, user_text='x')
check("ledger: another brain's turn does not leak in", guessed_mid(brain) == 41)
ledger.ket_thuc(foreign_turn)
legacy_turn = ledger.bat_dau('web:s3', other_brain)
check('ledger: the old call form (no message id) still works', guessed_mid(other_brain) == 0)
ledger.ket_thuc(legacy_turn)

# Section: the tool only shows up once the brain has Resonance on.
names, _ = tool_names(brain)
check('off (default): the brain does NOT see naota_goal', 'naota_goal' not in names)
check('off: other tools are still there (naota_task)', 'naota_task' in names)
set_agent()
names, route = tool_names(brain)
check('on: the brain sees naota_goal', 'naota_goal' in names)
other_names, _ = tool_names(other_brain)
check('turning it on here does not show the tool to another brain', 'naota_goal' not in other_names)
goal_tool = route['naota_goal']['call']
current = {'sid': 's1', 'mid': 41, 'text': REQUEST}


def call_tool(args):
    """Call the tool as the brain would inside the agent's turn: agent, session and message id set (A1)."""
    with RA.turn(agent, current['sid'], current['mid'], current['text'], brain):
        return asyncio.run(goal_tool(args))


def call_bare(args):
    return asyncio.run(goal_tool(args))


PROPOSAL = {
    'understanding': 'Ghi chú tổng hợp việc đang dở, cập nhật mỗi sáng',
    'criteria': [
        {
            'description': 'Ghi chú tồn tại',
            'evaluator': 'artifact_contract',
            'params': {'path': '00 - Dashboard/viec-dang-do.md', 'min_chars': 50},
        },
        {'description': 'Anh xác nhận dùng được', 'evaluator': 'human_confirmation', 'params': {}},
    ],
    'relevant_quote': 'gom giúp anh việc đang dở vào một ghi chú',
    'horizon': {
        'kind': 'deadline',
        'at_iso': '2026-10-11T23:00:00+07:00',
        'from_user': True,
        'quote': 'hết tuần này',
    },
    'stage': 'delivery',
    'mode': 'maintain',
}
CREATE = {'op': 'create', **PROPOSAL}

# Section: the brain calls naota_goal create.
reply = call_tool(CREATE)
check(
    'create: returns the goal id and revision',
    'g_' in reply and 'revision 1' in reply and not reply.startswith('ERROR'),
)
store = RS.GoalStore()
OWNER = RS.Principal('owner', 'owner', brain)


def open_count():
    return len(store.list_open(OWNER))


goals = store.list_open(OWNER)
check(
    'create: exactly one goal in the store, tied to the message',
    len(goals) == 1
    and goals[0].request_ref == R.message_ref('s1', 41)
    and goals[0].session_id == 's1',
)
reply = call_tool(CREATE)
check(
    'repeated create on the same message: no second goal',
    open_count() == 1 and goals[0].id in reply,
)
# A rule-breaking proposal must be tried on a NEW message: message 41 already has a goal, so the
# tool would just hand that one back (duplicate guard).
ledger.ket_thuc(first_turn)
current['mid'] = 44
reply = call_tool({**CREATE, 'relevant_quote': 'em đề xuất dọn wiki'})
check(
    "create with a basis absent from the user's words: ERROR saying why",
    reply.startswith('ERROR') and 'lời người dùng' in reply,
)
reply = call_tool({**CREATE, 'criteria': []})
check(
    'create without criteria: ERROR mentioning them',
    reply.startswith('ERROR') and 'tiêu chí' in reply,
)
check(
    'rule-breaking proposals leave no goal behind',
    store.find_by_key(OWNER, R.message_ref('s1', 44)) is None and open_count() == 1,
)

# Section: routing after the turn.
turn_start = time.time() - 5


def route_for(mid, tasks=()):
    return R.route_after_turn(
        store, OWNER, R.message_ref('s1', mid), tasks=list(tasks), chat_id='web:s1', t0=turn_start
    )


decision = route_for(41)
check(
    'route after a goal-forming turn: create_goal',
    decision.kind == 'create_goal' and decision.goal_id == goals[0].id,
)
check('route for another message that did nothing: answer_now', route_for(77).kind == 'answer_now')
fresh_tasks = [
    {'chat_id': 'web:s1', 'created_at': time.time()},
    {'chat_id': 'web:khac', 'created_at': time.time()},
    {'chat_id': 'web:s1', 'created_at': turn_start - 100},
]
check(
    'route with a NEW Kanban job for this chat: task_now',
    route_for(78, fresh_tasks).kind == 'task_now',
)
stale_tasks = [{'chat_id': 'web:s1', 'created_at': turn_start - 100}]
check(
    'Kanban jobs from before the turn do not count', route_for(79, stale_tasks).kind == 'answer_now'
)

# Section: adding to an open goal with update.
current.update(mid=43, text='Ý anh là có cả lịch tuần trong ghi chú đó.')
goal_id = goals[0].id
weekly_update = {
    'op': 'update',
    'goal_id': goal_id,
    'expected_revision': 1,
    'reason': 'anh thêm lịch tuần',
    **PROPOSAL,
    'understanding': 'Ghi chú việc đang dở kèm lịch tuần',
    'relevant_quote': 'có cả lịch tuần',
    'horizon': {
        'kind': 'review',
        'at_iso': '2026-10-09T08:00:00+07:00',
        'reason': 'xem lại giữa tuần',
    },
}
reply = call_tool(weekly_update)
check('update: moves to revision 2', 'revision 2' in reply and not reply.startswith('ERROR'))
check(
    'update: the follow-up message routes to continue_goal', route_for(43).kind == 'continue_goal'
)
reply = call_tool(weekly_update)
check(
    'update repeated with the stale expected_revision: ERROR conflict, nothing changes',
    reply.startswith('ERROR') and store.get(OWNER, goal_id).revision == 2,
)
reply = call_tool({**weekly_update, 'goal_id': 'g_khong_co', 'expected_revision': 2})
check('update of a missing goal: ERROR', reply.startswith('ERROR'))
reply = call_tool({'op': 'list'})
check('list: shows the open goal', goal_id in reply and 'lịch tuần' in reply)

# Section: without a turn identity nothing is created (A1: no more guessing the single turn).
lone_turn = ledger.bat_dau('web:a', brain, msg_id=50, user_text=REQUEST)
reply = call_bare(CREATE)
check(
    'called outside a turn (no turn context) even with exactly one ledger turn: ERROR, nothing made',
    reply.startswith('ERROR') and open_count() == 1,
)
ledger.ket_thuc(lone_turn)
plain_ctx = turn_context.make(
    'dashboard', chat_id='plain', la_chu=True, session_id='plain', message_id=60
)
token = turn_context.bind(plain_ctx)
plain_turn = ledger.bat_dau('web:plain', brain, msg_id=60, user_text=REQUEST)
reply = call_bare(CREATE)
ledger.ket_thuc(plain_turn)
turn_context.reset(token)
check(
    'a plain chat turn (no agent): ERROR, nothing made',
    reply.startswith('ERROR') and 'trợ lý' in reply and open_count() == 1,
)
token = turn_context.bind(turn_context.make('telegram', sender_id='123', chat_id='123'))
reply = call_bare(CREATE)
turn_context.reset(token)
check(
    'a turn on another channel, no session, no message id: ERROR, nothing made',
    reply.startswith('ERROR') and open_count() == 1,
)
current.update(mid=61, text=REQUEST)
with RA.turn(agent, 's1', 61, REQUEST, brain):
    ledger_key = next(key for key, row in ledger._DANG.items() if row['msg_id'] == 61)
    ledger.ket_thuc(ledger_key)
    reply = call_bare(CREATE)
check(
    "a turn with context but the ledger no longer holds that message's words: ERROR, nothing made",
    reply.startswith('ERROR') and open_count() == 1,
)

# Section: switched off again mid-way.
earlier_agent = dict(agent)
set_agent(on=False)
check('off again: the tool leaves the list', 'naota_goal' not in tool_names(brain)[0])
with RA.turn(earlier_agent, 's1', 62, REQUEST, brain):
    reply = call_bare({'op': 'list'})
check('off again: a tool handle kept from before is refused too', reply.startswith('ERROR'))

if failures:
    print(f'\n{len(failures)} FAIL:', failures)
    sys.exit(1)
print('\nOK')
