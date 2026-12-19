"""Workflow turns over the WebSocket: every message in a workflow:<slug> session is one run.

python tests/run.py workflow_turn_ws
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

STATE = tempfile.mkdtemp(prefix='naota-wfturn-')
os.environ['NAOTA_STATE_DIR'] = STATE
os.environ['NAOTA_SESSIONS_DB'] = str(Path(STATE) / 'conv.db')

import main  # noqa: E402
import workflow_chat  # noqa: E402
import workflow_runs  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def event_types(events):
    return [event['type'] for event in events]


def latest_run(brain, slug):
    return workflow_runs.get_store().gan_nhat(main._brain_key(brain), slug=slug, limit=1)


def write_workflow(brain_dir, slug, document):
    folder = brain_dir / 'workflows'
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f'{slug}.md').write_text(document, encoding='utf-8')


async def ignore_frame(_frame):
    pass


ATTACHMENT = '\n\nATTACHED_FILE_AND_LINK'
store = main.get_store()
session_id = store.create_session(
    brain=main._brain_key('brain'), engine='cli', channel='workflow:viet-bai'
)
executions = []


async def fake_execute(
    brain, slug, input='', tools=None, session_id='', source='other', input_luu=None
):
    executions.append(
        {'input': input, 'source': source, 'session_id': session_id, 'input_luu': input_luu}
    )
    runs = workflow_runs.get_store()
    run_id = runs.bat_dau(
        brain=main._brain_key(brain),
        slug=slug,
        name='Viết bài',
        input=input,
        source=source,
        session_id=session_id,
    )
    yield {'type': 'start', 'workflow': 'Viết bài', 'steps': 1, 'run_id': run_id}
    yield {'type': 'step_start', 'i': 0, 'agent': 'Người viết', 'task': 'viết'}
    yield {'type': 'step_done', 'i': 0, 'agent': 'Người viết', 'output': 'BÀI 1'}
    runs.ket_thuc(run_id, 'done', output='BÀI 1')
    yield {'type': 'done', 'result': 'BÀI 1'}


# The real one is kept: the end of the file checks the history writing path with it.
real_execute = main.execute_workflow
# _luot_quy_trinh looks execute_workflow up on the module at call time.
main.execute_workflow = fake_execute


def send_turn(message, resume=None):
    frames = []

    async def collect(frame):
        frames.append(frame)

    store.append_message(session_id, 'user', message)
    reply = asyncio.run(
        main._luot_quy_trinh(
            store, session_id, message, 'brain', 'viet-bai', collect, resume=resume
        )
    )
    return reply, frames


reply, frames = send_turn('viết về A')
check(
    'the reply has a header line followed by the result',
    reply.startswith('Lần chạy #1 · 1 bước · ') and reply.endswith('\n\nBÀI 1'),
)
check(
    'frames: one status, wf_event, then stream (turn_done is the closure job)',
    event_types(frames).count('status') == 1
    and any(frame['type'] == 'wf_event' for frame in frames)
    and frames[-1]['type'] == 'stream'
    and frames[-1]['content'] == reply,
)
messages = store.get_messages(session_id)
check(
    'the session keeps the assistant message',
    messages[-1]['role'] == 'assistant' and messages[-1]['content'] == reply,
)
check(
    'the first run carries no earlier result',
    executions[0]['input'] == 'viết về A'
    and executions[0]['source'] == 'web'
    and executions[0]['session_id'] == session_id,
)

second_reply, _ = send_turn('sửa ngắn lại')
check(
    'the second run carries the earlier result and counts the runs',
    executions[1]['input'].startswith('sửa ngắn lại\n\n# Kết quả lần trước\nBÀI 1')
    and second_reply.startswith('Lần chạy #2'),
)

# Documents attached to the chat must REACH the engine but stay out of the text saved with the
# run: the `input` column is the one line summary in the run history (first 60 characters), so
# gluing the documents onto it hides what the user actually asked for.
with patch.object(main, '_session_block', return_value=ATTACHMENT) as session_block:
    send_turn('đọc tài liệu đã gắn')
    last = executions[-1]
    check('the engine receives the attached documents', 'ATTACHED_FILE_AND_LINK' in last['input'])
    check('the documents come from the open session', session_block.call_args.args == (session_id,))
    check(
        'the text saved to the history is only what the user typed',
        last['input_luu'].startswith('đọc tài liệu đã gắn')
        and 'ATTACHED_FILE_AND_LINK' not in last['input_luu'],
    )

# All the way to the store: fixing only _luot_quy_trinh while forgetting execute_workflow would
# still save the engine's text in the `input` column. Only `_execute_workflow_raw` is faked here,
# the history writing path is the real one.
real_brain = Path(STATE) / 'brain-that'
write_workflow(
    real_brain,
    'viet-bai',
    '---\ntype: workflow\nname: Viết bài\nslug: viet-bai\nstatus: active\nsteps: []\n---\nmô tả\n',
)
real_brain_session = store.create_session(
    brain=main._brain_key(str(real_brain)), engine='cli', channel='workflow:viet-bai'
)
raw_seen = {}


async def fake_raw(brain, slug, input='', tools=None, session_id='', mode=None):
    raw_seen['input'] = input
    yield {'type': 'start', 'workflow': 'Viết bài', 'steps': 1}
    yield {'type': 'done', 'result': 'XONG'}


# The real raw runner comes back for the broken step block at the end of the file.
real_raw = main._execute_workflow_raw
main._execute_workflow_raw = fake_raw
main.execute_workflow = real_execute
with patch.object(main, '_session_block', return_value=ATTACHMENT):
    asyncio.run(
        main._luot_quy_trinh(
            store, real_brain_session, 'viết về B', str(real_brain), 'viet-bai', ignore_frame
        )
    )
saved_runs = latest_run(str(real_brain), 'viet-bai')
check(
    'real path: the engine still receives the documents',
    'ATTACHED_FILE_AND_LINK' in raw_seen.get('input', ''),
)
check(
    "real path: the record's input column has no documents glued on",
    len(saved_runs) == 1 and saved_runs[0]['input'] == 'viết về B',
)
main.execute_workflow = fake_execute


async def failing_execute(
    brain, slug, input='', tools=None, session_id='', source='other', input_luu=None
):
    yield {'type': 'start', 'workflow': 'Viết bài', 'steps': 1}
    yield {'type': 'step_start', 'i': 0, 'agent': 'Người viết', 'task': 'viết'}
    yield {'type': 'error', 'content': 'engine chết'}


main.execute_workflow = failing_execute
error_reply, _ = send_turn('lại đi')
check(
    'an error still becomes a chat message',
    error_reply == 'Quy trình dừng ở bước 1 (Người viết): engine chết'
    and store.get_messages(session_id)[-1]['content'] == error_reply,
)


async def waiting_execute(
    brain, slug, input='', tools=None, session_id='', source='other', input_luu=None
):
    yield {'type': 'start', 'workflow': 'Viết bài', 'steps': 2}
    yield {'type': 'wait_user', 'node': 'dang', 'prompt': 'đăng?', 'task_id': 'tk9', 'code': 'ZZ'}


main.execute_workflow = waiting_execute
waiting_reply, waiting_frames = send_turn('đăng bài')
check(
    'waiting for approval becomes a message, and the wf_event carries the code',
    'chờ duyệt bước "dang"' in waiting_reply
    and any(
        frame['type'] == 'wf_event' and frame['event'].get('code') == 'ZZ'
        for frame in waiting_frames
    ),
)


async def fake_resume(
    brain, slug, task_id, node_id, code, tools=None, session_id='', source='other'
):
    executions.append({'resume': (task_id, node_id, code)})
    yield {'type': 'start', 'workflow': 'Viết bài', 'steps': 2}
    yield {'type': 'step_start', 'i': 1, 'agent': 'Người đăng', 'task': 'đăng'}
    yield {'type': 'step_done', 'i': 1, 'agent': 'Người đăng', 'output': 'ĐÃ ĐĂNG'}
    yield {'type': 'done', 'result': 'ĐÃ ĐĂNG'}


main.execute_workflow_resume = fake_resume
resumed_reply, _ = send_turn(
    'Đã duyệt bước dang.', resume={'task_id': 'tk9', 'node': 'dang', 'code': 'ZZ'}
)
check(
    'resume calls execute_workflow_resume with the right arguments',
    executions[-1].get('resume') == ('tk9', 'dang', 'ZZ') and resumed_reply.endswith('ĐÃ ĐĂNG'),
)

# Guard the message receiving loop. @app.get("/tts/voices") sits BEFORE websocket_endpoint in
# main.py (checked with grep), so the end marker is one surely AFTER it: the comment that opens
# the conversation session block.
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
loop_start = main_source.index('async def websocket_endpoint(')
end_marker = '# Phiên hội thoại - list / view / search'
if end_marker in main_source:
    receive_loop = main_source[loop_start : main_source.index(end_marker)]
else:
    receive_loop = main_source[loop_start:]
check(
    'the receiving loop branches into workflow turns',
    'run_workflow_turn(' in receive_loop and 'action == "wf_resume"' in receive_loop,
)


# ---- A BROKEN step is never reported as a FINISHED one ----
# Real case, 15/09: a 7 step run showed seven green "done" ticks while the RESULT the user read was
# the provider's English sentence ("You've hit your session limit - resets 12pm (UTC)"). Two bugs
# stacked up: the engine reported an error yet flowed on into `step_done`, and the limit message
# came back as an ordinary answer, so nothing flagged it as an error. This block guards both by
# running the REAL _execute_workflow_raw against a fake engine.
error_brain = Path(STATE) / 'brain-loi'
write_workflow(
    error_brain,
    'hai-buoc',
    '---\ntype: workflow\nname: Hai bước\nslug: hai-buoc\nstatus: active\n'
    'steps:\n'
    '  - agent: nguoi-viet\n    task: viết bài\n'
    "  - agent: nguoi-sua\n    task: 'sửa: {{prev}}'\n"
    '---\nmô tả\n',
)


async def graph_declines(brain, slug, input='', tools=None, session_id='', mode=None):
    """The Phase 10 path does not take this run (allocation 0), so the old runner handles it."""
    return
    yield


main.execute_workflow_graph = graph_declines
prompts_seen = []


class ScriptedEngine:
    def __init__(self, events):
        self.events = events

    async def query(self, prompt):
        prompts_seen.append(prompt)
        for event in self.events:
            yield event


def script_engines(per_step_events, provider='anthropic-cli'):
    """Each time the workflow builds an engine for a step, hand it the next scripted events."""
    remaining = list(per_step_events)
    prompts_seen.clear()
    agent_names = {'nguoi-viet': 'Người viết', 'nguoi-sua': 'Người sửa'}

    def helpers(brain, tools, mode=None):
        def make_engine(sysprompt, model=None, provider='', extra_tools=()):
            events = remaining.pop(0) if remaining else [{'type': 'final', 'content': ''}]
            return ScriptedEngine(events)

        def agent_sysprompt(agent_slug, surface=None):
            name = agent_names.get(agent_slug, agent_slug)
            return name, 'bạn là agent', 'claude-sonnet-4', provider

        return make_engine, agent_sysprompt, (lambda *args, **kwargs: None), (lambda slug, out: out)

    main._workflow_agent_helpers = helpers


def run_raw(slug, given_input=''):
    async def gather():
        return [event async for event in real_raw(str(error_brain), slug, given_input)]

    return asyncio.run(gather())


def chat_outcome(events):
    """Feed the events through the chat's own message builder; return the state and the text."""

    async def replay():
        for event in events:
            yield event

    result = asyncio.run(workflow_chat.chay(replay(), ignore_frame))
    error = result['loi'] or {}
    text = workflow_chat.tin_loi(error.get('i'), error.get('agent', ''), error.get('content', ''))
    return result['trang_thai'], text


def final(content):
    return [{'type': 'final', 'content': content}]


LIMIT_NOTICE = "You've hit your session limit · resets 12pm (UTC)"

# 1. The limit notice arrives the way an ANSWER does, not as an error.
script_engines([final(LIMIT_NOTICE)])
limit_events = run_raw('hai-buoc')
limit_types = event_types(limit_events)
check(
    'limit reached: NO step_done and NO done',
    'step_done' not in limit_types and 'done' not in limit_types,
)
check('limit reached: it stops at once, step 2 never runs', limit_types.count('step_start') == 1)
limit_errors = [event for event in limit_events if event['type'] == 'error']
check(
    'limit reached: one error event naming the step number and the agent',
    len(limit_errors) == 1
    and limit_errors[0].get('i') == 0
    and limit_errors[0].get('agent') == 'Người viết',
)
limit_text = limit_errors[0].get('content', '')
check(
    'limit reached: a Vietnamese sentence, not the English original',
    'Hết lượt' in limit_text and 'session limit' not in limit_text,
)
check("limit reached: repeats the provider's reset time", '12pm' in limit_text)
check(
    "limit reached: points to the Models page and names the step's assistant",
    'Models' in limit_text and 'Người viết' in limit_text,
)
state, chat_text = chat_outcome(limit_events)
check('limit reached: the run ends as an ERROR, not as done', state == 'error')
check(
    'limit reached: the chat message says which step and who ran it',
    chat_text.startswith('Quy trình dừng ở bước 1 (Người viết): ') and 'Hết lượt' in chat_text,
)

# 2. The engine emits a real error event.
script_engines([[{'type': 'error', 'content': 'Anthropic trả về rỗng. Thử model khác.'}]])
engine_events = run_raw('hai-buoc')
engine_types = event_types(engine_events)
check(
    'engine error: step_error is there but step_done is NOT',
    'step_error' in engine_types and 'step_done' not in engine_types,
)
check(
    'engine error: ends with error, not done',
    engine_types[-1] == 'error' and 'done' not in engine_types,
)
check(
    "engine error: the engine's own message is kept",
    [event for event in engine_events if event['type'] == 'error'][0]['content'].startswith(
        'Anthropic trả về rỗng'
    ),
)

# 3. A CLEAN run is unchanged.
script_engines([final('BẢN THẢO'), final('BẢN SỬA')])
clean_events = run_raw('hai-buoc', 'viết về A')
clean_types = event_types(clean_events)
check(
    'clean run: two step_done and a closing done',
    clean_types.count('step_done') == 2
    and clean_types[-1] == 'done'
    and 'error' not in clean_types,
)
check('clean run: the result is the last step output', clean_events[-1].get('result') == 'BẢN SỬA')
check(
    'clean run: {{prev}} is still the previous step output',
    len(prompts_seen) == 2 and 'BẢN THẢO' in prompts_seen[1],
)

# 4. An agent QUOTING a limit notice inside its own writing. The same kind of break the fix above
# exists to stop, only reversed: mistaking a quote for the real notice throws away a real article
# (no step_done, so no {{prev}}) and tells the user the plan ran out while it did not.
QUOTED = (
    'Bài viết: khi gặp thông báo "You have reached your session limit" '
    'thì bạn nên chờ tới giờ reset.'
)
script_engines([final(QUOTED), final('BẢN SỬA')])
quoted_events = run_raw('hai-buoc')
quoted_types = event_types(quoted_events)
check(
    'a QUOTED notice inside the article is NOT taken as the limit',
    quoted_types.count('step_done') == 2
    and quoted_types[-1] == 'done'
    and 'error' not in quoted_types,
)
check(
    'QUOTED: the real article still reaches {{prev}}',
    len(prompts_seen) == 2 and QUOTED in prompts_seen[1],
)
check(
    'QUOTED: it is still the result of step 1',
    [event for event in quoted_events if event['type'] == 'step_done'][0].get('output') == QUOTED,
)
# A LONG answer ending with the real notice does not count either: the step produced real work.
script_engines([final('x' * 600 + "\nYou've hit your session limit"), final('BẢN SỬA')])
check(
    'a LONG answer ending with the notice is not taken as the limit',
    'error' not in event_types(run_raw('hai-buoc')),
)

# 5. A broken step leaves its REASON on its own step row in the run store. The limit branch comes
# back as an answer, so no step_error existed; without one the step row was saved with an empty
# error, and the Studio run panel kept spinning because it only stops at step_done / step_error.
main._execute_workflow_raw = real_raw
script_engines([final(LIMIT_NOTICE)])


async def run_with_history():
    return [
        event
        async for event in real_execute(str(error_brain), 'hai-buoc', 'viết về A', source='web')
    ]


history_events = asyncio.run(run_with_history())
history_types = event_types(history_events)
check(
    'limit reached: step_error is sent before the error event',
    'step_error' in history_types
    and history_types.index('step_error') < history_types.index('error'),
)
recorded = latest_run(str(error_brain), 'hai-buoc')
run_record = workflow_runs.get_store().lay(recorded[0]['id']) if recorded else {}
first_step = (run_record.get('steps') or [{}])[0]
check(
    'limit reached: the step row in the run store carries the Vietnamese error',
    'Hết lượt' in str(first_step.get('error') or ''),
)
check('limit reached: the run record ends as error', run_record.get('status') == 'error')
main._execute_workflow_raw = fake_raw

print('\nFAIL:' if failures else '\nOK - workflow_turn_ws', failures or '')
sys.exit(1 if failures else 0)
