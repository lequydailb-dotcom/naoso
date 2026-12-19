"""Security fix of 2026-11-10: the MCP hub serves this machine alone, and reading files never leaks
the hub bearer.

    python tests/run.py hub_local_only

The hole: `/hub/mcp` skips the login check and relies on a single long-lived bearer. That bearer is
written into engine configs on disk, some of which sit inside a brain (`<brain>/.grok/config.toml`),
and `naota_read_file` used to return those files untouched. Anyone on the Internet holding the
bearer could then choose a permission level and a "brain" through request headers; picking the
state directory as the brain exposed `.sessions.json` for reading and `plugins/` for writing.

This file locks in three things:
  1. `/hub/mcp` turns away a caller from another machine before the bearer is even looked at;
  2. the X-Naota-Vault header may not point at the state directory, a code folder inside it, or a
     folder that contains it;
  3. `naota_read_file` masks the bearer in its output and refuses Naota's secret files.
The checks below run in the order 2, 3, 1 because the route test needs main imported last.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

SANDBOX = Path(tempfile.mkdtemp(prefix='naota-hub-local-'))
STATE_DIR = SANDBOX / 'state'
BRAINS_ROOT = SANDBOX / 'brains'
BRAIN = BRAINS_ROOT / 'Brain Default'
(BRAIN / '.grok').mkdir(parents=True, exist_ok=True)
(STATE_DIR / 'plugins').mkdir(parents=True, exist_ok=True)
os.environ['NAOTA_STATE_DIR'] = str(STATE_DIR)
os.environ['BRAINS_DIR'] = str(BRAINS_ROOT)
os.environ['NAOTA_SESSIONS_DB'] = str(SANDBOX / 'conversations.db')
os.environ.pop('NAOTA_ADMIN_PASSWORD', None)

import mcp_hub  # noqa: E402
import secret_guard  # noqa: E402

failed_names = []


def check(label, passed, detail=None):
    shown = '' if passed or detail is None else f'  [{detail}]'
    print(('ok   ' if passed else 'FAIL ') + label + shown)
    if not passed:
        failed_names.append(label)


HUB_TOKEN = mcp_hub.hub_token()
refused = mcp_hub.vault_header_refused

# Rule 2: which folders the X-Naota-Vault header may name.
check('a brain inside BRAINS_DIR is allowed', not refused(BRAIN))
check('the state directory is refused as a brain', refused(STATE_DIR))
check('a parent of the state directory is refused as a brain', refused(SANDBOX))
check('the filesystem root is refused as a brain', refused('/'))
check('the plugins folder inside the state directory is refused', refused(STATE_DIR / 'plugins'))
elsewhere = Path(tempfile.mkdtemp(prefix='naota-hub-local-other-'))
check('a brain stored somewhere else entirely (path:<folder>) is allowed', not refused(elsewhere))

vault_root, vault_source, rejected = mcp_hub.resolve_vault(str(STATE_DIR))
check(
    'resolve_vault ignores a header that names the state directory',
    vault_source != 'header'
    and vault_root != str(STATE_DIR.resolve())
    and rejected == str(STATE_DIR),
    (vault_root, vault_source, rejected),
)
vault_root, vault_source, rejected = mcp_hub.resolve_vault(str(BRAIN))
check(
    'resolve_vault still honours a header that names a real brain',
    vault_source == 'header' and vault_root == str(BRAIN.resolve()) and not rejected,
    (vault_root, vault_source, rejected),
)

# Putting BRAINS_DIR inside the state directory is a supported layout. The brains in it stay
# usable, but the BRAINS_DIR folder itself must still be refused.
nested_root = STATE_DIR / 'brains'
(nested_root / 'Shop').mkdir(parents=True, exist_ok=True)
os.environ['BRAINS_DIR'] = str(nested_root)
check(
    'a brain inside a BRAINS_DIR that lives under the state directory is allowed',
    not refused(nested_root / 'Shop'),
)
check('the nested BRAINS_DIR folder on its own is refused', refused(nested_root))
os.environ['BRAINS_DIR'] = str(BRAINS_ROOT)

# Rule 3: what naota_read_file hands back.
grok_config = (
    '[mcp_servers.naota]\nurl = "http://127.0.0.1:7777/hub/mcp"\n\n[mcp_servers.naota.headers]\n'
    f'Authorization = "Bearer {HUB_TOKEN}"\n'
)
(BRAIN / '.grok' / 'config.toml').write_text(grok_config, encoding='utf-8')
(BRAIN / 'note.md').write_text('plain note', encoding='utf-8')
(BRAIN / '.mcp_hub_full.json').write_text('{"x": 1}', encoding='utf-8')


async def read_through_tool(path, for_bot=False, mode='full'):
    _tools, routes = mcp_hub._builtin_tools(mode, str(BRAIN), for_bot=for_bot)
    return await routes['naota_read_file']['call']({'path': path})


def read_file(path, **options):
    return asyncio.run(read_through_tool(path, **options))


CALLERS = (('owner run', {}), ('customer bot', {'for_bot': True, 'mode': 'auto'}))
for caller, options in CALLERS:
    content = read_file('.grok/config.toml', **options)
    check(
        f'{caller}: the engine config comes back with the bearer masked',
        HUB_TOKEN not in content
        and 'hub token hidden' in content
        and 'mcp_servers.naota' in content,
        content[:200],
    )
check('a normal note is returned unchanged', read_file('note.md') == 'plain note')
content = read_file('.mcp_hub_full.json')
check(
    'the secret tripwire blocks a per-run hub config',
    '"x"' not in content and 'CHẶN' in content,
    content[:120],
)
check(
    'secret_guard recognises the per-run hub config names',
    secret_guard.check_text('cat /data/state/.mcp_hub_auto_ab12.json'),
)
check(
    'hide_hub_token does not touch unrelated text',
    mcp_hub.hide_hub_token('abc') == 'abc' and mcp_hub.hide_hub_token(None) is None,
)

# Rule 1: the /hub/mcp route itself.
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

LIST_TOOLS = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
WITH_BEARER = {'Authorization': f'Bearer {HUB_TOKEN}', 'X-Naota-Mode': 'full'}

from_internet = TestClient(main.app, base_url='http://localhost', client=('203.0.113.9', 40000))
from_this_host = TestClient(main.app, base_url='http://127.0.0.1:7777', client=('127.0.0.1', 40000))


def post_hub(client, headers):
    return client.post('/hub/mcp', json=LIST_TOOLS, headers=headers)


resp = post_hub(from_internet, WITH_BEARER)
check(
    'a remote caller is refused with 403 even with the bearer',
    resp.status_code == 403,
    resp.status_code,
)
resp = post_hub(from_internet, {**WITH_BEARER, 'X-Naota-Vault': str(STATE_DIR)})
check('nor can it pick the state directory as its brain', resp.status_code == 403, resp.status_code)
resp = post_hub(from_this_host, {**WITH_BEARER, 'X-Forwarded-For': '203.0.113.9'})
check(
    'a request forwarded by a local tunnel or proxy is refused with 403',
    resp.status_code == 403,
    resp.status_code,
)
resp = post_hub(from_this_host, {'Authorization': 'Bearer wrong'})
check('a local caller without the right bearer gets 401', resp.status_code == 401, resp.status_code)
resp = post_hub(from_this_host, {**WITH_BEARER, 'X-Naota-Vault': str(BRAIN)})
check(
    'a local engine presenting the bearer gets an answer',
    resp.status_code == 200 and 'result' in resp.json(),
    resp.text[:200],
)

if failed_names:
    print(f'\nFAIL - {len(failed_names)}: ' + ', '.join(failed_names))
    sys.exit(1)
print('\nOK - test_hub_local_only')
