"""Codex has to find its home folder even when Windows refuses to report one.

    python tests/run.py codex_home_env      (no network)

The Windows failure: every ChatGPT turn ended with "Codex lỗi (exit 1): WARNING: proceeding,
even though we could not create PATH aliases: Could not find home directory". Codex looks up
home through `dirs::home_dir()`, which on Windows asks the user-profile API and ignores
USERPROFILE. With a damaged or temporary profile Codex sees nothing, while Naota (reading
USERPROFILE/HOME) still sees the ChatGPT login. The fix: Naota always passes CODEX_HOME.

Covered below:
  1. codex_env points CODEX_HOME at <home>/.codex and creates that folder, because Codex
     canonicalizes the path and needs it to exist.
  2. A CODEX_HOME chosen by the user is respected.
  3. If Naota cannot work out home either, nothing is added.
  4. CodexCLI.query really forwards it: a fake Codex that fails like the customer's when
     CODEX_HOME is missing answers normally.
  5. The home-folder failure is explained in plain words, with Codex's raw lines kept.
  6. The other places that start Codex (model list, ChatGPT Live app-server) get the same env.
"""

import _paths  # noqa: F401
import asyncio
import contextlib
import os
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix='naota-codexhome-env-'))
os.environ.setdefault('NAOTA_STATE_DIR', str(TMP / 'state'))
os.environ.pop('CODEX_HOME', None)
HOME = TMP / 'home'
HOME.mkdir()
os.environ['USERPROFILE'] = str(HOME)
os.environ['HOME'] = str(HOME)

import claude_cli  # noqa: E402
from claude_cli import CodexCLI  # noqa: E402

EXPECTED_CODEX_HOME = str(HOME / '.codex')
_fails = []

# A stand-in for Codex: without CODEX_HOME it dies with the customer's exact stderr,
# with it it answers with the folder it was given.
FAKE_CODEX = """import json, os, sys
h = os.environ.get('CODEX_HOME')
if not h:
    sys.stderr.write('WARNING: proceeding, even though we could not create PATH aliases: '
                     'Could not find home directory\\n')
    sys.stderr.write('Error: Could not find home directory\\n')
    sys.exit(1)
print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'home=' + h}}), flush=True)
print(json.dumps({'type': 'turn.completed', 'usage': {}}), flush=True)
"""


def check(name, cond, extra='') -> None:
    detail = ('  [' + str(extra) + ']') if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        _fails.append(name)


@contextlib.contextmanager
def home_unknown():
    """Make Naota itself unable to tell where home is."""
    real_lookup = claude_cli._home_dir
    claude_cli._home_dir = lambda: Path('')
    try:
        yield
    finally:
        claude_cli._home_dir = real_lookup


def run_fake_turn():
    cli = CodexCLI(cwd=str(TMP))
    cli.cli_path = sys.executable
    cli._build_args = lambda: [sys.executable, '-c', FAKE_CODEX]

    async def gather_events():
        return [event async for event in cli.query('hi')]

    return asyncio.run(gather_events())


def spawn_recorder(seen, label):
    """A popen stand-in that notes the CODEX_HOME it was handed, then aborts the spawn."""

    def fake_popen(argv, **kwargs) -> None:
        seen[label] = (kwargs.get('env') or {}).get('CODEX_HOME')
        raise OSError('stop here')

    return fake_popen


# 1. Derived from Naota's own idea of home, with the folder created.
spawn_env = claude_cli.codex_env()
check(
    'codex_env sets CODEX_HOME = <home>/.codex',
    spawn_env.get('CODEX_HOME') == EXPECTED_CODEX_HOME,
    spawn_env.get('CODEX_HOME'),
)
check('the folder exists so Codex can canonicalize it', (HOME / '.codex').is_dir())
check("codex_env does not touch the server's own environment", 'CODEX_HOME' not in os.environ)
check(
    'the rest of the environment is carried over',
    spawn_env.get('NAOTA_STATE_DIR') == os.environ['NAOTA_STATE_DIR'],
)

# 2. The user's own choice wins.
user_choice = str(TMP / 'custom')
os.environ['CODEX_HOME'] = user_choice
check('a CODEX_HOME the user set is kept', claude_cli.codex_env().get('CODEX_HOME') == user_choice)
os.environ.pop('CODEX_HOME')

# 3. Nothing to offer when Naota is blind too.
with home_unknown():
    check('unknown home adds no CODEX_HOME', 'CODEX_HOME' not in claude_cli.codex_env())

# 4. The real spawn path forwards it.
events = run_fake_turn()
final = next((event for event in events if event.get('type') == 'final'), {})
errors = [event for event in events if event.get('type') == 'error']
check(
    'Codex answers when Windows hides home (CODEX_HOME passed)',
    final.get('content') == 'home=' + EXPECTED_CODEX_HOME and not errors,
    (final, errors),
)

# 5. Same fake Codex with no home anywhere: the user must get a readable error.
with home_unknown():
    events = run_fake_turn()
error_text = next((event.get('content') for event in events if event.get('type') == 'error'), '')
check(
    'home failure explained in plain words',
    'Codex không tìm thấy thư mục người dùng' in error_text
    or 'Codex could not find the user folder' in error_text,
    error_text,
)
check(
    'raw Codex line kept for diagnosis', 'Could not find home directory' in error_text, error_text
)

# Any other failure keeps the original wording.
check(
    'other exits keep the old message',
    claude_cli.codex_error_text(2, ['error: unexpected argument'])
    == 'Codex lỗi (exit 2):\nerror: unexpected argument',
)

# 6. The other spawn sites.
import codex_models  # noqa: E402
import codex_realtime  # noqa: E402

spawned_with = {}
codex_models.list_models(
    timeout=1, cli_path='codex-fake', popen_factory=spawn_recorder(spawned_with, 'models')
)
check(
    'model list spawn gets CODEX_HOME',
    spawned_with.get('models') == EXPECTED_CODEX_HOME,
    spawned_with,
)

live_server = codex_realtime.AppServer(
    'codex-fake', popen_factory=spawn_recorder(spawned_with, 'live')
)
try:
    live_server._spawn()
except OSError:
    pass
check(
    'ChatGPT Live app-server gets CODEX_HOME',
    spawned_with.get('live') == EXPECTED_CODEX_HOME,
    spawned_with,
)

print()
if _fails:
    print(f'{len(_fails)} FAIL')
    sys.exit(1)
print('TẤT CẢ OK')
