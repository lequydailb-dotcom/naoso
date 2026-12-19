"""A brain whose name has accents keeps the hub's tools on every engine.

Whatever writes the X-Naota-Vault header has to send an ASCII value that the hub can map back
to the brain. Header values are ASCII only: given a raw accented path ("Công việc IEG"), Claude
Code dropped the entire naota MCP server, and the owner's chats and background runs lost every
hub tool. Only the Codex override used to encode the value; the Claude and Antigravity config
files, the Grok and Antigravity hub entries of owner chats and the Grok and Antigravity
background engines all sent it raw. The final check keeps any new writer from bypassing the
shared helper.

    python tests/run.py vault_header_encoding
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import re
import tempfile
import types
from pathlib import Path
from unittest.mock import patch

WORK_DIR = Path(tempfile.mkdtemp(prefix='naota-vault-header-'))
os.environ.setdefault('NAOTA_STATE_DIR', str(WORK_DIR / 'state'))
os.environ.setdefault('NAOTA_SESSIONS_DB', str(WORK_DIR / 'conversations.db'))
(WORK_DIR / 'state').mkdir(parents=True, exist_ok=True)

import main  # noqa: E402
import mcp_hub  # noqa: E402
import aux_engine  # noqa: E402
import grok_cli  # noqa: E402
import antigravity_cli  # noqa: E402

failures = []


def check(label, passed, detail=''):
    shown = f'  [{str(detail)[:300]}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + shown)
    if not passed:
        failures.append(label)


ACCENTED_BRAIN = WORK_DIR / 'brains' / 'Công việc IEG'
PLAIN_BRAIN = WORK_DIR / 'brains' / 'My Journal'
for folder in (ACCENTED_BRAIN, PLAIN_BRAIN):
    folder.mkdir(parents=True, exist_ok=True)


def check_header(where, value, folder=ACCENTED_BRAIN):
    """The value must be ASCII and resolve back to `folder` through the hub."""
    check(f'{where}: the header value is ASCII', isinstance(value, str) and value.isascii(), value)
    root, source, broken = mcp_hub.resolve_vault(value)
    check(
        f'{where}: the hub maps it back to the brain',
        root == str(folder.resolve()) and source == 'header' and not broken,
        (root, source, broken),
    )


def vault_header_of(entry):
    return ((entry or {}).get('headers') or {}).get('X-Naota-Vault')


def naota_server_in(config_path):
    return json.loads(Path(config_path).read_text(encoding='utf-8'))['mcpServers']['naota']


# The helper itself.
check(
    'an ASCII brain path is sent unchanged',
    mcp_hub.vault_header_value(str(PLAIN_BRAIN)) == str(PLAIN_BRAIN.resolve()),
)
check(
    'CANARY: the accented brain path really is not ASCII',
    not str(ACCENTED_BRAIN.resolve()).isascii(),
)
check_header('vault_header_value', mcp_hub.vault_header_value(str(ACCENTED_BRAIN)))

# The CLI settings writers are swapped for recorders so each hub entry can be inspected.
written_hub = {}
with (
    patch.object(mcp_hub, '_has_connections', lambda: True),
    patch.object(main, '_hub_enabled', lambda: True),
    patch.object(
        grok_cli, 'ghi_mcp_settings', lambda root, hub: written_hub.__setitem__('grok', hub)
    ),
    patch.object(
        antigravity_cli, 'ghi_mcp_settings', lambda root, hub: written_hub.__setitem__('agy', hub)
    ),
):
    # Claude Code config file (owner chats, bots and background runs on the Claude engine).
    accented_config = mcp_hub.claude_config_path('full', str(ACCENTED_BRAIN))
    check_header(
        'claude_config_path', naota_server_in(accented_config)['headers'].get('X-Naota-Vault')
    )
    plain_config = mcp_hub.claude_config_path('full', str(PLAIN_BRAIN))
    check('claude_config_path: each brain still gets its own file', accented_config != plain_config)

    # Antigravity's per-brain config file.
    agy_config = mcp_hub.antigravity_config_path('full', str(ACCENTED_BRAIN))
    check_header('antigravity_config_path', vault_header_of(naota_server_in(agy_config)))

    # Hub entries that owner chats hand to Grok and Antigravity.
    main._apply_grok_hub(types.SimpleNamespace(cwd=None), str(ACCENTED_BRAIN), 'full')
    check_header('_apply_grok_hub', vault_header_of(written_hub.get('grok')))
    agy_cli = types.SimpleNamespace(cwd=None)
    main._apply_antigravity_hub(agy_cli, str(ACCENTED_BRAIN), 'full')
    check_header('_apply_antigravity_hub', vault_header_of(written_hub.get('agy')))
    check_header(
        '_apply_antigravity_hub: the entry handed to agy acp',
        vault_header_of(getattr(agy_cli, 'hub_entry', None)),
    )

    # Grok and Antigravity as background engines.
    written_hub.clear()
    background_owner = types.SimpleNamespace(
        naota_vault=str(ACCENTED_BRAIN),
        cwd=str(ACCENTED_BRAIN),
        tag='aux',
        system_prompt=None,
        naota_mode='full',
    )
    aux_engine._build_grok({}, background_owner, 'full', 'aux')
    check_header('aux_engine._build_grok', vault_header_of(written_hub.get('grok')))
    aux_engine._build_antigravity({}, background_owner, 'full', 'aux')
    check_header('aux_engine._build_antigravity', vault_header_of(written_hub.get('agy')))

# The Codex override was already encoded; it now goes through the same helper.
codex_override = mcp_hub.codex_vault_override(str(ACCENTED_BRAIN))
override_value = codex_override.split('=', 1)[1].strip().strip('"').replace('\\\\', '\\')
check_header('codex_vault_override', override_value)

# Scan server/ for any line that assigns the header without one of the two helpers.
HEADER_ASSIGNMENT = re.compile(r"""["']X-Naota-Vault["'](?:\]\s*=(?!=)|\s*:)\s*(.+)""")
SAFE_HELPERS = ('vault_header_value(', 'encode_vault_header(')
unencoded_writers = []
for source_file in sorted(SERVER.rglob('*.py')):
    for line_no, line in enumerate(source_file.read_text(encoding='utf-8').splitlines(), 1):
        found = HEADER_ASSIGNMENT.search(line)
        if found and not any(helper in found.group(1) for helper in SAFE_HELPERS):
            unencoded_writers.append(f'{source_file.relative_to(SERVER)}:{line_no}')
check(
    'every X-Naota-Vault writer in server/ goes through vault_header_value or encode_vault_header',
    not unencoded_writers,
    unencoded_writers,
)

print()
if failures:
    print(f'FAILED: {len(failures)}')
    raise SystemExit(1)
print('ALL PASS')
