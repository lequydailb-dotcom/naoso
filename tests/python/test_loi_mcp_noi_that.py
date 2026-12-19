"""A stdio MCP that crashes must still show its LAST stderr line (the cause) to the user.

    python tests/run.py loi_mcp_noi_that     (no network)

Where this came from: the Google Sheets card died at import time because mcp 2.0 dropped
mcp.server.fastmcp. The whole explanation sat in one line at the end of stderr:

    ModuleNotFoundError: No module named 'mcp.server.fastmcp'

Nobody ever saw it. The error string was trimmed three times, always keeping the BEGINNING,
while a Python traceback puts its cause at the END. A single "File .../.cache/uv/..." frame is
about 135 characters, so the hub's old [:160] cut dropped the cause every time, not by bad luck.
On top of that a fixed hint ("check your key/URL") sent people off recreating keys for hours
when the key had been fine all along.

Three fixes are pinned here: (1) _err_tail keeps the tail, (2) the hub keeps the tail of the
message and swaps the hint when the signature is a dependency crash, (3) the catalog pins
mcp<2 for the package confirmed broken. A guard also stops blanket pinning: uvx cards that
already run on mcp 2.x must NOT get <2, or the same breakage comes back the other way round.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import sys

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

failed_checks = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failed_checks.append(name)


# Part 1: _err_tail must return the end of stderr, not the start.
import mcp_client  # noqa: E402

UV_CACHE_FRAME = (
    '  File "/home/naota/.cache/uv/archive-v0/SAthnrr9ruwms05D/lib/python3.12/'
    'site-packages/mcp_google_sheets/__init__.py", line 1, in <module>'
)
ROOT_CAUSE_LINE = "ModuleNotFoundError: No module named 'mcp.server.fastmcp'"

# Rebuild the real incident: thirty long frames, then the line that explains everything.
crashed = mcp_client.McpStdioSession('echo')
crashed._stderr.extend([UV_CACHE_FRAME] * 30)
crashed._stderr.append(ROOT_CAUSE_LINE)

stderr_tail = crashed._err_tail()
check(
    'CANARY: the root cause line at the bottom of the traceback survives _err_tail',
    ROOT_CAUSE_LINE in stderr_tail,
)
check(
    '_err_tail is length-capped so a full traceback never floods the message',
    len(stderr_tail) <= 950,
)
check(
    'the stderr buffer holds the whole 31-line traceback of the incident',
    len(crashed._stderr) == 31,
)

quiet = mcp_client.McpStdioSession('echo')
check('_err_tail is empty when nothing reached stderr', quiet._err_tail() == '')
quiet._stderr.append('   ')
check('_err_tail ignores whitespace-only lines', quiet._err_tail() == '')

# Part 2: the hub keeps the tail and picks its hint from the signature.
# Read against the source on purpose: the logic is inline in an async handler, and standing up
# a whole hub with a fake connection store is not worth it for one except block.
hub_source = (SERVER / 'mcp_hub.py').read_text(encoding='utf-8')

check(
    'CANARY: the hub no longer cuts the error with [:160] from the front',
    'str(e)[:160]' not in hub_source,
)
check('the hub keeps the END of the error text ([-400:])', 'detail[-400:]' in hub_source)
check('the hub spots a dependency crash by its signature', "'ModuleNotFoundError'" in hub_source)
check(
    'a dependency crash gets a version-pin hint instead of blaming the key',
    'KHÔNG phải key' in hub_source,
)
check(
    'ordinary errors keep the old key/URL hint',
    'Kiểm tra lại key/URL hoặc thử lại.' in hub_source,
)

# Part 3: when stdout closes, _rpc waits for stderr to drain before building the message.
client_source = (SERVER / 'mcp_client.py').read_text(encoding='utf-8')
drain_first = 'await self._await_stderr_drain()' in client_source and client_source.index(
    '_await_stderr_drain()'
) < client_source.index('process đóng stdout')
check('closed stdout waits for stderr to drain before raising', drain_first)

# Part 4: the catalog pins exactly where it must and nowhere else.
catalog = json.loads((ROOT / 'system' / 'mcp-catalog.json').read_text(encoding='utf-8'))
if isinstance(catalog, list):
    catalog_rows = catalog
else:
    catalog_rows = catalog.get('connectors') or catalog.get('items') or []
cards_by_id = {card['id']: card for card in catalog_rows}


def launch_args(card_id):
    return cards_by_id.get(card_id, {}).get('args') or []


def pins_old_mcp(card_id):
    args = launch_args(card_id)
    return '--with' in args and any('mcp<2' in arg for arg in args)


check(
    'CANARY: google-sheets pins mcp<2 (confirmed broken on mcp 2.x)',
    pins_old_mcp('google-sheets'),
)
# tiktok-ads used to be checked here for the same fault; its card moved to the store repo, so
# that check went with it. google-sheets stays in the app and reproduces the same bug.

# These packages are tested and healthy on mcp 2.x. Forcing mcp<2 onto them would create the
# very failure fixed above, only in reverse.
HEALTHY_ON_MCP2 = ('google-workspace', 'google-tasks', 'google-keep', 'notebooklm', 'google-ads')
for card_id in HEALTHY_ON_MCP2:
    if card_id not in cards_by_id:
        continue
    check(f'{card_id} is NOT pinned to mcp<2 (it runs fine on mcp 2.x)', not pins_old_mcp(card_id))

if failed_checks:
    print(f'\nFAIL {len(failed_checks)} muc: ' + ', '.join(failed_checks))
    sys.exit(1)
print('\nOK - test_loi_mcp_noi_that: tat ca pass')
