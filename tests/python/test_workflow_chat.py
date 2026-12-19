"""The pure helpers of workflow_chat, which runs a workflow as if it were one chat turn.

python tests/run.py workflow_chat
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import sys

import workflow_chat as wc  # noqa: E402

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


# Which persona a chat session speaks as, read from its channel.
expect(
    'an agent channel maps to that agent',
    wc.persona_cua_phien({'channel': 'agent:nguoi-viet'}) == ('agent', 'nguoi-viet'),
)
expect(
    'a workflow channel maps to that workflow',
    wc.persona_cua_phien({'channel': 'workflow:viet-bai'}) == ('workflow', 'viet-bai'),
)
expect(
    'plain web, no session or an empty name give no persona',
    all(
        wc.persona_cua_phien(session) is None
        for session in ({'channel': 'web'}, None, {'channel': 'agent:'})
    ),
)

# Building the step input from the request and the previous result.
expect(
    'with no previous result the request goes through as is',
    wc.ghep_dau_vao('viết về A', '') == 'viết về A',
)
PREVIOUS_HEADER = 'sửa đoạn 2\n\n# Kết quả lần trước\n'
combined = wc.ghep_dau_vao('sửa đoạn 2', 'x' * 9000)
expect(
    'a previous result is appended under a heading and trimmed to 8000 chars',
    combined.startswith(PREVIOUS_HEADER)
    and combined.endswith('x' * 8000)
    and len(combined) == len(PREVIOUS_HEADER) + 8000,
)

# The messages posted into the chat.
expect(
    'the finished message lists run, steps and seconds, then the result',
    wc.tin_xong(2, 3, 42, 'bài') == 'Lần chạy #2 · 3 bước · 42 giây\n\nbài',
)
expect(
    'a finished run with no output says it has no content',
    'không có nội dung' in wc.tin_xong(1, 1, 0, ''),
)
expect(
    'the error message names the step counted from 1 and its agent',
    wc.tin_loi(1, 'Người viết', 'engine chết')
    == 'Quy trình dừng ở bước 2 (Người viết): engine chết',
)
expect(
    'the error message without a known step',
    wc.tin_loi(None, '', 'hỏng') == 'Quy trình dừng vì lỗi: hỏng',
)
APPROVE_HINT = 'Bấm Duyệt ở cột phải để chạy tiếp.'
expect(
    'the waiting-for-approval message carries the question',
    wc.tin_cho_duyet('dang', 'đăng bài?')
    == f'Quy trình đang chờ duyệt bước "dang": đăng bài?. {APPROVE_HINT}',
)
expect(
    'the waiting-for-approval message with no question',
    wc.tin_cho_duyet('dang', '') == f'Quy trình đang chờ duyệt bước "dang". {APPROVE_HINT}',
)


# chay(): consumes the workflow events and emits frames to the chat.
async def replay(events):
    for event in events:
        yield event


def drive(events):
    """Run chay() over a fixed list of events; return its summary and every emitted frame."""
    frames = []

    async def collect(frame):
        frames.append(frame)

    summary = asyncio.run(wc.chay(replay(events), collect))
    return summary, frames


def step_start(index, agent, task):
    return {'type': 'step_start', 'i': index, 'agent': agent, 'task': task}


def step_done(index, agent, output):
    return {'type': 'step_done', 'i': index, 'agent': agent, 'output': output}


summary, frames = drive(
    [
        {'type': 'start', 'workflow': 'W', 'steps': 2, 'run_id': 'r1'},
        step_start(0, 'A', 't'),
        {'type': 'step_text', 'i': 0, 'content': 'abc'},
        step_done(0, 'A', 'o0'),
        step_start(1, 'B', 't2'),
        step_done(1, 'B', 'o1'),
        {'type': 'done', 'result': 'o1'},
    ]
)
expect(
    'a clean run ends done with the last output, step count and run id',
    summary['trang_thai'] == 'done'
    and summary['ket_qua'] == 'o1'
    and summary['so_buoc'] == 2
    and summary['run_id'] == 'r1',
)
forwarded = [frame for frame in frames if frame['type'] == 'wf_event']
expect(
    'every event except step_text is forwarded as a wf_event',
    len(forwarded) == 6
    and all(frame.get('event', {}).get('type') != 'step_text' for frame in forwarded),
)
expect(
    'each step start posts a status line',
    [frame['content'] for frame in frames if frame['type'] == 'status']
    == ['Bước 1/2: A đang làm...', 'Bước 2/2: B đang làm...'],
)

summary, frames = drive(
    [
        {'type': 'start', 'workflow': 'W', 'steps': 1},
        step_start(0, 'A', 't'),
        {'type': 'step_error', 'i': 0, 'content': 'engine chết'},
        {'type': 'error', 'content': 'dừng'},
    ]
)
expect(
    'an error keeps the running step and its agent',
    summary['trang_thai'] == 'error'
    and summary['loi'] == {'i': 0, 'agent': 'A', 'content': 'dừng'},
)

# A step error already carries `i` and `agent` (main.py adds them) and those win over the step
# that happens to be running. Normally the two agree, but an error arriving after the run moved
# on would blame the wrong step and send the user off to fix the wrong agent.
QUOTA_TEXT = 'Hết lượt gói Claude (Claude Code).'
summary, frames = drive(
    [
        {'type': 'start', 'workflow': 'W', 'steps': 3},
        step_start(0, 'A', 't'),
        step_done(0, 'A', 'o0'),
        step_start(1, 'B', 't2'),
        {'type': 'error', 'i': 1, 'agent': 'B', 'content': QUOTA_TEXT},
    ]
)
expect(
    'the error uses the i and agent the event itself carries',
    summary['loi'] == {'i': 1, 'agent': 'B', 'content': QUOTA_TEXT},
)
failure = summary['loi']
expect(
    'the error message counts steps from 1 for the reader',
    wc.tin_loi(failure['i'], failure['agent'], failure['content'])
    == f'Quy trình dừng ở bước 2 (B): {QUOTA_TEXT}',
)

summary, frames = drive(
    [
        {'type': 'start', 'workflow': 'W', 'steps': 2},
        {'type': 'wait_user', 'node': 'dang', 'prompt': '?', 'task_id': 'tk', 'code': 'AB'},
    ]
)
expect(
    'a wait_user event leaves the run waiting with its task id and code',
    summary['trang_thai'] == 'waiting'
    and summary['wait']['task_id'] == 'tk'
    and summary['wait']['code'] == 'AB',
)

summary, frames = drive([{'type': 'start', 'workflow': 'W', 'steps': 1}])
expect(
    'a stream that stops without an ending counts as an error',
    summary['trang_thai'] == 'error' and 'không kết thúc' in summary['loi']['content'],
)


# Cancelling chay() must close the event generator.
generator_closed = []


async def slow_events():
    try:
        yield {'type': 'start', 'workflow': 'W', 'steps': 1}
        await asyncio.sleep(10)
        yield {'type': 'done', 'result': ''}
    finally:
        generator_closed.append(True)


async def cancel_midway():
    async def ignore(frame):
        pass

    task = asyncio.ensure_future(wc.chay(slow_events(), ignore))
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        return True
    return False


expect(
    'a cancelled run closes its event generator',
    asyncio.run(cancel_midway()) and bool(generator_closed),
)

print('\nFAIL:' if failed_labels else '\nOK - workflow_chat', failed_labels or '')
sys.exit(1 if failed_labels else 0)
