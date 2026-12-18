"""The hub profile is written into the Codex home that Codex actually reads.

    python tests/run.py codex_profile_home      (no network)

On Windows the server runs with CODEX_HOME=<install>/engines/data/codex-home and Codex reads its
profiles from $CODEX_HOME, yet Naota wrote `naota.config.toml` into ~/.codex. `codex exec -p naota`
then found no hub, so Codex turns and team jobs saw none of Naota's tools.

Checks:
  1. With no CODEX_HOME the profile goes to <home>/.codex, as before.
  2. With CODEX_HOME set the profile goes there, and codex_profile() really writes it there.
  3. That folder equals claude_cli.codex_env (what every Codex spawn receives) and
     plan_accounts.default_home (where an extra ChatGPT account copies its profile from).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix='naota-codex-profile-home-'))
os.environ.setdefault('NAOTA_STATE_DIR', str(TMP / 'state'))
os.environ.pop('CODEX_HOME', None)
USER_HOME = TMP / 'home'
USER_HOME.mkdir()
for variable in ('USERPROFILE', 'HOME'):
    os.environ[variable] = str(USER_HOME)

import claude_cli  # noqa: E402
import mcp_hub  # noqa: E402
import plan_accounts  # noqa: E402

failures = []


def check(label, passed, extra=''):
    detail = f'  [{extra}]' if extra and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        failures.append(label)


profile_file = mcp_hub.codex_profile_name() + '.config.toml'
default_codex_home = USER_HOME / '.codex'

# 1. Default location: <home>/.codex.
check(
    'no CODEX_HOME: profile in <home>/.codex',
    mcp_hub.codex_profile_path() == default_codex_home / profile_file,
    mcp_hub.codex_profile_path(),
)

# 2. CODEX_HOME set: the profile follows it.
install_home = TMP / 'install' / 'engines' / 'data' / 'codex-home'
os.environ['CODEX_HOME'] = str(install_home)
check(
    'CODEX_HOME set: profile in CODEX_HOME',
    mcp_hub.codex_profile_path() == install_home / profile_file,
    mcp_hub.codex_profile_path(),
)
written_profile = install_home / profile_file
wrote = mcp_hub.codex_profile('full')
check('codex_profile() writes the file into CODEX_HOME', wrote and written_profile.is_file())
check('nothing is written to ~/.codex any more', not (default_codex_home / profile_file).exists())
profile_text = written_profile.read_text(encoding='utf-8') if written_profile.is_file() else ''
check('the written profile carries the hub entry', '[mcp_servers.naota]' in profile_text)

# 3. The same folder every Codex spawn uses, and the source extra accounts copy from.
check(
    'same folder as codex_env',
    Path(claude_cli.codex_env()['CODEX_HOME']) == mcp_hub.codex_home_dir(),
)
check(
    'same folder as plan_accounts.default_home',
    plan_accounts.default_home('openai-oauth') == mcp_hub.codex_home_dir(),
    plan_accounts.default_home('openai-oauth'),
)
os.environ['CODEX_HOME'] = '  '
check(
    'a blank CODEX_HOME is ignored',
    mcp_hub.codex_home_dir() == default_codex_home,
    mcp_hub.codex_home_dir(),
)
os.environ.pop('CODEX_HOME', None)

print()
if failures:
    print(f'{len(failures)} FAILED')
    raise SystemExit(1)
print('all ok')
