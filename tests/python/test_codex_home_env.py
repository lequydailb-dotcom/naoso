"""Codex must still find its home folder on a Windows machine that will not say where it is.

    python tests/run.py codex_home_env      (no network)

The customer saw every ChatGPT turn fail with "Codex lỗi (exit 1): WARNING: proceeding, even
though we could not create PATH aliases: Could not find home directory". Codex asks
`dirs::home_dir()`, which on Windows queries the user-profile API and never reads USERPROFILE.
On a broken or temporary profile that API returns nothing, yet Naota (which reads USERPROFILE
or HOME) can still see the ChatGPT login. So Naota now always hands Codex a CODEX_HOME.

What is checked:
  1. codex_env sets CODEX_HOME to <home>/.codex and makes the folder, since Codex resolves the
     path and fails if it is missing;
  2. a CODEX_HOME the user picked is left alone;
  3. when Naota cannot find home either, no CODEX_HOME is invented;
  4. CodexCLI.query passes it through: a stand-in Codex that fails the customer's way without
     CODEX_HOME answers normally;
  5. the home failure reaches the user in plain words, raw Codex lines included;
  6. the model list and the ChatGPT Live app-server start Codex with the same variable.
"""

import _paths  # noqa: F401
import asyncio
import contextlib
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

SCRATCH = Path(tempfile.mkdtemp(prefix='naota-codexhome-env-'))
FAKE_HOME = SCRATCH / 'home'
FAKE_HOME.mkdir()
os.environ.setdefault('NAOTA_STATE_DIR', str(SCRATCH / 'state'))
os.environ.pop('CODEX_HOME', None)
for home_variable in ('USERPROFILE', 'HOME'):
    os.environ[home_variable] = str(FAKE_HOME)

import claude_cli  # noqa: E402
from claude_cli import CodexCLI  # noqa: E402

WANTED = str(FAKE_HOME / '.codex')
failures = []

# Plays Codex: with no CODEX_HOME it writes the customer's stderr and exits 1, otherwise it
# answers with the folder it received.
STAND_IN_CODEX = r"""import json, os, sys
home = os.environ.get('CODEX_HOME')
if home:
    reply = {'type': 'agent_message', 'text': 'home=' + home}
    print(json.dumps({'type': 'item.completed', 'item': reply}), flush=True)
    print(json.dumps({'type': 'turn.completed', 'usage': {}}), flush=True)
else:
    sys.stderr.write('WARNING: proceeding, even though we could not create PATH aliases: '
                     'Could not find home directory\n')
    sys.stderr.write('Error: Could not find home directory\n')
    sys.exit(1)
"""


def check(label, passed, shown='') -> None:
    tail = f'  [{shown}]' if shown and not passed else ''
    print(f'{"ok   " if passed else "FAIL "}{label}{tail}')
    if not passed:
        failures.append(label)


def naota_blind_to_home():
    """Naota's own home lookup comes back empty while this is active."""
    return patch.object(claude_cli, '_home_dir', lambda: Path(''))


def stand_in_turn():
    cli = CodexCLI(cwd=str(SCRATCH))
    cli.cli_path = sys.executable
    cli._build_args = lambda: [sys.executable, '-c', STAND_IN_CODEX]

    async def collect():
        return [frame async for frame in cli.query('hi')]

    return asyncio.run(collect())


def of_type(frames, kind):
    return [frame for frame in frames if frame.get('type') == kind]


class SpawnSpy:
    """Takes the place of Popen: remembers the CODEX_HOME it got, then stops the start."""

    def __init__(self):
        self.seen = {}

    def factory(self, label):
        def refuse_to_start(argv, **kwargs) -> None:
            self.seen[label] = (kwargs.get('env') or {}).get('CODEX_HOME')
            raise OSError('stop here')

        return refuse_to_start


# 1. Built from Naota's view of home, folder included.
child_env = claude_cli.codex_env()
check(
    'codex_env puts CODEX_HOME at <home>/.codex',
    child_env.get('CODEX_HOME') == WANTED,
    child_env.get('CODEX_HOME'),
)
check('the .codex folder now exists for Codex to resolve', (FAKE_HOME / '.codex').is_dir())
check('the server process itself gets no CODEX_HOME', 'CODEX_HOME' not in os.environ)
check(
    'every other variable is copied into the child env',
    child_env.get('NAOTA_STATE_DIR') == os.environ['NAOTA_STATE_DIR'],
)

# 2. A value set by the user stays.
picked = str(SCRATCH / 'custom')
with patch.dict(os.environ, {'CODEX_HOME': picked}):
    check(
        'a user-set CODEX_HOME is not overwritten',
        claude_cli.codex_env().get('CODEX_HOME') == picked,
    )

# 3. Naota has no idea either, so nothing is added.
with naota_blind_to_home():
    check('no home known, no CODEX_HOME added', 'CODEX_HOME' not in claude_cli.codex_env())

# 4. The real start path hands it over.
frames = stand_in_turn()
final = next(iter(of_type(frames, 'final')), {})
errors = of_type(frames, 'error')
check(
    'Codex answers although Windows hides home (CODEX_HOME was passed)',
    final.get('content') == 'home=' + WANTED and not errors,
    (final, errors),
)

# 5. The same stand-in with no home anywhere: the user needs an error they can read.
with naota_blind_to_home():
    frames = stand_in_turn()
error_text = next((frame.get('content') for frame in of_type(frames, 'error')), '')
check(
    'the home failure is put in plain words',
    'Codex không tìm thấy thư mục người dùng' in error_text
    or 'Codex could not find the user folder' in error_text,
    error_text,
)
check(
    'the raw Codex line stays for diagnosis',
    'Could not find home directory' in error_text,
    error_text,
)

# Any other exit keeps the wording it always had.
check(
    'an unrelated exit keeps the old message',
    claude_cli.codex_error_text(2, ['error: unexpected argument'])
    == 'Codex lỗi (exit 2):\nerror: unexpected argument',
)

# 6. The other places that start Codex.
import codex_models  # noqa: E402
import codex_realtime  # noqa: E402

spy = SpawnSpy()
codex_models.list_models(timeout=1, cli_path='codex-fake', popen_factory=spy.factory('models'))
check('the model list start passes CODEX_HOME', spy.seen.get('models') == WANTED, spy.seen)

live = codex_realtime.AppServer('codex-fake', popen_factory=spy.factory('live'))
with contextlib.suppress(OSError):
    live._spawn()
check(
    'the ChatGPT Live app-server start passes CODEX_HOME', spy.seen.get('live') == WANTED, spy.seen
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('TẤT CẢ OK')
