"""A ChatGPT (Codex) turn must not end as a blank bubble without saying why.

    python tests/run.py codex_empty_turn      (offline: a stand-in Codex CLI prints the JSONL)

Seen in the field: Claude hit its limit, the owner moved the chat to GPT-6 astra, and all that
came back was "(không có nội dung trả về - thử lại hoặc đổi model)". Four ways led there:

  1. `codex exec` quit with code 0 before `turn.completed`, and nothing explained it;
  2. `codex exec` quit with a non-zero code and an empty stderr, while the error was only
     forwarded when stderr had something in it;
  3. on the app-server, Codex sent an `error` and then marked the turn completed with no
     answer, and the error was lost;
  4. the turn ended cleanly with no text and the chat did not ask again, unlike the Claude path.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

SCRATCH = Path(tempfile.mkdtemp(prefix='naota-codex-empty-'))
for env_name, folder in (('NAOTA_STATE_DIR', 'state'), ('CODEX_HOME', 'codexhome')):
    os.environ[env_name] = str(SCRATCH / folder)
    (SCRATCH / folder).mkdir()

from claude_cli import CodexCLI  # noqa: E402

failures = []


def check(label, passed, shown=''):
    tail = f'  [{str(shown)[:300]}]' if shown and not passed else ''
    print(f'{"ok   " if passed else "FAIL "}{label}{tail}')
    if not passed:
        failures.append(label)


def fake_codex_source(events, exit_code, stderr):
    """Python source for a child that prints `events` as JSONL, then exits like Codex would."""
    lines = ['import json, sys']
    lines += [
        f'print(json.dumps({json.dumps(event, ensure_ascii=False)}), flush=True)'
        for event in events
    ]
    if stderr:
        lines.append(f'sys.stderr.write({stderr!r})')
    lines.append(f'sys.exit({exit_code})')
    return '\n'.join(lines)


def play(events, exit_code=0, stderr=''):
    source = fake_codex_source(events, exit_code, stderr)
    cli = CodexCLI(cwd=str(SCRATCH))
    cli.cli_path = sys.executable
    cli._build_args = lambda: [sys.executable, '-c', source]

    async def collect():
        return [frame async for frame in cli.query('chào')]

    return asyncio.run(collect())


def errors_in(frames):
    return [frame for frame in frames if frame.get('type') == 'error']


def final_text(frames):
    return next(frame for frame in frames if frame.get('type') == 'final')['content']


THREAD_STARTED = {'type': 'thread.started', 'thread_id': 't1'}

frames = play([THREAD_STARTED, {'type': 'turn.started'}])
errors = errors_in(frames)
check(
    'code 0 before turn.completed: a single error saying Codex stopped before answering',
    len(errors) == 1 and 'Codex' in errors[0]['content'],
    frames,
)

frames = play([THREAD_STARTED], exit_code=3)
errors = errors_in(frames)
check(
    'non-zero code with an empty stderr: an error is still sent, naming the code',
    len(errors) == 1 and '3' in errors[0]['content'],
    frames,
)

frames = play(
    [THREAD_STARTED, {'type': 'turn.failed', 'error': {'message': 'model not supported'}}]
)
errors = errors_in(frames)
check(
    'a failed turn gives its own error once, with no extra "stopped" error',
    len(errors) == 1 and 'model not supported' in errors[0]['content'],
    frames,
)

answer = {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Dạ, em đây.'}}
done = {'type': 'turn.completed', 'usage': {'input_tokens': 3, 'output_tokens': 2}}
frames = play([THREAD_STARTED, answer, done])
check(
    'an ordinary answer comes through as before, with no error',
    not errors_in(frames) and final_text(frames) == 'Dạ, em đây.',
    frames,
)

frames = play([THREAD_STARTED, {'type': 'turn.completed', 'usage': {}}])
check(
    'a clean turn without text: empty final here and no error (the chat layer asks again)',
    not errors_in(frames) and final_text(frames) == '',
    frames,
)


def server_source(name):
    return (ROOT / 'server' / name).read_text(encoding='utf-8')


steer_source = server_source('codex_steer.py')
check(
    'app-server: an error followed by a completed turn without answer is reported',
    "if self.status == 'completed' and not self.messages and self.error_text:" in steer_source,
)
check(
    'app-server: a process gone before the turn ends is reported for any positive code',
    'if code is not None and code > 0:' in steer_source
    and 'stopped before answering and reported no error' in steer_source,
)

main_source = server_source('main.py')
check(
    'chat: a ChatGPT turn without text gets one more try in the same thread',
    'await _codex_run_once(t, codex, instructions, model, EMPTY_ANSWER_NUDGE, errors)'
    in main_source,
)
check(
    'chat: if it is still empty the owner sees a reason and a next step, not a blank bubble',
    'ended the turn without writing anything, even when' in main_source,
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    raise SystemExit(1)
print('all ok')
