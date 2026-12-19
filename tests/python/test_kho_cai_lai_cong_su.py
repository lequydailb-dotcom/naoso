"""An agent from the Store can always come back: rename, delete, uninstall, install again.

    python tests/run.py kho_cai_lai_cong_su

No network, no real brain, no real STATE_DIR.

What was reported: install an agent from the Store, then rename or delete it on the Partners
page. After a delete the Store still read "Installed"; after Uninstall + Install the agent never
reappeared. Both causes are guarded here end to end through the real installer:

1. Install silently skipped any item whose name already existed in the brain while the pack's
   ledger did not know it (the user's renamed copy, which uninstall keeps on purpose). Now the
   pack's copy is placed next to it under a free name, and the result names it.
2. The Store's "installed" state came only from the install ledger. A pack made only of brain
   items, all of them deleted, now reads as not installed, so its card offers Install.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import asyncio
import io
import json
import os
import tempfile
import zipfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-kho-cai-lai-')

import pack_install  # noqa: E402
import pack_vault  # noqa: E402
from routes import packs as packs_route  # noqa: E402

fails = []


def check(label, passed, detail=''):
    note = ('  [' + str(detail)[:300] + ']') if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        fails.append(label)


PACK_ID = 'acme.soul'
MANIFEST = f"""format: naota-pack
spec: 1
id: {PACK_ID}
version: 1.0.0
name: {{vi: "Linh hồn", en: "Soul"}}
description: {{vi: "Thử"}}
compat: {{app: ">=0.1.0"}}
provides:
  agents: [vu]
"""
AGENT_FILE = '---\ntype: agent\nname: Linh Hồn Vũ\nslug: vu\nrole: CSKH\n---\nBạn là Vũ.\n'
CATALOG_ENTRY = {'id': PACK_ID, 'kind': 'agent', 'provides': {'agents': ['vu']}}
NEW_STRINGS = (
    'store.removed_from_brain',
    'store.installed_renamed.title',
    'store.installed_renamed.body',
    'store.installed_renamed.row',
)


def pack_zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr(f'{PACK_ID}/naota-pack.yaml', MANIFEST)
        archive.writestr(f'{PACK_ID}/agents/vu.md', AGENT_FILE)
    return buffer.getvalue()


def install(brain: Path) -> dict:
    inspected = pack_install.soi(pack_zip(), 'soul.zip')
    assert inspected.get('ok'), inspected
    return pack_install.cai(inspected['staging_id'], inspected['sha256'], brain_root=str(brain))


def uninstall() -> dict:
    return asyncio.run(pack_install.go(PACK_ID))


def store_says_installed() -> bool:
    ledger_row = pack_install.doc_so().get(PACK_ID)
    return bool(ledger_row) and not packs_route._gone_from_brain(PACK_ID, ledger_row, CATALOG_ENTRY)


def vault_report(result):
    return result.get('vault') or {}


brain = Path(tempfile.mkdtemp(prefix='naota-kho-brain-'))
agents = brain / 'agents'
original = agents / 'vu.md'
pack_copy = agents / 'vu-2.md'

# == Delete in the app, then install again ==
result = install(brain)
check('install puts the agent in the brain', result.get('ok') and original.is_file(), result)
check('and the Store says installed', store_says_installed())

original.unlink()
check(
    'after deleting the agent in the app the Store no longer says installed',
    not store_says_installed(),
)
result = install(brain)
check(
    'Install from that card puts it back under its name',
    original.is_file() and not vault_report(result).get('doi_ten'),
    result.get('vault'),
)
check('and the Store says installed again', store_says_installed())

# == Rename in the app, uninstall, install again ==
original.write_text(
    original.read_text(encoding='utf-8').replace('name: Linh Hồn Vũ', 'name: Bống'),
    encoding='utf-8',
)
removal = uninstall()
check(
    'uninstall keeps the renamed copy',
    original.is_file() and vault_report(removal).get('giu_lai') == ['agents/vu'],
    removal,
)
check('and the Store no longer lists it as installed', PACK_ID not in pack_install.doc_so())
result = install(brain)
renamed = vault_report(result).get('doi_ten') or []
check(
    "install again adds the pack's agent under a new name",
    pack_copy.is_file() and [item.get('slug') for item in renamed] == ['vu-2'],
    result.get('vault'),
)
check("the user's renamed agent is untouched", 'name: Bống' in original.read_text(encoding='utf-8'))
copy_text = pack_copy.read_text(encoding='utf-8')
check("the new copy is the pack's original", 'name: Linh Hồn Vũ' in copy_text)
check('its frontmatter slug matches its file name', 'slug: vu-2' in copy_text)
check('the Store says installed', store_says_installed())

# == Packs the brain check must never flip ==
check(
    'a pack that brings a connector is never flipped by the brain',
    not packs_route._gone_from_brain(PACK_ID, {'connectors': ['x']}, CATALOG_ENTRY),
)
check(
    'a pack that provides no brain items is never flipped',
    not packs_route._gone_from_brain('acme.none', {}, {'provides': {}}),
)

# == The dashboard side ==
store_script = (DASHBOARD / 'packs.js').read_text(encoding='utf-8')
translations = [
    json.loads((DASHBOARD / 'i18n' / f'{language}.json').read_text(encoding='utf-8'))
    for language in ('vi', 'en')
]
check(
    'the card explains why it offers Install again',
    "tw('store.removed_from_brain')" in store_script
    and 'removed_from_brain' in (SERVER / 'routes' / 'packs.py').read_text(encoding='utf-8'),
)
check(
    'after install a renamed item is named on screen',
    'announceRenames(d, result)' in store_script
    and "tw('store.installed_renamed.row'" in store_script,
)
check(
    'both languages carry the new strings',
    all(all(key in table for table in translations) for key in NEW_STRINGS),
)

main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
delete_start = main_source.index('async def delete_workflow(')
check(
    'workflow delete rejects a path-like slug',
    'valid_file_slug(slug)' in main_source[delete_start : delete_start + 600],
)

if fails:
    raise SystemExit(f'FAIL - test_kho_cai_lai_cong_su: {len(fails)} lỗi: {fails}')
print('PASS test_kho_cai_lai_cong_su')
