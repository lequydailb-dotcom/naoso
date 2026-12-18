"""Fetching the LIVE Claude model list for the anthropic-cli provider. Run by hand or in CI:

    python tests/run.py claude_models

Offline: only the alias derivation and the fallback when there is no API key are
exercised.

Reading credentials is no longer tested here because that code is gone: Naota
stopped reading Claude Code's OAuth token (Anthropic forbids using a
Free/Pro/Max plan token outside Claude Code and Claude.ai; see
server/claude_auth.py). The only source left for the live list is
`anthropic_api_key`. Section 3 is a regression canary: the moment someone puts a
credential-reading path back into this module, the test fails.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import asyncio
import sys


import claude_models as cm  # noqa: E402

_failed_names = []


def check(name, cond) -> None:
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failed_names.append(name)


# Section 1: aliases derived from a live id list.
LIVE_IDS = [
    'claude-opus-5',
    'claude-sonnet-5',
    'claude-fable-5',
    'claude-opus-4-8',
    'claude-haiku-4-5-20251001',
    'claude-opus-4-1-20250805',
]
derived = cm.aliases(LIVE_IDS)
check('aliases cover every model family', derived == ['opus', 'sonnet', 'fable', 'haiku'])
check('aliases have no duplicates', len(derived) == len(set(derived)))
check('unknown ids are ignored', cm.aliases(['gpt-4o', 'claude', 'claude-', 'x-opus-5']) == [])

# Section 2: no API key returns None, so the caller keeps the static catalog.
# This is the NORMAL path, not an error: most users run on a subscription and
# have no API key. The four aliases in config.py always point at the newest
# release, so the picker still works.
check('no key -> None', asyncio.run(cm.fetch_models('')) is None)
check('a key of only spaces is no key', asyncio.run(cm.fetch_models('   ')) is None)

# Section 3, CANARY: the module must never read the user's credentials.
# Match on CODE tokens, not prose: the module docstring still names the
# credential file and the word "OAuth" while explaining why the old path was
# removed, so a prose match would fail on that explanation. None of the strings
# below can appear inside a Vietnamese sentence.
module_src = (SERVER / 'claude_models.py').read_text(encoding='utf-8')
CREDENTIAL_CODE = (
    'subprocess',
    'read_text(',
    'os.getenv(',
    'Path.home()',
    '"Authorization"',
    'claudeAiOauth',
    'find-generic-password',
)
for token in CREDENTIAL_CODE:
    check(f'CANARY: no credential-reading code left ({token!r})', token not in module_src)
check('CANARY: no oauth_token function left', not hasattr(cm, 'oauth_token'))
public_functions = sorted(
    name for name in vars(cm) if not name.startswith('_') and callable(getattr(cm, name))
)
check(
    'CANARY: the module has exactly two public functions',
    public_functions == ['aliases', 'fetch_models'],
)
check('authentication is by x-api-key only', 'x-api-key' in module_src)

print()
if _failed_names:
    print(f'{len(_failed_names)} test HỎNG: ' + ', '.join(_failed_names))
    sys.exit(1)
print('Tất cả test claude_models đã qua.')
