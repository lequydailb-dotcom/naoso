"""A single Store pack can live in more than one brain (owner decision, 16/11/2026).

    python tests/run.py pack_multi_brain      (no network)

From the community: after installing a pack in brain A, brain B showed it as "Installed" with
only Turn off and Uninstall, so its assistants and skills had no way into B. Now the ledger
holds one entry per brain. Installing from B adds B, an update reaches every brain, uninstall
empties every brain, and a ledger written in the old single-brain shape still loads.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import shutil
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-pack-multi-'))

import improvement_assets  # noqa: E402
import pack_vault  # noqa: E402

failures = []


def check(label, passed, detail=None):
    suffix = '' if passed or detail is None else f'  [{detail}]'
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


PACK_ID = 'naota.humanizer'


def build_pack(parent: Path, version: str) -> Path:
    """Lay out a pack folder with one skill and one agent, both stamped with `version`."""
    folder = parent / PACK_ID
    skill_dir = folder / 'skills' / 'humanizer'
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / 'SKILL.md').write_text(
        f'---\nname: humanizer\ndescription: v{version}\n---\nBody {version}\n', encoding='utf-8'
    )
    agents_dir = folder / 'agents'
    agents_dir.mkdir(exist_ok=True)
    (agents_dir / 'bien-tap.md').write_text(
        f'---\nname: Bien tap\nslug: bien-tap\n---\nv{version}\n', encoding='utf-8'
    )
    return folder


def skill_file(brain):
    return brain / 'skills' / 'humanizer' / 'SKILL.md'


def present(root=None):
    if root is None:
        return pack_vault.con_lai(PACK_ID)['present']
    return pack_vault.con_lai(PACK_ID, str(root))['present']


def check_self_improvement_guard(brain):
    label = 'a pack skill in the second brain is still protected from self-improvement'
    try:
        improvement_assets.capture_source(
            brain, 'skill', 'humanizer', pack_state_dir=pack_vault.HIEU_UNG_DIR
        )
    except improvement_assets.SourceError as error:
        check(label, str(error) == 'pack_source_protected', str(error))
    else:
        check(label, False)


def clear_user_copy(brain):
    """Remove the pack items from `brain`, sparing any file the user rewrote."""
    leftovers = (
        brain / 'skills' / 'humanizer',
        brain / 'agents' / 'bien-tap-2.md',
        brain / 'agents' / 'bien-tap.md',
    )
    for path in leftovers:
        if path.is_dir():
            shutil.rmtree(path)
        elif path.is_file() and 'my own text' not in path.read_text(encoding='utf-8'):
            path.unlink()


def run_ledger_scenario(scratch):
    first = scratch / 'Thao M-Mola'
    second = scratch / 'EMBA'
    for brain in (first, second):
        (brain / 'agents').mkdir(parents=True)
        (brain / 'skills').mkdir()
    pack_v1 = build_pack(scratch / 'packs-v1', '1')

    # Installed in the first brain only.
    pack_vault.cai_moi_brain(PACK_ID, pack_v1, str(first))
    view = pack_vault.brain_of(PACK_ID, str(second))
    check(
        'living in A, viewed from B: B is offered the install',
        view['other'] is True and view['here'] == 0 and view['name'] == 'Thao M-Mola',
        view,
    )

    # Added to the second brain.
    result = pack_vault.cai(PACK_ID, pack_v1, str(second))
    check(
        'install from B writes the items into B',
        skill_file(second).is_file()
        and (second / 'agents' / 'bien-tap.md').is_file()
        and len(result['them']) == 2,
        result,
    )
    check('A keeps its copy', skill_file(first).is_file())
    check(
        'the ledger now names both brains',
        len(pack_vault.brains(PACK_ID)) == 2,
        pack_vault.brains(PACK_ID),
    )
    check(
        'viewed from B there is no warning any more',
        pack_vault.brain_of(PACK_ID, str(second))['other'] is False,
    )
    check('items are counted in both brains', present() == 4 and present(first) == 2)
    ledger = pack_vault.doc_so(PACK_ID)
    check(
        'for older Naota builds the top-level keys still mirror the first brain',
        ledger.get('brain') == str(first) and 'skills/humanizer' in (ledger.get('items') or {}),
        ledger.keys(),
    )
    check(
        'the Auto registry finds the pack agent in each brain',
        pack_vault.agent_packs(str(first)).get('bien-tap') == PACK_ID
        and pack_vault.agent_packs(str(second)).get('bien-tap') == PACK_ID,
    )
    check_self_improvement_guard(second)

    # The owner rewrites the agent in B, then the pack is updated from A.
    edited_agent = second / 'agents' / 'bien-tap.md'
    edited_agent.write_text(
        '---\nname: Bien tap\nslug: bien-tap\n---\nmy own text\n', encoding='utf-8'
    )
    pack_v2 = build_pack(scratch / 'packs-v2', '2')
    result = pack_vault.cai_moi_brain(PACK_ID, pack_v2, str(first))
    check(
        'the update also reaches the second brain',
        'Body 2' in skill_file(second).read_text(encoding='utf-8')
        and result['brains_khac'] == ['EMBA'],
        result,
    )
    check(
        'and leaves the file the owner edited alone',
        'my own text' in edited_agent.read_text(encoding='utf-8'),
    )

    plan = pack_vault.ke_hoach_go(PACK_ID)
    every_row = plan['xoa'] + plan['giu']
    check(
        'the uninstall plan spans both brains',
        set(plan['brains']) == {str(first), str(second)}
        and all(row.get('brain') for row in every_row),
        plan,
    )
    pack_vault.go(PACK_ID)
    check(
        'uninstall empties both brains but keeps the edited file',
        not (first / 'skills' / 'humanizer').exists()
        and not (second / 'skills' / 'humanizer').exists()
        and edited_agent.is_file()
        and not pack_vault.doc_so(PACK_ID),
    )

    # Rewrite the ledger in the single-brain shape an older Naota produced.
    pack_vault.cai(PACK_ID, pack_v1, str(first))
    old_items = pack_vault.doc_so(PACK_ID)['items']
    pack_vault._ghi_so(PACK_ID, {'brain': str(first), 'items': old_items})
    check(
        'a single-brain ledger from an older build still loads',
        pack_vault.brains(PACK_ID) == [str(first)] and present(first) == 2,
    )
    pack_vault.cai(PACK_ID, pack_v1, str(second))
    check(
        'it can take a second brain without dropping the first',
        len(pack_vault.brains(PACK_ID)) == 2,
    )

    # If the owner empties a brain by hand, the next update must not refill it.
    clear_user_copy(second)
    pack_vault.cai_moi_brain(PACK_ID, pack_v2, str(first))
    check(
        'an update from A does not refill a brain the owner emptied',
        pack_vault.brains(PACK_ID) == [str(first)]
        and not (second / 'skills' / 'humanizer').exists(),
        pack_vault.brains(PACK_ID),
    )


original_state_dir = pack_vault.HIEU_UNG_DIR
scratch_root = Path(tempfile.mkdtemp(prefix='naota-pack-multi-fs-'))
pack_vault.HIEU_UNG_DIR = scratch_root / 'packs-state'
pack_vault.HIEU_UNG_DIR.mkdir(parents=True)
try:
    run_ledger_scenario(scratch_root)
finally:
    pack_vault.HIEU_UNG_DIR = original_state_dir


def read(*parts):
    return ROOT.joinpath(*parts).read_text(encoding='utf-8')


routes = read('server', 'routes', 'packs.py')
check(
    'add-to-brain copies from the pack folder already on disk, no download',
    "@router.post('/packs/add-to-brain')" in routes
    and 'place = _vault().cai' in routes
    and 'asyncio.to_thread(place, pid, pack_dir, root)' in routes,
)
check('uninstall informs the Auto registry for each brain', 'for root in roots:' in routes)
installer = read('server', 'pack_install.py')
check(
    'install and update both call cai_moi_brain',
    'pack_vault.cai_moi_brain(pack_id, pack_dir, brain_root)' in installer,
)
store_js = read('dashboard', 'packs.js')
check(
    'the card has an Install in this brain action',
    "act: 'addbrain'" in store_js and "'/packs/add-to-brain'" in store_js,
)
for lang in ('vi', 'en'):
    strings = json.loads(read('dashboard', 'i18n', f'{lang}.json'))
    check(
        f'{lang}.json defines the button and the failure message',
        all(strings.get(key) for key in ('store.btn.add_to_brain', 'store.add_to_brain_failed')),
    )

print()
if failures:
    print(f'FAIL - test_pack_multi_brain: {len(failures)}: ' + ', '.join(failures))
    raise SystemExit(1)
print('OK - test_pack_multi_brain: all pass')
