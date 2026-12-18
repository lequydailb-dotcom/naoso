"""Codex shows the running step AS SOON AS it starts instead of staying silent until it ends.

    python tests/run.py codex_tien_do      (NO network, fake Codex)

A customer reported that after a command Naota "worked for a while and then just stood still".
Part of that: the Codex branch only listened to `item.completed`, so during a long command
(installing packages, scanning files) nothing new appeared in the chat besides the ticking
"Naota đang suy nghĩ..." line, which looks frozen. Measured on real Codex 0.160: a 5-second `ping`
emits `item.started` at 8.8 s and `item.completed` at 14 s.

Pinned here:
  1. CodexCLI emits `progress` the moment `item.started` arrives, BEFORE the step finishes; the
     `tool_call` on completion is unchanged (Telegram, background jobs and workflows read it) and
     carries an `id` so the two can be paired.
  2. Web chat turn: a started step becomes a `tool_call` frame (running step plus the
     "Chạy lệnh: ..." chip), a finished one becomes `tool_result` (marked done), never a doubled step.
  3. A step without `item.started` (older CLI builds) still shows as before: one `tool_call` when
     it completes.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import sys
import tempfile
import time

import test_luot_chat_codex as harness  # fake WebSocket + pushes one turn through websocket_endpoint
from claude_cli import CodexCLI

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

failures = []


def check(label, passed, detail=''):
    suffix = '' if passed else f'  [{detail!r}]'
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


# 1. CodexCLI: progress arrives before the step finishes.
running_command = {
    'id': 'item_1',
    'type': 'command_execution',
    'command': 'npm install',
    'status': 'in_progress',
}
finished_command = dict(running_command, status='completed', aggregated_output='added 312 packages')


def emit_line(event):
    """A line of the fake CLI script that prints one JSONL event."""
    return f'print(json.dumps({json.dumps(event)}), flush=True)'


fake_cli_script = '\n'.join(
    [
        'import json, time',
        emit_line({'type': 'thread.started', 'thread_id': 't1'}),
        emit_line({'type': 'item.started', 'item': running_command}),
        'time.sleep(1.2)',
        emit_line({'type': 'item.completed', 'item': finished_command}),
        emit_line({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'xong'}}),
        emit_line({'type': 'turn.completed', 'usage': {}}),
    ]
)
codex = CodexCLI(cwd=tempfile.gettempdir())
codex.cli_path = sys.executable
codex._build_args = lambda: [sys.executable, '-c', fake_cli_script]


async def timed_events():
    started, collected = time.monotonic(), []
    async for event in codex.query('x'):
        collected.append((round(time.monotonic() - started, 2), event))
    return collected


timeline = asyncio.run(timed_events())
kinds = [event['type'] for _, event in timeline]
progress = [(at, event) for at, event in timeline if event['type'] == 'progress']
tool_calls = [(at, event) for at, event in timeline if event['type'] == 'tool_call']
check(
    'Codex: item.started becomes progress',
    len(progress) == 1 and progress[0][1]['name'] == 'command_execution',
    kinds,
)
check(
    'Codex: progress carries the command and the id',
    bool(progress)
    and progress[0][1]['item'].get('command') == 'npm install'
    and progress[0][1]['id'] == 'item_1',
)
check(
    'Codex: progress arrives BEFORE the step finishes (no waiting for the command)',
    bool(progress) and bool(tool_calls) and tool_calls[0][0] - progress[0][0] >= 1.0,
    [(at, event['type']) for at, event in timeline],
)
check(
    'Codex: the tool_call on completion is unchanged and has the same id',
    len(tool_calls) == 1
    and tool_calls[0][1]['name'] == 'command_execution'
    and tool_calls[0][1]['id'] == 'item_1',
)


# 2. Web chat turn: start = running step, finish = marked done.
NPM_ITEM = {'id': 'i1', 'type': 'command_execution', 'command': 'npm install'}


class CodexWithProgress(harness.FakeCodexCli):
    async def query(self, prompt):
        yield {'type': 'progress', 'name': 'command_execution', 'id': 'i1', 'item': NPM_ITEM}
        yield {
            'type': 'tool_call',
            'name': 'command_execution',
            'id': 'i1',
            'item': dict(NPM_ITEM, aggregated_output='added 312 packages'),
        }
        # Older CLI builds have no item.started: a step must still appear on completion.
        yield {
            'type': 'tool_call',
            'name': 'pos_statistics',
            'id': 'i2',
            'item': {'id': 'i2', 'type': 'mcp_tool_call', 'tool': 'pos_statistics'},
        }
        yield {'type': 'text', 'content': 'Xong rồi anh.'}
        yield {
            'type': 'final',
            'content': 'Xong rồi anh.',
            'session_id': 'thread-codex-1',
            'tokens_in': 10,
            'tokens_out': 2,
        }


class UndoablePatch:
    """The setattr/undo part of pytest's monkeypatch that the harness expects."""

    def __init__(self):
        self._undo = []

    def setattr(self, obj, name, value):
        self._undo.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def undo(self):
        for obj, name, old in reversed(self._undo):
            setattr(obj, name, old)


harness.FakeCodexCli = CodexWithProgress
patcher = UndoablePatch()
try:
    import pathlib

    ws, _store = harness.run_one_turn(
        patcher, pathlib.Path(tempfile.mkdtemp(prefix='naota-codex-td-'))
    )
finally:
    patcher.undo()
step_frames = [
    (frame.get('type'), frame.get('tool') or frame.get('content'))
    for frame in ws.received
    if frame.get('type') in ('tool_call', 'tool_result')
]
check(
    'web: a started step is a tool_call, a finished one a tool_result, never doubled',
    step_frames[:2] == [('tool_call', 'command_execution'), ('tool_result', 'added 312 packages')],
    step_frames,
)
check(
    'web: a step without item.started still shows one tool_call',
    step_frames[2:] == [('tool_call', 'pos_statistics')],
    step_frames,
)
first_step = next((frame for frame in ws.received if frame.get('type') == 'tool_call'), {})
check(
    'web: the running step carries the command for the chip',
    'npm install' in str(first_step.get('detail') or ''),
    first_step,
)
check(
    'web: the turn still runs to the end',
    any(
        frame.get('type') == 'response' and frame.get('content') == 'Xong rồi anh.'
        for frame in ws.received
    )
    and not [frame for frame in ws.received if frame.get('type') == 'error'],
)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả xanh.')
