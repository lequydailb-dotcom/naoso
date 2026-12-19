"""Built-in Naota capabilities can be removed, and a removed one goes quiet instead of loose.

Run it with `python tests/run.py loi_go_duoc`. No pytest, no network, and the real
`core-off.json` is never touched.

Background: the agreed end state is a slim default set, with everything else installed on demand
(plugins, skills, connections) once the store carries it. Until then the bundled items stay, but
the code must already allow taking them out. So this is a REMOVAL LAYER and not a data migration:
`system/mcp-catalog.json` keeps every byte, and the removed list lives in
`STATE_DIR/core-off.json`.

The file watches the three places where this is easy to get wrong:

1. The filter sits at the right layer. Filtering in `public_catalog()` hides the card while the
   tools still reach the engine through `mcp_store.resolved` -> `mcp_hub.discover_all`. Only
   `mcp_catalog.load()` is on every path.
2. Removed means silent. With its connector gone, the old `resolved()` still built a dial spec
   minus headers and env, and `mcp_hub._guard` then asked `mcp_catalog.allowed(None, "full",
   ...)`, which says yes to everything at full level. Removing a connector used to drop the
   write gate of every connection built on it.
3. `custom` is never an orphan. A connector the user declared by hand is never in the catalog,
   so the orphan rule has to let it through or every "Tự thêm (nâng cao)" connection dies.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import json
import re
import sys
import tempfile
from pathlib import Path

import core_off
import mcp_catalog
import mcp_store

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def forget_cached_state(core_data=None):
    """Drop what core_off and mcp_catalog remember, so the next call reads disk again."""
    core_off._cache.update(sig=None, data={} if core_data is None else core_data)
    mcp_catalog._cache.update(sig=None, by_id={})


def source_of(folder, *parts):
    return folder.joinpath(*parts).read_text(encoding='utf-8')


def resolved_ids():
    return {connection['id'] for connection in mcp_store.resolved(enabled_only=False)}


def orphans_by_id():
    return {orphan['id']: orphan for orphan in mcp_store.orphans()}


def fake_connection(conn_id, connector_id, slug, label, **extra):
    return {
        'id': conn_id,
        'connector_id': connector_id,
        'slug': slug,
        'label': label,
        'enabled': True,
        'perm': 'full',
        **extra,
    }


def fake_store_three_kinds():
    """One connection on a real connector, one hand-declared, one on a connector that never existed."""
    return {
        'version': 2,
        'connections': [
            fake_connection('c-loi', 'composio', 'a', 'Composio A'),
            fake_connection(
                'c-custom',
                'custom',
                'tu-khai',
                'Tự khai',
                transport='http',
                url='https://vi-du.dev/mcp',
            ),
            fake_connection('c-la', 'khong-he-ton-tai', 'b', 'Nguồn lạ'),
        ],
    }


def check_removed_list():
    check('nothing removed yet gives an empty set', core_off.da_go('connectors') == set())
    check('with no file the signature is None', core_off.signature() is None)
    core_off.dat('connectors', 'composio', True)
    check('a removed id is on the list', core_off.la_da_go('connectors', 'composio'))
    check('the list file now exists under STATE_DIR', core_off.STORE.is_file())
    check('writing changes the signature', core_off.signature() is not None)
    core_off.dat('connectors', 'gmail', True)
    check(
        'removing a second id keeps both on the list',
        core_off.da_go('connectors') == {'composio', 'gmail'},
    )
    core_off.dat('connectors', 'composio', False)
    check('reinstalling takes the id off the list', core_off.da_go('connectors') == {'gmail'})
    check(
        'reinstalling an id that was never removed is harmless',
        core_off.dat('connectors', 'khong-ton-tai', False) is False,
    )
    try:
        core_off.dat('skills', 'x', True)
        check('an unknown kind is refused', False)
    except ValueError:
        check('an unknown kind is refused', True)

    # A corrupt file must read as "nothing removed": failing open keeps Naota capable rather
    # than suddenly empty.
    core_off.STORE.write_text('{ khong phai json', encoding='utf-8')
    core_off._cache.update(sig=None, data={})
    check(
        'a corrupt list reads as nothing removed, not everything removed',
        core_off.da_go('connectors') == set(),
    )


def check_catalog_layer():
    core_off.STORE.unlink()
    forget_cached_state()
    total = len(mcp_catalog.tat_ca())
    # The exact count is not pinned: templates keep moving to the store. What matters is that the
    # catalog loads and is not empty.
    check(f'the catalog holds {total} connectors', total >= 8)
    check('load() starts out with all of them', len(mcp_catalog.load()) == total)

    core_off.dat('connectors', 'composio', True)
    check('load() leaves out the removed one', len(mcp_catalog.load()) == total - 1)
    check('get() of the removed one is None', mcp_catalog.get('composio') is None)
    check(
        'tat_ca() still lists it, for the Removed section',
        'composio' in mcp_catalog.tat_ca(),
    )
    public_ids = {card['id'] for card in mcp_catalog.public_catalog()}
    check(
        'public_catalog drops it too, because it reads through load()',
        'composio' not in public_ids,
    )
    matched = mcp_catalog.match_url('https://connect.composio.dev/mcp') or {}
    check('match_url no longer lands on the removed connector', matched.get('id') != 'composio')

    # The cache key must include the removed list and not just the catalog file mtime, or a
    # removal would only apply once somebody edited the catalog, which is never.
    core_off.dat('connectors', 'composio', False)
    check(
        'reinstalling applies at once, with no catalog edit',
        mcp_catalog.get('composio') is not None,
    )


def check_orphan_rule():
    real_load = mcp_store._load
    mcp_store._load = fake_store_three_kinds
    try:
        running = resolved_ids()
        check('a connection on a connector still in the catalog keeps running', 'c-loi' in running)
        check(
            "a 'Tự thêm' connection is not an orphan (getting this wrong kills every custom one)",
            'c-custom' in running,
        )
        check(
            'a connection on a connector that does not exist gets no dial spec',
            'c-la' not in running,
        )

        orphans = orphans_by_id()
        check('orphans() names exactly the unknown one', set(orphans) == {'c-la'})
        check(
            'and says it is NOT in the catalog (install from Naota Store, not reinstall)',
            orphans['c-la']['co_trong_kho'] is False,
        )

        # Taking composio out turns its connection into an orphan that must stop.
        core_off.dat('connectors', 'composio', True)
        running = resolved_ids()
        check('removing a connector stops the connections built on it', 'c-loi' not in running)
        check("while the 'Tự thêm' connection carries on", 'c-custom' in running)
        orphans = orphans_by_id()
        check('orphans() now lists it', 'c-loi' in orphans)
        check(
            'and says it IS in the catalog, so a reinstall brings it back',
            orphans['c-loi']['co_trong_kho'] is True,
        )
        core_off.dat('connectors', 'composio', False)
        check(
            'after reinstalling the connection runs again without being reconnected',
            'c-loi' in resolved_ids(),
        )
    finally:
        mcp_store._load = real_load


CATALOG_FILE = ROOT / 'system' / 'mcp-catalog.json'
catalog_bytes_before = CATALOG_FILE.read_bytes()

with tempfile.TemporaryDirectory() as scratch:
    real_store_path = core_off.STORE
    core_off.STORE = Path(scratch) / 'core-off.json'
    forget_cached_state()
    try:
        check_removed_list()
        check_catalog_layer()
        check_orphan_rule()
    finally:
        core_off.STORE = real_store_path
        forget_cached_state()

# ---- no migration: the shipped catalog file is left alone ----
check(
    'system/mcp-catalog.json is byte for byte the same after removing and reinstalling',
    CATALOG_FILE.read_bytes() == catalog_bytes_before,
)

# ---- source pins: where the filter lives and where the state is kept ----
catalog_source = source_of(SERVER, 'mcp_catalog.py')
load_at = catalog_source.index('def load()')
everything_at = catalog_source.index('def tat_ca()')
check(
    'the filter runs inside load(), not at display time',
    '_removed_core()' in catalog_source[load_at:everything_at],
)
check(
    'tat_ca() does not filter, since it feeds the Removed section',
    '_removed_core()' not in catalog_source[everything_at : everything_at + 700],
)

core_off_source = source_of(SERVER, 'core_off.py')
check(
    'the removed list lives in STATE_DIR, never inside the code tree',
    'STORE = STATE_DIR / "core-off.json"' in core_off_source
    or "STORE = STATE_DIR / 'core-off.json'" in core_off_source,
)
check(
    'it is written through a temp file and replace, so a cut write cannot corrupt it',
    '.json.tmp' in core_off_source and 'tmp.replace(STORE)' in core_off_source,
)

store_source = source_of(SERVER, 'mcp_store.py')
resolved_at = store_source.index('def resolved(')
resolved_body = store_source[resolved_at : resolved_at + 3000]
check(
    "the orphan rule spares 'custom' by name",
    'template is None and connector_id != _CUSTOM' in resolved_body
    and "_CUSTOM = 'custom'" in store_source,
)

main_source = source_of(SERVER, 'main.py')
check('there is a remove / reinstall endpoint', '@app.post("/connect/core-toggle")' in main_source)
toggle_at = main_source.index('@app.post("/connect/core-toggle")')
toggle_body = main_source[toggle_at : toggle_at + 2000]
check(
    'removing a connector that still has connections asks first instead of acting silently',
    'need_confirm' in toggle_body,
)
# The preview branch (`plan`) has to return before anything is written. The page used to learn
# what would stop by calling the real removal and reading the 409. For a connector with no
# connections, the common case, that call simply removed it before any question was asked, so
# one stray click on the corner x made a service vanish. The order inside the handler is what
# keeps that from coming back.
check('there is a preview branch that changes nothing', '"plan": True' in toggle_body)
check(
    'CANARY: the preview branch comes before the write to the removed list',
    toggle_body.index('"plan": True') < toggle_body.index('core_off.dat('),
)
registry_change_body = main_source.split('def _after_mcp_registry_change(', 1)[1]
registry_change_body = registry_change_body.split('\n\n\n', 1)[0]
check(
    'and the hub cache is refreshed after a change',
    '_after_mcp_registry_change()' in toggle_body
    and 'mcp_hub.invalidate_cache()' in registry_change_body,
)
check(
    '/connect/catalog returns both the removed list and the orphans',
    '"removed"' in main_source and '"orphans": mcp_store.orphans()' in main_source,
)

console_source = source_of(DASHBOARD, 'console.js')
check(
    'the page has a remove button and a reinstall button',
    'data-coreoff' in console_source and 'data-coreon' in console_source,
)
check(
    'and a banner for connections paused by a missing service',
    'const orphanNote = orphans.length' in console_source and 'cs.cn_orphan_head' in console_source,
)
# Connections orphaned because their template moved to the store must be pointed the right way.
# The old text told people to upgrade the app or delete the connection, which is now wrong
# (an upgrade no longer brings the template back) and harmful (deleting throws away the
# credentials already set up).
check(
    'an orphan whose template moved to the store points at Naota Store, not at deleting',
    'Naota Store' in console_source and 'data-mocoi' in console_source,
)
check(
    'CANARY: the page no longer suggests deleting the connection to fix an orphan',
    'cập nhật app, hoặc xoá kết nối' not in console_source,
)
custom_card_pattern = (
    r"connector\.id === 'custom'\s*\?\s*''\s*:\s*'<button class=\"cat-x\" data-coreoff="
)
check(
    "the 'Tự thêm' card has no remove button",
    re.search(custom_card_pattern, console_source) is not None,
)

# The Connections page is split into two tabs. It used to run what is connected and what could be
# added in one long scroll, so someone with dozens of accounts scrolled past all of them first.
check(
    'the Connections page has two separate panes',
    'id="mcpTabDaNoi"' in console_source and 'id="mcpTabSanCo"' in console_source,
)
# Hidden, not removed from the DOM: the wiring below looks elements up by id and runs once for
# both panes. Rendering one pane at a time would leave every button of the other without a handler.
check(
    'the hidden pane stays in the DOM so the wiring runs once for both',
    "connectedPane.hidden = value !== 'danoi'" in console_source
    and "catalogPane.hidden = value !== 'sanco'" in console_source,
)
# The page redraws after every connect, disconnect or removal. A tab variable inside
# renderConnect would throw the user back to the first tab each time.
check(
    'the open tab is kept outside renderConnect so a redraw keeps it',
    console_source.index('let _mcpTab') < console_source.index('async function renderConnect'),
)
# The empty-state text moved into the i18n dictionary, so the Vietnamese literal is no longer in
# the .js. The promise is unchanged; only the evidence moved. Both halves are checked: console.js
# joins the three keys in order (lead text + <b>tab name</b> + tail), and those keys in vi.json
# say the right thing. Checking only the keys would pass a reversed sentence; checking only the
# dictionary would pass a page that dropped the text.
vietnamese = json.loads(source_of(DASHBOARD, 'i18n', 'vi.json'))
empty_state_joined = re.search(
    r'cs\.cn_empty_a[\s\S]{0,60}<b>[\s\S]{0,60}cs\.cn_tab_sanco[\s\S]{0,60}</b>'
    r'[\s\S]{0,60}cs\.cn_empty_b',
    console_source,
)
empty_state_text = ''.join(
    vietnamese.get(key, '') for key in ('cs.cn_empty_a', 'cs.cn_tab_sanco', 'cs.cn_empty_b')
)
check(
    "the empty state names the tab to open instead of 'Kho bên dưới'",
    bool(empty_state_joined)
    and 'mở tab' in vietnamese.get('cs.cn_empty_a', '')
    and 'Kết nối sẵn có' in vietnamese.get('cs.cn_tab_sanco', '')
    and 'Kho bên dưới' not in empty_state_text
    and 'trong Kho bên dưới' not in console_source,
)

# The tab row needs a class of its own. This page reassigns onclick on every `.cat-chip` to filter
# services; sharing that class wipes the tab handlers, and the symptom misleads: the pill still
# lights up as if it worked while the panes never switch.
check(
    'the tab row uses its own class, apart from the category filter chips',
    'class="tab-kho' in console_source,
)
tab_builder_at = console_source.index('function hangTabKho')
tab_builder = console_source[tab_builder_at : tab_builder_at + 1400]
# Look at real class assignments only: a comment in that function mentions `.cat-chip` to explain
# why it is avoided, and a canary tripped by its own explanation is no use.
check('no button built in that function carries cat-chip', 'class="cat-chip' not in tab_builder)
check(
    'the tab-kho class has its own css',
    '.tab-kho' in source_of(DASHBOARD, 'console.css'),
)

# `zlAgo` was left behind by a Zalo module that is gone, and it was never defined. The
# ReferenceError hit inside the health-dot loop, forEach does not catch it, so every connection
# after the first with `checked_at` stayed unpainted, and the 60 second refresh threw again.
check('the vanished zlAgo helper is no longer called', '+ zlAgo(' not in console_source)
check(
    'and its replacement is really defined',
    'function _lucNao' in console_source and '_lucNao(record.checked_at)' in console_source,
)

# ---- bundled connectors appear in the store and show when they were removed ----
# The store grid mixes connectors shipped with the app and packs downloaded from the store, the
# bundled ones marked as already installed. Otherwise the Connections tab of the store would sit
# empty until someone published a connector pack, while users want one place to see what Naota
# can reach.
#
# The real bug in the first build: the kind key was typed as "connector" while `core_off.LOAI`
# says "connectors". `da_go` quietly answered empty, so every connector showed as installed
# forever, even right after removing it. Only clicking through the browser revealed it.
import routes.packs as packs_routes  # noqa: E402


def bundled_connectors():
    return {item['id']: item for item in packs_routes._connector_cua_app()}


# A fresh temp folder: the one from the `with` block above is long gone.
store_scratch = tempfile.TemporaryDirectory()
saved_store_path = core_off.STORE
try:
    core_off.STORE = Path(store_scratch.name) / 'core-off-kho.json'
    core_off._cache.update(sig=None, data=None)
    listed = bundled_connectors()
    check('the store lists the connectors bundled with the app', len(listed) > 10)
    check(
        'each carries the kind the tab filter uses',
        all(item['kind'] == 'connector' for item in listed.values()),
    )
    check(
        "each has source 'app', so the page removes it through core_off and not the pack remover",
        all(item['nguon'] == 'app' for item in listed.values()),
    )
    check(
        'with nothing removed every one shows as installed',
        all(item['installed'] for item in listed.values()),
    )

    chosen = sorted(listed)[0]
    core_off.dat('connectors', chosen, True)
    after_removal = bundled_connectors()
    check(
        'removing one shows it as NOT installed right away',
        after_removal[chosen]['installed'] is False,
    )
    check(
        'and leaves the others as they were',
        all(item['installed'] for key, item in after_removal.items() if key != chosen),
    )

    core_off.dat('connectors', chosen, False)
    after_reinstall = bundled_connectors()
    check('reinstalling restores the earlier state', after_reinstall[chosen]['installed'] is True)

    # Migration path: the app gives up bundled connectors one by one and the store takes them.
    # The store already has packs for 26 bundled connectors. While the app still provides an id,
    # a pack providing that same id cannot install (it would hijack a connection that is signed
    # in), so the store card has to stay hidden: two cards where one cannot be clicked is worse.
    check(
        'an id the app still provides counts as taken',
        chosen in packs_routes._id_app_dang_cap(),
    )
    core_off.dat('connectors', chosen, True)
    # Once removed the id is free: the store card shows up and installs. Without subtracting
    # removals, dropping the app's service would also lose the way to the store's version.
    check(
        'after removal the id is free and the store pack can go in',
        chosen not in packs_routes._id_app_dang_cap(),
    )
    core_off.dat('connectors', chosen, False)

finally:
    core_off.STORE = saved_store_path
    core_off._cache.update(sig=None, data=None)
    store_scratch.cleanup()

# `packs.py` has to apply the same rule, or the page offers an installable card that the loader
# then rejects: the most confusing failure there is, where pressing Install does nothing.
check(
    'the pack loader also subtracts removals when working out taken ids',
    "set(catalog) - core_off.da_go('connectors')" in source_of(SERVER, 'packs.py'),
)

# Each connector entry in the store declares the id it provides, which the duplicate hiding needs.
check(
    'the catalog reader keeps `provides.connectors`',
    "'provides'" in source_of(SERVER, 'packs_store.py'),
)
packs_routes_source = source_of(SERVER, 'routes', 'packs.py')
check(
    'the store hides cards that duplicate a service the app provides',
    'app_dang_cap' in packs_routes_source and '_id_app_dang_cap' in packs_routes_source,
)

if failures:
    print(f'\nFAIL - test_loi_go_duoc: {len(failures)} lỗi: {failures}')
    sys.exit(1)
print('\nOK - test_loi_go_duoc: tất cả pass')
