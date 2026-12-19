"""Pack channels can show the name and logo of each network they reach (`NETWORK_LOGOS`).

    python tests/run.py pack_network_logos

Offline. A bridge channel such as Pancake reaches several marketplaces (Shopee, Lazada,
TikTok Shop and so on). Its module may declare a display name and a logo for every network,
and `cho_giao_dien` (the channel list the inbox and the Chatbot page read) passes them on as
`network_logos` after sanitising each entry one by one:
1. a sound entry keeps its name, its colour and its filtered logo;
2. a logo with script in it is cleared while the name survives, and a broken colour is cleared;
3. an id that is not a valid network id, an entry that is not a dict, or one with neither a
   name nor a logo, is left out;
4. built-in channels report an empty list, and a module whose table is not a dict reports none.
"""

from _paths import ROOT, SERVER  # noqa: F401
import json
import os
import tempfile
from pathlib import Path

STATE = tempfile.mkdtemp(prefix='naota-pack-net-logos-')
os.environ['NAOTA_STATE_DIR'] = STATE

import main  # noqa: E402,F401
import packs  # noqa: E402
import channels  # noqa: E402
from plugins_host import _digest_thu_muc  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += '  [' + str(detail)[:400] + ']'
    print(line)
    if not passed:
        failures.append(label)


PACK_ID = 'market-pack'
CHANNEL_ID = 'marketbridge'

# One network entry for every sanitising rule listed in the docstring.
BRIDGE_MODULE = """
from channels import KenhSpec

SPEC = KenhSpec(id='marketbridge', nhan='Market Bridge', kind='bot')


class Transport:
    pass


NETWORK_LOGOS = {}
NETWORK_LOGOS['shopee'] = dict(
    nhan='Shopee', mau='#EE4D2D', logo_svg='<path fill="#EE4D2D" d="M2 2h20v20H2z"/>'
)
NETWORK_LOGOS['tiktok_shop'] = dict(
    nhan=dict(vi='TikTok Shop', en='TikTok Shop'),
    mau='red;x',
    logo_svg='<path d="M1 1h2v2H1z" onload="alert(1)"/>',
)
NETWORK_LOGOS['tokopedia'] = dict(nhan='Tokopedia')
NETWORK_LOGOS['Bad Id!'] = dict(nhan='Nope', logo_svg='<path d="M1 1h1v1H1z"/>')
NETWORK_LOGOS['empty'] = dict(mau='#000')
NETWORK_LOGOS['notadict'] = 'Shopee'
"""

MANIFEST_LINES = (
    'format: naota-pack',
    'spec: 1',
    f'id: {PACK_ID}',
    'version: 1.0.0',
    'name: {vi: M, en: M}',
    'description: {vi: M}',
    'compat: {app: ">=0.1.0"}',
    'provides:',
    '  channels: [channels/marketbridge.py]',
)


def install_bridge_pack():
    folder = Path(STATE) / 'packs' / PACK_ID
    module_dir = folder / 'channels'
    module_dir.mkdir(parents=True)
    (folder / 'naota-pack.yaml').write_text('\n'.join(MANIFEST_LINES) + '\n', encoding='utf-8')
    (module_dir / 'marketbridge.py').write_text(BRIDGE_MODULE, encoding='utf-8')
    approval = {'enabled': True, 'code_digest': _digest_thu_muc(folder)}
    packs.LEDGER.write_text(json.dumps({PACK_ID: approval}))
    packs.invalidate()


install_bridge_pack()

by_id = {}
for channel in channels.cho_giao_dien():
    by_id[channel['id']] = channel
check('0. the bridge channel shows up in the list', CHANNEL_ID in by_id, list(by_id))

bridge = by_id.get(CHANNEL_ID) or {}
networks = {entry['id']: entry for entry in bridge.get('network_logos') or []}


def network(network_id):
    return networks.get(network_id) or {}


shopee = network('shopee')
check(
    '1. a sound entry keeps name, colour and its filtered logo',
    shopee.get('nhan') == 'Shopee'
    and shopee.get('mau') == '#EE4D2D'
    and shopee.get('logo_svg', '').startswith('<path')
    and 'd="M2 2h20v20H2z"' in shopee['logo_svg'],
    shopee,
)

tiktok = network('tiktok_shop')
check(
    '2. a logo carrying script is cleared, the {vi, en} name is kept',
    tiktok.get('logo_svg') == '' and tiktok.get('nhan') == 'TikTok Shop',
    tiktok,
)
check('2. a colour that is not hex is cleared', tiktok.get('mau') == '', tiktok)
check(
    '2. a network with only a name survives',
    network('tokopedia').get('nhan') == 'Tokopedia' and networks['tokopedia']['logo_svg'] == '',
    networks.get('tokopedia'),
)
check(
    '3. invalid ids, non-dict entries and empty entries are left out',
    set(networks) == {'shopee', 'tiktok_shop', 'tokopedia'},
    sorted(networks),
)

builtin = [channel_id for channel_id, entry in by_id.items() if not entry.get('pack')]
nonempty_builtin = [channel_id for channel_id in builtin if by_id[channel_id].get('network_logos')]
check(
    '4. every built-in channel has an empty list',
    all(by_id[channel_id].get('network_logos') == [] for channel_id in builtin),
    nonempty_builtin,
)
ListTableModule = type('M', (), {'NETWORK_LOGOS': [1]})
check(
    '4. a table that is a list instead of a dict yields nothing',
    channels._network_logos(ListTableModule) == [],
)

print()
print('FAILED: ' + ', '.join(failures) if failures else 'all ok')
raise SystemExit(1 if failures else 0)
