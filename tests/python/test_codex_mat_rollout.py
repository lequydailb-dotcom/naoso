"""An old Codex chat whose local rollout is gone must be rebuilt from history, not fail forever.

    python tests/run.py codex_mat_rollout      (offline, fake Codex)

Seen after moving to another machine or VPS: an existing Codex chat kept failing with

    thread/resume failed: no rollout found for thread id <id> (code -32600)

while a fresh chat on the same model worked. Two gaps, both as the issue described:
  1. `_looks_like_codex_resume_error` returned False for that wording (it looked for
     "not found" and "failed to resume", the message says "no rollout found" and
     "resume failed").
  2. An error that only appears on stderr (Codex exits before printing any JSON event)
     became a plain `error` without `resume_failed`, so the caller never rebuilt the
     context from the SQLite history.

Pinned, following the cases the issue proposed:
  - the issue's message, whether on stderr or in a JSON event, gets `resume_failed`;
  - only when this turn really resumes an existing thread, never on a new chat;
  - login, quota, network and model errors are not treated as a lost rollout, which
    would only cause a pointless retry.
  Rebuilding exactly once is the caller's job (`_consume_codex`, `_nuot_codex`): the
  rebuilt turn has no old thread, so it cannot loop.
"""

import _paths  # noqa: F401
import asyncio
import json
import sys
import tempfile

from claude_cli import CodexCLI, _looks_like_codex_resume_error

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

_fails = []

ISSUE = 'thread/resume failed: no rollout found for thread id 0199-abc (code -32600)'
OLD_THREAD = '0199-abc'
# Failures that only look similar; none of them means the rollout is missing.
NOT_A_LOST_ROLLOUT = (
    'Authentication token expired',
    '401 Unauthorized: please log in again before resuming the thread',
    "You've hit your usage limit. Try again later (session 3)",
    'stream error: network connection lost while loading thread',
    'model gpt-9 not found',
    "Codex lỗi (exit 1):\nerror: unexpected argument '--foo' found",
)


def check(name, cond, detail='') -> None:
    print(('ok   ' if cond else 'FAIL ') + name + ('' if cond else f'  [{detail!r}]'))
    if not cond:
        _fails.append(name)


def fake_codex_source(stderr_text, stdout_events):
    """Python source for a Codex stand-in: print some JSON events, write stderr, exit 1."""
    body = ['import json, sys']
    for event in stdout_events:
        body.append(f'print(json.dumps({json.dumps(event)}), flush=True)')
    body.append(f'sys.stderr.write({json.dumps(stderr_text + chr(10))})')
    body.append('sys.exit(1)')
    return '\n'.join(body)


def error_frames(stderr_text, session_id, stdout_events=()):
    source = fake_codex_source(stderr_text, stdout_events)
    cli = CodexCLI(cwd=tempfile.gettempdir())
    cli.session_id = session_id
    cli.cli_path = sys.executable
    cli._build_args = lambda: [sys.executable, '-c', source]

    async def collect():
        return [frame async for frame in cli.query('tiếp tục')]

    return [frame for frame in asyncio.run(collect()) if frame.get('type') == 'error']


# Part 1: the message classifier on its own.
check('câu lỗi của issue là mất rollout', _looks_like_codex_resume_error(ISSUE))
check('mẫu cũ vẫn nhận', _looks_like_codex_resume_error('Failed to resume: thread not found'))
for other_error in NOT_A_LOST_ROLLOUT:
    check(
        f'không coi là mất rollout: {other_error[:50]!r}',
        not _looks_like_codex_resume_error(other_error),
    )

# Part 2: through CodexCLI with a fake process.
frames = error_frames(ISSUE, OLD_THREAD)
check(
    'stderr-only: lỗi mất rollout gắn resume_failed',
    len(frames) == 1 and frames[0].get('resume_failed') is True,
    frames,
)
check(
    'stderr-only: vẫn giữ câu lỗi gốc để chẩn đoán',
    bool(frames) and 'no rollout found' in frames[0]['content'],
)

frames = error_frames(ISSUE, None)
check(
    'chat mới (không resume) thì không gắn cờ',
    len(frames) == 1 and not frames[0].get('resume_failed'),
    frames,
)

frames = error_frames('Error: 401 Unauthorized. Please log in.', OLD_THREAD)
check(
    'stderr-only: lỗi đăng nhập không gắn cờ',
    len(frames) >= 1 and not any(frame.get('resume_failed') for frame in frames),
    frames,
)

frames = error_frames('', OLD_THREAD, stdout_events=[{'type': 'error', 'message': ISSUE}])
check(
    'sự kiện JSON: lỗi mất rollout gắn resume_failed',
    any(frame.get('resume_failed') for frame in frames),
    frames,
)

print()
if _fails:
    print(f'ĐỎ {len(_fails)} mục: ' + ', '.join(_fails))
    sys.exit(1)
print('Tất cả xanh.')
