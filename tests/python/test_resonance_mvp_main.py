"""Resonance M2 wiring inside main.py: the branch taken after a turn and the hint in the system prompt.

    python tests/run.py resonance_mvp_main -v

While the brain has Resonance off nothing runs, no store file appears and the prompt gains no text.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
import time
from pathlib import Path

state_dir = tempfile.mkdtemp(prefix='naota-resonance-m2m-')
os.environ['NAOTA_STATE_DIR'] = state_dir

import main  # noqa: E402
import luot_dang_chay  # noqa: E402
import plugins_host  # noqa: E402
import resonance as R  # noqa: E402
import resonance_store as RS  # noqa: E402
import asyncio  # noqa: E402

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


brain = str(Path(tempfile.mkdtemp(prefix='brain-m-')).resolve())
inbox_request = 'Theo dõi giúp anh thư mục Inbox, mỗi khi có ghi chú mới thì gom vào bản tổng hợp.'
session = 'sess_m2'
first_mid = 7
web_chat = f'{main.WEB_CHAT_PREFIX}{session}'


def after_turn(mid, since, sid=session):
    return main._resonance_after_turn(sid, brain, mid, since, None)


def brain_key():
    return main._brain_key(brain)


def as_agent():
    return RS.Principal('agent', 'naota', brain_key())


# Phase one: Resonance switched off for this brain.
check('off: _resonance_after_turn does nothing', after_turn(first_mid, time.time()) is None)
check(
    'off: the resonance.sqlite3 store is not created',
    not (Path(state_dir) / 'resonance.sqlite3').exists(),
)
prompt_off = main.build_system_prompt(brain)
check('off: the system prompt never mentions naota_goal', 'naota_goal' not in prompt_off)

# Phase two: switched on per agent (A1), only inside that agent's own turn.
import _resonance_agent as RA  # noqa: E402

# A4 / D1: the owner approves the scope right after the goal is formed; see RA.preapprove.
RA.preapprove()
naota_dir = Path(brain) / 'Naota'
naota_dir.mkdir(parents=True, exist_ok=True)
(naota_dir / 'resonance.json').write_text('{"enabled": true}', encoding='utf-8')
check(
    'legacy brain switch on but no agent yet: the prompt still leaves naota_goal out',
    'naota_goal' not in main.build_system_prompt(brain),
)
agent = RA.enable(main._resonance_store(), brain)


def in_turn(mid, text, action):
    """Run `action` inside the agent's turn context, the way run_turn wraps its post-turn work."""
    with RA.turn(agent, session, mid, text, brain):
        return action()


prompt_on = in_turn(first_mid, inbox_request, lambda: main.build_system_prompt(brain))
check('on: the system prompt carries the naota_goal hint', 'naota_goal op=create' in prompt_on)


# The ceiling went from 450 to 650 once the hint spelled out the four kinds of work and how each
# engine finds the tool. The "Plugins running:" line names only the first 12 plugins, so enabling
# the goal plugin pushes some other name off the end and its length depends on sort order (adding
# naota-login made it 655). That line is not part of the hint being bounded, so it is dropped.
def without_plugin_line(prompt):
    kept = [row for row in prompt.splitlines() if not row.startswith('Plugins running:')]
    return '\n'.join(kept)


hint_growth = len(without_plugin_line(prompt_on)) - len(without_plugin_line(prompt_off))
check('on: the hint stays short (under 650 characters)', 0 < hint_growth < 650)
check(
    'outside the agent turn: no goal hint in the prompt',
    'naota_goal op=create' not in main.build_system_prompt(brain),
)

turn_start = time.time() - 1
decision = in_turn(first_mid, inbox_request, lambda: after_turn(first_mid, turn_start))
check('on, turn without tools: answer_now', decision is not None and decision.kind == 'answer_now')
check(
    'no message id means no branch',
    in_turn(first_mid, inbox_request, lambda: after_turn(0, turn_start)) is None,
)
check(
    'a plain chat turn that belongs to no agent: no branch',
    after_turn(first_mid, turn_start) is None,
)

# The brain calls naota_goal mid-turn (as an engine would through the hub); main branches afterwards.
tools, route = plugins_host.plugin_tools('full', brain, scope_vault=False)


def call_goal_tool(payload):
    return asyncio.run(route['naota_goal']['call'](payload))


def artifact_goal(understanding, description, params, quote, horizon, mode):
    return {
        'op': 'create',
        'understanding': understanding,
        'criteria': [
            {'description': description, 'evaluator': 'artifact_contract', 'params': params}
        ],
        'relevant_quote': quote,
        'horizon': horizon,
        'mode': mode,
    }


summary_goal = artifact_goal(
    'Bản tổng hợp ghi chú mới trong Inbox',
    'Bản tổng hợp có mặt',
    {'path': 'Inbox/tong-hop.md'},
    'mỗi khi có ghi chú mới thì gom vào bản tổng hợp',
    {'kind': 'event', 'event': 'có ghi chú mới trong Inbox'},
    'maintain',
)
tool_reply = in_turn(first_mid, inbox_request, lambda: call_goal_tool(summary_goal))
check('tool inside the turn: the goal is formed', 'Đã lập mục tiêu' in tool_reply)
decision = in_turn(first_mid, inbox_request, lambda: after_turn(first_mid, turn_start))
check(
    'after a goal-forming turn: create_goal',
    decision is not None and decision.kind == 'create_goal' and decision.goal_id,
)
work_wakes = [
    wake
    for wake in main._resonance_store().wakes(as_agent(), decision.goal_id)
    if wake['kind'] == 'work'
]
check(
    'end-of-turn handoff releases the background wake held during the chat turn (judged at once)',
    bool(work_wakes) and work_wakes[0]['due_at'] <= time.time() + 1,
)
owner_view = RS.Principal('owner', 'owner', brain_key())
goal = main._resonance_store().get(owner_view, decision.goal_id)
check(
    'the goal belongs to the brain named by _brain_key',
    goal is not None and goal.request_ref == R.message_ref(session, first_mid),
)
check(
    'A1: the goal is tied to the agent of the turn',
    goal is not None and goal.agent_key == agent['agent_key'],
)
check(
    'the output area sits inside the brain',
    Path(goal.output_root).resolve().is_relative_to(Path(brain)),
)

# A Kanban job handed to this very chat during the turn.
task_id = main.tasks_feature.store.enqueue(brain, 'Gom ghi chú', 'gom', chat_id=web_chat)
check('a sample Kanban job is queued', bool(task_id))
task_mid = first_mid + 1
decision = in_turn(task_mid, 'x', lambda: after_turn(task_mid, turn_start))
check(
    'turn that queued Kanban work for this chat: task_now',
    decision is not None and decision.kind == 'task_now',
)
late_mid = first_mid + 2
decision = in_turn(late_mid, 'x', lambda: after_turn(late_mid, time.time() + 5))
check(
    'Kanban jobs created before the turn do not count',
    decision is not None and decision.kind == 'answer_now',
)


# A broken store inside the branching step must not break the chat turn.
def broken_store():
    raise RuntimeError('kho hỏng')


real_store = main._resonance_store
main._resonance_store = broken_store
try:
    check(
        'store failure: _resonance_after_turn swallows it and returns None',
        in_turn(99, 'x', lambda: after_turn(99, turn_start)) is None,
    )
finally:
    main._resonance_store = real_store

# Phase three (M3): the real evidence gate and the scheduler tick.
evidence_text = 'Nội dung bằng chứng thử'
probe_goal = R.GoalRecord(
    id='g_evtest', brain_id=brain, owner='naota', revision=1, output_root=brain, session_id=session
)
try:
    stored_id = main._RESONANCE_EVIDENCE.put(
        probe_goal, 'act_evtest01', evidence_text, {'kind': 'test'}
    )
    read_back = main._RESONANCE_EVIDENCE.valid(stored_id)
    expected_hash = __import__('hashlib').sha256(evidence_text.encode()).hexdigest()
    check(
        'M3 evidence gate: a real EvidenceStore write reads back with the same text and hash',
        read_back is not None
        and read_back['text'] == evidence_text
        and read_back['content_hash'] == expected_hash,
    )
except RuntimeError as err:
    # No encryption key, or the runtime is off: put must fail loudly and Resonance sees no evidence.
    check(
        f'M3 evidence gate: without encryption/runtime put raises a clear error ({err})',
        'unavailable' in str(err) or 'disabled' in str(err),
    )
check(
    'M3 evidence gate: an unknown id yields nothing',
    main._RESONANCE_EVIDENCE.valid('ev_khong_co') is None,
)
deps = main._resonance_deps(brain_key())
check(
    'M3 _resonance_deps: agent principal of this brain, text-only Resonance engine',
    deps is not None
    and deps.principal.brain_id == brain_key()
    and deps.principal.kind == 'agent'
    and deps.engine_factory is main._resonance_engine
    and deps.brain_root == brain_key(),
)
check(
    'M3 _resonance_deps: a missing brain builds nothing',
    main._resonance_deps(str(Path(brain) / 'khong-co')) is None,
)

# One goal around the full host loop: tool forms it, background tick works it, the file lands in the
# brain, and the report goes to the right chat.
three_tasks_request = (
    'Viết giúp anh ghi chú Inbox/tom-tat.md tóm tắt ba việc: '
    'gọi thợ máy lạnh, nộp báo cáo quý, mua quà cho mẹ.'
)
review_horizon = {'kind': 'review', 'at_iso': '2027-01-01T09:00:00+07:00'}
three_tasks_goal = artifact_goal(
    'Ghi chú tóm tắt ba việc trong Inbox',
    'Ghi chú có đủ ba việc',
    {'path': 'Inbox/tom-tat.md', 'must_contain': ['máy lạnh', 'báo cáo quý', 'quà']},
    'Viết giúp anh ghi chú Inbox/tom-tat.md',
    review_horizon,
    'achieve',
)
tool_reply = in_turn(301, three_tasks_request, lambda: call_goal_tool(three_tasks_goal))
check(
    'M3 tool reply: says the work continues in the background and the result comes back to chat',
    'làm tiếp ở NỀN' in tool_reply,
)
background_goal = main._resonance_store().find_by_key(as_agent(), R.message_ref(session, 301))
# Like run_turn: the handoff happens when the turn ends (the wake was held since the tool call).
handoff = in_turn(301, three_tasks_request, lambda: after_turn(301, time.time() - 1))


def adopted_events(goal_id):
    events = main._resonance_store().events(as_agent(), goal_id)
    return [event for event in events if event['kind'] == 'artifact_adopted']


check(
    'handoff of turn 301: no Write, so nothing adopted and the goal waits for background work',
    handoff is not None
    and handoff.kind == 'create_goal'
    and not adopted_events(background_goal.id),
)

# Third pilot: the brain Writes a passing file during the turn and then forms the goal. The Write
# goes through the same helper main's engine branches call; the handoff adopts it and the tick
# must not call the engine for this goal.
two_tasks_request = (
    'Viết giúp anh ghi chú Inbox/ban-chat.md liệt kê hai việc: gọi thợ máy lạnh, nộp báo cáo quý.'
)
two_tasks_text = '# Việc\n\n- Gọi thợ máy lạnh\n- Nộp báo cáo quý\n'
written_path = Path(brain) / 'Inbox' / 'ban-chat.md'
turn_302 = RA.turn(agent, session, 302, two_tasks_request, brain)
turn_302.__enter__()
write_call = {
    'type': 'tool_call',
    'name': 'Write',
    'id': 'toolu_302',
    'input': {'file_path': str(written_path), 'content': two_tasks_text},
}
main._resonance_note_write(session, 302, brain, write_call)
# A receipt only counts with a SUCCESSFUL result bound to the same call id (handoff review P1-1).
write_result = {
    'type': 'tool_result',
    'tool_use_id': 'toolu_302',
    'is_error': False,
    'content': 'File created',
}
main._resonance_note_write(session, 302, brain, write_result)
written_path.parent.mkdir(parents=True, exist_ok=True)
written_path.write_text(two_tasks_text, encoding='utf-8')
call_goal_tool(
    artifact_goal(
        'Ghi chú hai việc trong Inbox',
        'Ghi chú có đủ hai việc',
        {'path': 'Inbox/ban-chat.md', 'must_contain': ['máy lạnh', 'báo cáo quý']},
        'Viết giúp anh ghi chú Inbox/ban-chat.md',
        review_horizon,
        'achieve',
    )
)
chat_goal = main._resonance_store().find_by_key(as_agent(), R.message_ref(session, 302))
main._resonance_after_turn(session, brain, 302, time.time() - 1, None)
turn_302.__exit__(None, None, None)
# A4 / D1: turn 302 FORMED the goal, so no scope existed when it began. Its Write is not adopted
# (foreign bytes at the target, as in A2) and leaves no chat_output evidence. The handoff still
# runs: the link is sealed and the wake released.
store = main._resonance_store()
check(
    'handoff of turn 302 (forming turn, A4): the Write is NOT adopted and no chat_output evidence',
    chat_goal is not None
    and [e['kind'] for e in store.events(as_agent(), chat_goal.id)].count('artifact_adopted') == 0
    and [item['kind'] for item in store.evidence_for(as_agent(), chat_goal.id, chat_goal.revision)]
    == []
    and (store.handoff(as_agent(), chat_goal.id, chat_goal.revision) or {}).get('status') == 'done',
)

engine_calls = {'n': 0}
notified = []


class ScriptedEngine:
    max_wall_s = None

    def is_available(self):
        return True

    async def query(self, prompt):
        engine_calls['n'] += 1
        summary = '# Tóm tắt\n\n- Nộp báo cáo quý\n- Gọi thợ máy lạnh\n- Mua quà cho mẹ\n'
        yield {'type': 'final', 'content': summary}


async def record_notify(owner_chat, text, **kw):
    notified.append((owner_chat, text))
    return True, ''


def scripted_engine(s, t='resonance'):
    return ScriptedEngine(), {'provider': 'fake', 'text_only': True}


real_engine = main._resonance_engine
real_notify = main._notify_owner
main._resonance_engine = scripted_engine
main._notify_owner = record_notify
try:
    asyncio.run(main._resonance_tick())
finally:
    main._resonance_engine = real_engine
    main._notify_owner = real_notify


def work_actions(goal_id):
    return [a for a in main._resonance_store().actions(as_agent(), goal_id) if a['kind'] == 'work']


finished = main._resonance_store().get(as_agent(), background_goal.id)
check(
    'M3 full loop: this goal got exactly one engine pass (the tick also serves other due goals)',
    len(work_actions(background_goal.id)) == 1,
)
check(
    'M3 full loop: the file sits at the right place in the brain',
    (Path(brain) / 'Inbox' / 'tom-tat.md').is_file(),
)
check(
    'M3 full loop: the goal succeeds after the host checks the evidence',
    finished.status == 'succeeded',
)
check(
    'adopted chat file: goal 302 succeeds WITHOUT any background work pass',
    main._resonance_store().get(as_agent(), chat_goal.id).status == 'succeeded'
    and not work_actions(chat_goal.id),
)
check(
    'M3 full loop: reported to the SAME web chat of the session, with a link to the file',
    any(chat == web_chat and 'Inbox/tom-tat.md' in text for chat, text in notified),
)
engine_calls['n'] = 0
main._resonance_engine = scripted_engine
try:
    asyncio.run(main._resonance_tick())
finally:
    main._resonance_engine = real_engine
check('M3 full loop: a later tick with nothing due never calls the engine', engine_calls['n'] == 0)

# Phase four: every web path hands the original message id to run_turn (review P2-1). run_turn
# lives inside the websocket closure and cannot be called directly, so its call sites are read
# from the AST instead.
import ast  # noqa: E402

main_tree = ast.parse(Path(main.__file__).read_text(encoding='utf-8'))
functions = {
    node.name: node
    for node in ast.walk(main_tree)
    if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
}


def calls_named(node, name):
    found = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == name:
            found.append(sub)
    return found


def keyword(call, name):
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    return None


def keyword_source(call, name):
    return ast.unparse(keyword(call, name) or ast.Constant(0))


voice_calls = calls_named(functions['run_voice_turn'], 'run_turn')
check(
    'voice handing over to the main brain: every run_turn call passes user_mid',
    len(voice_calls) >= 2 and all(keyword(c, 'user_mid') is not None for c in voice_calls),
)
original_text_calls = [c for c in voice_calls if any(isinstance(a, ast.BinOp) for a in c.args)]
check(
    'path that keeps the original words: user_text is the user, without the host heard-note',
    len(original_text_calls) == 1
    and keyword(original_text_calls[0], 'user_text') is not None
    and 'GHI_CHU_CAU_NGHE' not in ast.unparse(keyword(original_text_calls[0], 'user_text')),
)
resume_calls = calls_named(functions['_start_resumed_turn'], 'run_turn')
check(
    'rerun after a quota stop: passes the original user_mid and user_text',
    len(resume_calls) == 1
    and ast.unparse(keyword(resume_calls[0], 'user_mid')) == 'user_mid'
    and ast.unparse(keyword(resume_calls[0], 'user_text')) == 'user_text',
)
# The turn engine (_run_chat_turn and helpers) schedules via `t.start_resumed`, which _do_turn
# points at _start_resumed_turn.
chat_turn_build = calls_named(functions['_do_turn'], '_ChatTurn')[0]
check(
    '_do_turn wires the resume scheduler into the turn',
    keyword(chat_turn_build, 'start_resumed').id == '_start_resumed_turn',
)
resume_schedules = [
    node
    for node in ast.walk(main_tree)
    if isinstance(node, ast.Call)
    and isinstance(node.func, ast.Attribute)
    and node.func.attr == 'start_resumed'
    and isinstance(node.func.value, ast.Name)
    and node.func.value.id == 't'
]
# Two schedules: the out-of-quota card and the half-answer "Run again" card. Both keep the turn.
check(
    'scheduled reruns carry the id and words of the original turn',
    len(resume_schedules) == 2
    and all(
        keyword(c, 'user_mid') is not None and keyword(c, 'user_text') is not None
        for c in resume_schedules
    ),
)
resume_fn = functions['_start_resumed_turn']
socket_handler = next(
    node
    for node in ast.walk(main_tree)
    if isinstance(node, ast.AsyncFunctionDef)
    and node is not resume_fn
    and any(sub is resume_fn for sub in ast.walk(node))
)
nested_fns = [
    sub
    for sub in ast.walk(socket_handler)
    if isinstance(sub, ast.AsyncFunctionDef) and sub is not socket_handler
]
handler_level_calls = [
    c
    for c in calls_named(socket_handler, 'run_turn')
    if not any(c in list(ast.walk(inner)) for inner in nested_fns)
]
check(
    'web chat (plain and replies inside a workflow session): run_turn gets user_mid=stored_mid',
    len(handler_level_calls) >= 2
    and all(keyword_source(c, 'user_mid') == 'stored_mid' for c in handler_level_calls),
)
voice_lane = calls_named(socket_handler, 'run_voice_turn')
check(
    'web chat: the fast voice lane gets user_mid=stored_mid',
    len(voice_lane) == 1 and keyword_source(voice_lane[0], 'user_mid') == 'stored_mid',
)
followups = calls_named(functions['_start_followup_turn'], 'run_turn')
check(
    'a follow-up turn the host opens itself (host words) carries NO user message id',
    len(followups) == 1 and keyword(followups[0], 'user_mid') is None,
)

if failures:
    print(f'\n{len(failures)} FAIL:', failures)
    sys.exit(1)
print('\nOK')
