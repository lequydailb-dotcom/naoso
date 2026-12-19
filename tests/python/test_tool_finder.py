"""tool_finder: how naota_search_tools ranks tools in the lazy tier.

Run with `python tests/run.py tool_finder`.

Every case here is a request the old word count got wrong on a real brain (2026-11-19): a
Vietnamese request matched against English tool descriptions, one syllable of a phrase matching an
account label, the skill loader winning every search because its description is long, three
accounts returning the same tool three times, and a tool name given without its source prefix.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-toolfinder-'))

import tool_finder  # noqa: E402

failed = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failed.append(name)


def entry(namespace, name, description, label=''):
    return {
        'fn': f'{namespace}__{name}',
        'name': name,
        'namespace': namespace,
        'label': label or namespace,
        'description': description,
    }


# The skill loader lists 60 skills full of business words; it used to win on sheer length.
SKILL_LOADER_TEXT = 'Load a skill by name and follow it. Skills: ' + ', '.join(
    f'skill-{i} for order report revenue cost history message post product customer'
    for i in range(60)
)
POS_TOOLS = (
    ('pos_describe', 'Describe this POS connection and shop.'),
    ('pos_address', 'Look up provinces, districts and communes for an address.'),
    ('pos_auto_voice', 'Toggle the automatic voice announcement on new orders.'),
    ('pos_list_orders', 'List orders of the shop, filter by status and created date.'),
    ('pos_get_order', 'Get one order by id with its items and payment.'),
    (
        'pos_statistic_revenue',
        'Revenue statistics: total sales and order count per day for a date range.',
    ),
    ('pos_list_products', 'List products and variations with price and stock.'),
    ('pos_inventory', 'Inventory and stock per warehouse.'),
    ('pos_list_customers', 'List customers with phone and total spent.'),
)
ZALO_TOOLS = (
    ('zalo_send_typing', 'Show the typing indicator in a Zalo thread.'),
    ('zalo_send_message', 'Send a text message to a Zalo user or group thread.'),
    ('zalo_get_history', 'Get the message history of a Zalo thread, newest first.'),
    ('zalo_list_threads', 'List recent Zalo conversations (threads).'),
)
SINGLE_SOURCE_TOOLS = (
    (
        'google-ads',
        'ads_campaign_report',
        'Campaign performance report: cost, clicks, conversions.',
        'Google Ads',
    ),
    ('google-ads', 'ads_list_campaigns', 'List campaigns of the Google Ads account.', 'Google Ads'),
    (
        'google-sheets',
        'sheets_get_values',
        'Read cell values from a Google Sheets spreadsheet.',
        'Google Sheets',
    ),
    (
        'google-sheets',
        'sheets_append',
        'Append rows to a Google Sheets spreadsheet.',
        'Google Sheets',
    ),
    ('naota', 'naota_use_skill', SKILL_LOADER_TEXT, 'Naota'),
    ('naota', 'naota_search_tools', 'Search tools.', 'Naota'),
)


def build_pool():
    """Three POS shops, two Zalo accounts, Google Ads, Google Sheets and two Naota meta tools."""
    shops = (('pos-qcb', 'Quán Cá Biển'), ('pos-ngocthu', 'Ngọc Thu'), ('pos-ab', 'AB Store'))
    zalo_accounts = (('zalo-hoa', 'Shop Hoa'), ('zalo-anh', 'Minh Anh'))
    pool = [entry(ns, name, text, label) for ns, label in shops for name, text in POS_TOOLS]
    pool += [
        entry(ns, name, text, label) for ns, label in zalo_accounts for name, text in ZALO_TOOLS
    ]
    pool += [entry(*spec) for spec in SINGLE_SOURCE_TOOLS]
    return pool


POOL = build_pool()
INDEX = tool_finder.Index(POOL)
EVERY_FN = [t['fn'] for t in POOL]
BOTH_HISTORY_COPIES = ['zalo-anh__zalo_get_history', 'zalo-hoa__zalo_get_history']


def ranked(query, k=3):
    found = INDEX.search(query)
    return [t['fn'] for t, _score in found['hits'][:k]], found


def namespaces(found):
    return {t['namespace'] for t, _score in found['hits']}


# ---- a Vietnamese request against English descriptions ----
best, found = ranked('Xem doanh thu hôm nay trên POS Quán Cá Biển')
check('doanh thu + named shop: revenue tool first', best[:1] == ['pos-qcb__pos_statistic_revenue'])
check(
    'doanh thu + named shop: stays inside that shop', all(fn.startswith('pos-qcb__') for fn in best)
)
check(
    "'thu' of 'doanh thu' does not pick the account Ngọc Thu", 'pos-ngocthu' not in found['scope']
)

best, _ = ranked('lấy lịch sử tin nhắn Zalo')
check('lịch sử tin nhắn zalo: history tool first', best and best[0].endswith('__zalo_get_history'))
check(
    'lịch sử tin nhắn zalo: typing indicator is not first', not best[0].endswith('zalo_send_typing')
)

best, _ = ranked('chi phí Google Ads tuần này')
check('chi phí google ads: campaign report first', best[:1] == ['google-ads__ads_campaign_report'])
check('chi phí google ads: Sheets is not first', not best[0].startswith('google-sheets'))

best, _ = ranked('đơn hàng chưa giao')
check('đơn hàng: an order tool first', best and 'order' in best[0])

# ---- a long description no longer makes the skill loader win ----
for query in ('doanh thu POS', 'chi phí quảng cáo Google Ads', 'đơn hàng hôm nay'):
    best, _ = ranked(query)
    check(f"'{query}': naota_use_skill is not first", best and best[0] != 'naota__naota_use_skill')

# ---- meta tools are never returned ----
meta_hits = INDEX.search('search tools')['hits']
check(
    'meta tool naota_search_tools never listed',
    all(t['fn'] != 'naota__naota_search_tools' for t, _score in meta_hits),
)

# ---- an exact tool name ----
best, _ = ranked('zalo_get_history', k=5)
check("exact tool name: every account's copy, nothing else", sorted(best) == BOTH_HISTORY_COPIES)

# ---- naming just a source lists that source ----
found = INDEX.search('zalo')
check('only a source named: browse mode', found['browse'] is True)
check(
    "only a source named: lists that source's tools", namespaces(found) == {'zalo-hoa', 'zalo-anh'}
)
found = INDEX.search('google ads')
check(
    "'google ads': only Google Ads tools, not Sheets",
    found['hits'] and namespaces(found) == {'google-ads'},
)

# ---- empty and nonsense queries ----
check('empty query: no hits', INDEX.search('')['hits'] == [])
check('nonsense query: no hits', INDEX.search('zzzxxqqq')['hits'] == [])

# ---- spelling slips ----
best, found = ranked('lịch sử tin nhắn zlao')
check(
    "misspelt source 'zlao': history tool still first",
    best and best[0].endswith('__zalo_get_history'),
)
found = INDEX.search('doanh thu Quan Ca Bien')
check('source named without diacritics still scopes to it', found['scope'] == ['pos-qcb'])

# ---- the same tool on several accounts is grouped ----
groups = tool_finder.group_hits(INDEX.search('doanh thu POS')['hits'])
check(
    "three shops' revenue tool: one group of three",
    any(len(group) == 3 and group[0]['name'] == 'pos_statistic_revenue' for group in groups),
)

# ---- name suggestions for naota_run_tool ----
check(
    "suggest_names: bare tool name -> every account's copy",
    sorted(tool_finder.suggest_names('zalo_get_history', EVERY_FN)) == BOTH_HISTORY_COPIES,
)
typo_fix = tool_finder.suggest_names('google-ads__ads_campain_report', EVERY_FN)
check('suggest_names: typo -> the real name', typo_fix[:1] == ['google-ads__ads_campaign_report'])
check('suggest_names: empty -> []', tool_finder.suggest_names('', EVERY_FN) == [])

# ---- text helpers ----
check('fold drops diacritics and đ', tool_finder.fold('Quán Cá Biển đơn') == 'quan ca bien don')
check(
    'words splits snake and camel case',
    tool_finder.words('getOrderHistory zalo_send') == ['get', 'order', 'history', 'zalo', 'send'],
)

if failed:
    print(f'\n{len(failed)} FAILED')
    raise SystemExit(1)
print('\nall ok')
