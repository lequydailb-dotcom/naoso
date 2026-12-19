"""Naota writes the hub profile into the same Codex home that Codex reads profiles from.

    python tests/run.py codex_profile_home      (no network)

On Windows the server starts with CODEX_HOME=<install>/engines/data/codex-home, and Codex looks
for profiles under $CODEX_HOME. Naota still put `naota.config.toml` in ~/.codex, so
`codex exec -p naota` saw no hub and Codex turns and team jobs had none of the Naota tools.

What this file confirms:
  1. without CODEX_HOME the profile path stays <home>/.codex, as it always was;
  2. with CODEX_HOME set the path follows it, and codex_profile() writes the file there;
  3. that folder is the one claude_cli.codex_env hands to every Codex process and the one
     plan_accounts.default_home copies from for an extra ChatGPT account.
"""

import _paths  # noqa: F401
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

SCRATCH = Path(tempfile.mkdtemp(prefix='naota-codex-profile-home-'))
FAKE_HOME = SCRATCH / 'home'
FAKE_HOME.mkdir()
os.environ.setdefault('NAOTA_STATE_DIR', str(SCRATCH / 'state'))
os.environ.pop('CODEX_HOME', None)
os.environ.update(USERPROFILE=str(FAKE_HOME), HOME=str(FAKE_HOME))

import claude_cli  # noqa: E402
import mcp_hub  # noqa: E402
import plan_accounts  # noqa: E402

failures = []
PROFILE_FILE = f'{mcp_hub.codex_profile_name()}.config.toml'
USUAL_HOME = FAKE_HOME / '.codex'
INSTALL_HOME = SCRATCH / 'install' / 'engines' / 'data' / 'codex-home'


def check(label, passed, shown=''):
    tail = f'  [{shown}]' if shown and not passed else ''
    print(f'{"ok   " if passed else "FAIL "}{label}{tail}')
    if not passed:
        failures.append(label)


def codex_home(value):
    """CODEX_HOME set to `value` for the duration of the block, restored afterwards."""
    return patch.dict(os.environ, {'CODEX_HOME': value})


path_now = mcp_hub.codex_profile_path()
check(
    'CODEX_HOME unset: the profile lives in <home>/.codex',
    path_now == USUAL_HOME / PROFILE_FILE,
    path_now,
)

with codex_home(str(INSTALL_HOME)):
    path_now = mcp_hub.codex_profile_path()
    check(
        'CODEX_HOME set: the profile lives in CODEX_HOME',
        path_now == INSTALL_HOME / PROFILE_FILE,
        path_now,
    )

    target = INSTALL_HOME / PROFILE_FILE
    written = mcp_hub.codex_profile('full')
    check('codex_profile() puts the file in CODEX_HOME', written and target.is_file())
    check('~/.codex no longer gets a copy', not (USUAL_HOME / PROFILE_FILE).exists())
    text = target.read_text(encoding='utf-8') if target.is_file() else ''
    check('the file has the hub entry in it', '[mcp_servers.naota]' in text)

    # Every Codex process and every extra account must agree on this folder.
    check(
        'codex_env points at the same folder',
        Path(claude_cli.codex_env()['CODEX_HOME']) == mcp_hub.codex_home_dir(),
    )
    account_source = plan_accounts.default_home('openai-oauth')
    check(
        'plan_accounts.default_home points at the same folder',
        account_source == mcp_hub.codex_home_dir(),
        account_source,
    )

with codex_home('  '):
    resolved = mcp_hub.codex_home_dir()
    check('a CODEX_HOME of only spaces is ignored', resolved == USUAL_HOME, resolved)

print()
if failures:
    print(f'{len(failures)} FAILED')
    raise SystemExit(1)
print('all ok')
