"""A Store agent can always be brought back, whether it was renamed, deleted or uninstalled.

    python tests/run.py kho_cai_lai_cong_su

Runs offline, against a throwaway brain and a throwaway STATE_DIR.

The report: install an agent from the Store, then rename or delete it on the Partners page.
After a delete the Store card still said "Installed"; after Uninstall and Install the agent did
not come back. Both causes are covered here end to end, through the real installer:

1. Install quietly skipped any item whose name was already taken in the brain but unknown to the
   pack's ledger (that is the user's renamed copy, which uninstall keeps on purpose). The pack's
   copy now goes in beside it under a free name, and the result says which name.
2. "Installed" on the Store came from the install ledger alone. A pack made only of brain items
   that have all been deleted now shows as not installed, so its card offers Install again.
"""

from _paths import DASHBOARD  # noqa: E402
from _paths import SERVER  # noqa: E402
import asyncio
import io
import json
import os
import tempfile
import zipfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-kho-cai-lai-')

import pack_install  # noqa: E402
import pack_vault  # noqa: E402,F401
from routes import packs as packs_route  # noqa: E402

failures = []


def check(label, passed, detail=''):
    suffix = f'  [{str(detail)[:300]}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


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
AGENT_MARKDOWN = '---\ntype: agent\nname: Linh Hồn Vũ\nslug: vu\nrole: CSKH\n---\nBạn là Vũ.\n'
CATALOG_ENTRY = {'id': PACK_ID, 'kind': 'agent', 'provides': {'agents': ['vu']}}
NEW_I18N_KEYS = (
    'store.removed_from_brain',
    'store.installed_renamed.title',
    'store.installed_renamed.body',
    'store.installed_renamed.row',
)


def build_pack_zip():
    """The pack as the Store would download it: one manifest and one agent file."""
    archive_bytes = io.BytesIO()
    with zipfile.ZipFile(archive_bytes, 'w') as archive:
        archive.writestr(f'{PACK_ID}/naota-pack.yaml', MANIFEST)
        archive.writestr(f'{PACK_ID}/agents/vu.md', AGENT_MARKDOWN)
    return archive_bytes.getvalue()


def install_into(brain_dir):
    inspection = pack_install.soi(build_pack_zip(), 'soul.zip')
    assert inspection.get('ok'), inspection
    return pack_install.cai(
        inspection['staging_id'], inspection['sha256'], brain_root=str(brain_dir)
    )


def uninstall_pack():
    return asyncio.run(pack_install.go(PACK_ID))


def store_shows_installed():
    ledger_entry = pack_install.doc_so().get(PACK_ID)
    if not ledger_entry:
        return False
    return not packs_route._gone_from_brain(PACK_ID, ledger_entry, CATALOG_ENTRY)


def vault_part(result):
    return result.get('vault') or {}


brain_dir = Path(tempfile.mkdtemp(prefix='naota-kho-brain-'))
agent_file = brain_dir / 'agents' / 'vu.md'
second_copy = brain_dir / 'agents' / 'vu-2.md'

# --- Deleted in the app, then installed again ---
result = install_into(brain_dir)
check('install puts the agent in the brain', result.get('ok') and agent_file.is_file(), result)
check('and the Store says installed', store_shows_installed())

agent_file.unlink()
check(
    'after deleting the agent in the app the Store no longer says installed',
    not store_shows_installed(),
)
result = install_into(brain_dir)
check(
    'Install from that card puts it back under its name',
    agent_file.is_file() and not vault_part(result).get('doi_ten'),
    result.get('vault'),
)
check('and the Store says installed again', store_shows_installed())

# --- Renamed in the app, uninstalled, then installed again ---
renamed_text = agent_file.read_text(encoding='utf-8').replace('name: Linh Hồn Vũ', 'name: Bống')
agent_file.write_text(renamed_text, encoding='utf-8')
removal = uninstall_pack()
check(
    'uninstall keeps the renamed copy',
    agent_file.is_file() and vault_part(removal).get('giu_lai') == ['agents/vu'],
    removal,
)
check('and the Store no longer lists it as installed', PACK_ID not in pack_install.doc_so())
result = install_into(brain_dir)
renamed_items = vault_part(result).get('doi_ten') or []
check(
    "install again adds the pack's agent under a new name",
    second_copy.is_file() and [item.get('slug') for item in renamed_items] == ['vu-2'],
    result.get('vault'),
)
check(
    "the user's renamed agent is untouched",
    'name: Bống' in agent_file.read_text(encoding='utf-8'),
)
second_copy_text = second_copy.read_text(encoding='utf-8')
check("the new copy is the pack's original", 'name: Linh Hồn Vũ' in second_copy_text)
check('its frontmatter slug matches its file name', 'slug: vu-2' in second_copy_text)
check('the Store says installed', store_shows_installed())

# --- Packs the brain check must leave alone ---
check(
    'a pack that brings a connector is never flipped by the brain',
    not packs_route._gone_from_brain(PACK_ID, {'connectors': ['x']}, CATALOG_ENTRY),
)
check(
    'a pack that provides no brain items is never flipped',
    not packs_route._gone_from_brain('acme.none', {}, {'provides': {}}),
)


# --- What the dashboard shows ---
def read_text(path):
    return path.read_text(encoding='utf-8')


packs_script = read_text(DASHBOARD / 'packs.js')
i18n_tables = [json.loads(read_text(DASHBOARD / 'i18n' / f'{lang}.json')) for lang in ('vi', 'en')]
check(
    'the card explains why it offers Install again',
    "tw('store.removed_from_brain')" in packs_script
    and 'removed_from_brain' in read_text(SERVER / 'routes' / 'packs.py'),
)
check(
    'after install a renamed item is named on screen',
    'announceRenames(d, result)' in packs_script
    and "tw('store.installed_renamed.row'" in packs_script,
)
check(
    'both languages carry the new strings',
    all(all(key in table for table in i18n_tables) for key in NEW_I18N_KEYS),
)

main_source = read_text(SERVER / 'main.py')
delete_route_at = main_source.index('async def delete_workflow(')
delete_route_head = main_source[delete_route_at : delete_route_at + 600]
check('workflow delete rejects a path-like slug', 'valid_file_slug(slug)' in delete_route_head)

if failures:
    raise SystemExit(f'FAIL - test_kho_cai_lai_cong_su: {len(failures)} lỗi: {failures}')
print('PASS test_kho_cai_lai_cong_su')
