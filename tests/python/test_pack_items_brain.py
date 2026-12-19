"""The Store tells the owner which brain a pack's assistants and skills were placed in.

    python tests/run.py pack_items_brain      (no network)

Installing a pack touches the whole machine (connector, plugin, the "Installed" badge), yet its
assistants, workflows and skills go into a single brain: whichever was open at install time.
Opened from a different brain, the card still read "Installed" with none of the items there,
and Uninstall deleted them from a brain the owner was not even looking at, behind a prompt that
listed the items but not their location.

The 10/11/2026 fix only named that brain. Then on 16/11/2026 a community member wrote that the
pack showed as installed in a second brain but could not be installed there, so the owner let a
pack live in several brains: the card gains "Install in this brain", an update reaches every
brain and uninstalling empties all of them (that half is in test_pack_multi_brain.py).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-pack-brain-'))

import pack_vault  # noqa: E402

failures = []


def check(label, passed, detail=None):
    suffix = '' if passed or detail is None else f'  [{detail}]'
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


PACK = 'naota.demo'
HOME_BRAIN_NAME = 'Brain Trịnh Lan Anh'


def seed_ledger(home_brain, agent_file):
    item = {
        'loai': 'agents',
        'slug': 'tro-ly-mau',
        'duong': str(agent_file),
        'hash': pack_vault._hash(agent_file),
    }
    pack_vault._ghi_so(PACK, {'brain': str(home_brain), 'items': {'agents/tro-ly-mau': item}})


def check_ledger_view(scratch):
    home = scratch / HOME_BRAIN_NAME
    elsewhere = scratch / 'Brain Phu'
    elsewhere.mkdir()
    agents_dir = home / 'agents'
    agents_dir.mkdir(parents=True)
    agent_file = agents_dir / 'tro-ly-mau.md'
    agent_file.write_text('---\nname: Trợ lý Mẫu\n---\n', encoding='utf-8')
    seed_ledger(home, agent_file)

    seen = pack_vault.brain_of(PACK, str(home))
    check(
        "opened from the home brain: it is named and not marked 'other'",
        seen['brain'] == str(home)
        and seen['name'] == HOME_BRAIN_NAME
        and seen['present'] == 1
        and seen['here'] == 1
        and seen['other'] is False,
        seen,
    )
    seen = pack_vault.brain_of(PACK, str(elsewhere))
    check(
        'opened from a second brain: same name, marked as another brain',
        seen['name'] == HOME_BRAIN_NAME and seen['present'] == 1 and seen['other'] is True,
        seen,
    )
    check(
        'no open brain passed in: nothing is marked',
        pack_vault.brain_of(PACK)['other'] is False,
    )
    check(
        'a trailing separator does not make it a different brain',
        pack_vault.brain_of(PACK, str(home) + os.sep)['other'] is False,
    )

    agent_file.unlink()
    seen = pack_vault.brain_of(PACK, str(elsewhere))
    check(
        "items deleted: no 'another brain' warning is left",
        seen['present'] == 0 and seen['other'] is False,
        seen,
    )
    seen = pack_vault.brain_of('naota.unknown', str(elsewhere))
    check(
        'a connector-only pack without a ledger is never marked',
        seen['brain'] == '' and seen['present'] == 0 and seen['other'] is False,
        seen,
    )


original_state_dir = pack_vault.HIEU_UNG_DIR
scratch_root = Path(tempfile.mkdtemp(prefix='naota-pack-brain-fs-'))
pack_vault.HIEU_UNG_DIR = scratch_root / 'packs-state'
pack_vault.HIEU_UNG_DIR.mkdir(parents=True)
try:
    check_ledger_view(scratch_root)
finally:
    pack_vault.HIEU_UNG_DIR = original_state_dir


def read(*parts):
    return ROOT.joinpath(*parts).read_text(encoding='utf-8')


# ---- server route: uninstall plan and Store cards ------------------------------------------
routes = read('server', 'routes', 'packs.py')
check(
    'uninstall plan lists every brain and says when one is not the open brain',
    "vault['brain_name'] = ', '.join(names) or where['name']" in routes
    and "vault['other_brain']" in routes,
)
check(
    'a Store card flags items living in another brain and offers to add them here',
    "card['items_brain'] = where['name']" in routes and "card['add_to_brain'] = True" in routes,
)
removed_at = routes.index("card['removed_from_brain'] = True")
named_at = routes.index("card['items_brain'] = where['name']")
check(
    'a pack whose items were deleted keeps its own Install-again state first',
    removed_at < named_at and '    elif entry:' in routes,
)

# ---- dashboard script -----------------------------------------------------------------------
store_js = read('dashboard', 'packs.js')
check(
    'both routes receive the open brain from the dashboard',
    store_js.count('brainQuery(') >= 5
    and "`/packs/uninstall-plan?id=${encodeURIComponent(packId)}${brainQuery('&')}`" in store_js,
)
check(
    'the uninstall prompt names the brain and warns if it is another one',
    "tw('store.rm.vault_in', { count, brain: escapeHtml(brainName) })" in store_js
    and "tw('store.rm.vault_other')" in store_js
    and 'other_brain' in store_js,
)
check(
    'the card tells where the items are',
    "tw('store.items_other_brain', { brain: escapeHtml(pack.items_brain) })" in store_js,
)

# ---- translations ---------------------------------------------------------------------------
NEW_KEYS = ('store.items_other_brain', 'store.rm.vault_in', 'store.rm.vault_other')
for lang in ('vi', 'en'):
    strings = json.loads(read('dashboard', 'i18n', f'{lang}.json'))
    lengths_ok = all(0 < len(strings.get(key, '')) <= 100 for key in NEW_KEYS)
    check(
        f'{lang}.json carries the three keys, each short enough to show outside an (i)',
        lengths_ok
        and '{brain}' in strings['store.items_other_brain']
        and '{brain}' in strings['store.rm.vault_in'],
    )

print()
if failures:
    print(f'FAIL - test_pack_items_brain: {len(failures)}: ' + ', '.join(failures))
    raise SystemExit(1)
print('OK - test_pack_items_brain: all pass')
