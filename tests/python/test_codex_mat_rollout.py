"""A Codex chat whose rollout file is missing gets rebuilt from history instead of failing on.

    python tests/run.py codex_mat_rollout      (offline, stand-in Codex)

Reported after a move to a new machine or VPS: an old Codex chat failed on every turn with

    thread/resume failed: no rollout found for thread id <id> (code -32600)

although a brand new chat on the same model was fine. The issue named two gaps:
  1. `_looks_like_codex_resume_error` said no to that text, because it searched for
     "not found" and "failed to resume" while Codex writes "no rollout found" and
     "resume failed";
  2. when the error only reached stderr (Codex quit before any JSON event) it turned into an
     ordinary `error` with no `resume_failed`, so nobody rebuilt the context from SQLite.

Following the cases listed in the issue, this file pins that:
  * the issue text, on stderr or inside a JSON event, is flagged `resume_failed`;
  * the flag is set only when the turn resumes an existing thread, never for a new chat;
  * login, quota, network and model failures are not mistaken for a lost rollout, which would
    only buy a useless retry.
  Rebuilding once belongs to the callers (`_consume_codex`, `_nuot_codex`); a rebuilt turn has
  no old thread to resume, so it cannot loop.
"""

import _paths  # noqa: F401
import asyncio
import json
import sys
import tempfile

from claude_cli import CodexCLI, _looks_like_codex_resume_error as is_lost_rollout

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

failures = []

THREAD = '0199-abc'
LOST_ROLLOUT = f'thread/resume failed: no rollout found for thread id {THREAD} (code -32600)'
# Errors that read a bit alike, none of which means the rollout is gone.
LOOKALIKES = (
    'Authentication token expired',
    '401 Unauthorized: please log in again before resuming the thread',
    "You've hit your usage limit. Try again later (session 3)",
    'stream error: network connection lost while loading thread',
    'model gpt-9 not found',
    "Codex lỗi (exit 1):\nerror: unexpected argument '--foo' found",
)


def check(label, passed, shown='') -> None:
    tail = '' if passed else f'  [{shown!r}]'
    print(f'{"ok   " if passed else "FAIL "}{label}{tail}')
    if not passed:
        failures.append(label)


def failing_codex(stderr_text, events):
    """Source for a child that prints `events` as JSON, writes stderr and exits with 1."""
    lines = ['import json, sys']
    lines += [f'print(json.dumps({json.dumps(event)}), flush=True)' for event in events]
    lines += [f'sys.stderr.write({json.dumps(stderr_text + chr(10))})', 'sys.exit(1)']
    return '\n'.join(lines)


def errors_from_turn(stderr_text, resume_thread, events=()):
    source = failing_codex(stderr_text, events)
    cli = CodexCLI(cwd=tempfile.gettempdir())
    cli.cli_path = sys.executable
    cli.session_id = resume_thread
    cli._build_args = lambda: [sys.executable, '-c', source]

    async def collect():
        return [frame async for frame in cli.query('tiếp tục')]

    return [frame for frame in asyncio.run(collect()) if frame.get('type') == 'error']


def any_flagged(frames):
    return any(frame.get('resume_failed') for frame in frames)


# The text classifier by itself.
check('the issue text counts as a lost rollout', is_lost_rollout(LOST_ROLLOUT))
check(
    'the older wording is still recognised', is_lost_rollout('Failed to resume: thread not found')
)
for lookalike in LOOKALIKES:
    check(f'not a lost rollout: {lookalike[:50]!r}', not is_lost_rollout(lookalike))

# Through CodexCLI and a real child process.
frames = errors_from_turn(LOST_ROLLOUT, THREAD)
check(
    'stderr only: the lost rollout is flagged resume_failed',
    len(frames) == 1 and frames[0].get('resume_failed') is True,
    frames,
)
check(
    'stderr only: the original text stays for diagnosis',
    bool(frames) and 'no rollout found' in frames[0]['content'],
)

frames = errors_from_turn(LOST_ROLLOUT, None)
check(
    'a new chat that resumes nothing is not flagged',
    len(frames) == 1 and not frames[0].get('resume_failed'),
    frames,
)

frames = errors_from_turn('Error: 401 Unauthorized. Please log in.', THREAD)
check(
    'stderr only: a login failure is not flagged',
    len(frames) >= 1 and not any_flagged(frames),
    frames,
)

frames = errors_from_turn('', THREAD, events=[{'type': 'error', 'message': LOST_ROLLOUT}])
check('JSON event: the lost rollout is flagged resume_failed', any_flagged(frames), frames)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả xanh.')
