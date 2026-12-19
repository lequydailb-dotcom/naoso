"""A newer Store version of an installed pack shows up in the bell.

    python tests/run.py pack_updates      (offline: a fake catalog and a throwaway state dir)

When the Store carries a newer version of a plugin pack, the owner gets a notice. Held here:
only installed packs count; "newer" means a numerically larger version; each new version
rings once; a stale catalog is never announced; the check keeps its own pace; and the bell
entry opens the Store.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-pack-updates-')

import pack_install  # noqa: E402
import pack_updates as PU  # noqa: E402
import packs_store  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += '  [' + str(detail)[:300] + ']'
    print(line)
    if not passed:
        failures.append(label)


def read(*parts):
    return ROOT.joinpath(*parts).read_text(encoding='utf-8')


CATALOG = [
    {'id': 'naota.zalo', 'name': {'vi': 'Zalo cá nhân', 'en': 'Personal Zalo'}, 'version': '1.4.0'},
    {'id': 'naota.crm', 'name': {'en': 'Customer CRM'}, 'version': '1.10.0'},
    {'id': 'naota.old', 'name': {'en': 'Old'}, 'version': '0.9.0'},
    {'id': 'naota.not-installed', 'name': {'en': 'Other'}, 'version': '2.0.0'},
]
ON_MACHINE = {
    'naota.zalo': {'version': '1.3.0'},
    'naota.crm': {'version': '1.9.0'},
    'naota.old': {'version': '1.0.0'},
}

# ---- which packs count as updates ------------------------------------------------------------
updates = PU.find_updates(CATALOG, ON_MACHINE)
by_id = {update['id']: update for update in updates}
zalo = by_id.get('naota.zalo') or {}
check(
    'installed pack with a higher Store version is reported',
    'naota.zalo' in by_id and zalo['from'] == '1.3.0' and zalo['to'] == '1.4.0',
    updates,
)
check('the comparison is numeric, 1.10.0 beats 1.9.0', 'naota.crm' in by_id)
check('a lower Store version is not an update', 'naota.old' not in by_id)
check('a pack that is not on the machine is not an update', 'naota.not-installed' not in by_id)

# ---- the bell notice ---------------------------------------------------------------------
notice = PU.notify(updates)
body = notice['body'] if notice else ''
check(
    'all new versions share one bell notice',
    notice and notice.get('kind') == 'system' and notice.get('channel') == PU.CHANNEL,
    notice,
)
check(
    'each pack appears with its old and new version',
    notice and '1.3.0 → 1.4.0' in body and '1.9.0 → 1.10.0' in body,
    notice and body,
)
check(
    'it rings out of the box instead of landing in Filtered',
    notice and not notice.get('filtered') and not notice.get('read'),
    notice,
)
check(
    'it states that Naota does not update by itself',
    notice and ('không tự cập nhật' in body or 'never updates on its own' in body),
)
check('ringing twice for the same versions does not happen', PU.notify(updates) is None)
next_version = PU.notify([dict(zalo, to='1.5.0')])
check(
    'a further version of the same pack rings again',
    next_version is not None and '1.5.0' in next_version['body'],
    next_version,
)

# ---- pace of the check, and stale catalogs -----------------------------------------------
catalog_reads = []
catalog_state = {'stale': False, 'version': '1.6.0'}


async def fake_catalog(lam_moi=False):
    catalog_reads.append(1)
    newest = dict(CATALOG[0], version=catalog_state['version'])
    return {'ok': True, 'stale': catalog_state['stale'], 'packs': [newest]}


packs_store.lay = fake_catalog
pack_install.doc_so = lambda: {'naota.zalo': {'version': '1.3.0'}}
opened_at = 1_900_000_000.0


def open_dashboard(at):
    asyncio.run(PU.on_open(at))


open_dashboard(opened_at)
check(
    'the first dashboard open runs the check and announces',
    len(catalog_reads) == 1 and PU._load().get('naota.zalo') == '1.6.0',
    PU._load(),
)
open_dashboard(opened_at + 60)
check('a second open inside six hours skips the check', len(catalog_reads) == 1)
catalog_state.update(stale=True, version='1.7.0')
open_dashboard(opened_at + PU.INTERVAL + 5)
check(
    'a stale catalog is fetched but not announced',
    len(catalog_reads) == 2 and PU._load().get('naota.zalo') == '1.6.0',
    (len(catalog_reads), PU._load()),
)

# ---- wiring: no timer, the dashboard open triggers it, the bell opens the Store --------------
main_source = read('server', 'main.py')
check(
    'no scheduler timer runs the Store check',
    'pack_updates.tick' not in main_source and not hasattr(PU, 'tick'),
)
version_route = main_source[main_source.index('@app.get("/version")') :][:800]
check(
    'the check is started by the dashboard open (/version)',
    'asyncio.create_task(pack_updates.on_open())' in version_route,
)
notifications_js = read('dashboard', 'notifications.js')
check(
    'clicking the notice opens the Naota Store filtered to packs with an update',
    "item.channel === 'store:updates'" in notifications_js
    and "window.NaotaPacks.moKho('all', '', '', '', true)" in notifications_js,
)
packs_js = read('dashboard', 'packs.js')
check(
    "moKho knows how to open on the 'has an update' group",
    'function moKho(kind, fromPage, fromLabel, query, onlyUpdates)' in packs_js
    and '_openUpdatesNext = !!onlyUpdates' in packs_js
    and 'store.group = onlyUpdates ? GROUP_UPDATES : GROUP_ALL' in packs_js,
)

vi_strings = json.loads(read('dashboard', 'i18n', 'vi.json'))
en_strings = json.loads(read('dashboard', 'i18n', 'en.json'))
check(
    'both vi and en define noti.open_store',
    vi_strings.get('noti.open_store') and en_strings.get('noti.open_store'),
)
NEW_FILES = (
    ROOT / 'server' / 'pack_updates.py',
    ROOT / 'tests' / 'python' / 'test_pack_updates.py',
)
check(
    'the new files contain no em dash',
    all(chr(0x2014) not in path.read_text(encoding='utf-8') for path in NEW_FILES),
)

if failures:
    print(f'\nFAIL - test_pack_updates: {len(failures)}: ' + '; '.join(failures))
    raise SystemExit(1)
print('\nOK - test_pack_updates: all pass')
