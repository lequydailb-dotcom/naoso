"""A Store pack channel names and draws the networks it reaches (`NETWORK_LOGOS`).

    python tests/run.py pack_network_logos

Offline. A pack channel that bridges marketplaces (Pancake: Shopee, Lazada, TikTok Shop...)
declares a logo and display name per network, and the channel list (`cho_giao_dien`, served
to the inbox and the Chatbot page) exposes them as `network_logos`, cleaned per entry:
1. a valid entry keeps its filtered logo, name and colour;
2. a logo containing script is dropped but the network keeps its name; a bad colour is dropped;
3. an invalid network id, a non-dict entry, or an entry with neither name nor logo is dropped;
4. core channels expose an empty list, and a module whose table is not a dict exposes none.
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


def expect(label, passed, note=''):
    detail = ('  [' + str(note)[:400] + ']') if note and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        failures.append(label)


# The channel module shipped by the fake pack, with one entry per cleaning rule.
CHANNEL_MODULE = """
from channels import KenhSpec
SPEC = KenhSpec(id="marketbridge", nhan="Market Bridge", kind="bot")

class Transport:
    pass

NETWORK_LOGOS = {
    "shopee": {"nhan": "Shopee", "mau": "#EE4D2D", "logo_svg": '<path fill="#EE4D2D" d="M2 2h20v20H2z"/>'},
    "tiktok_shop": {"nhan": {"vi": "TikTok Shop", "en": "TikTok Shop"}, "mau": "red;x",
                    "logo_svg": '<path d="M1 1h2v2H1z" onload="alert(1)"/>'},
    "tokopedia": {"nhan": "Tokopedia"},
    "Bad Id!": {"nhan": "Nope", "logo_svg": '<path d="M1 1h1v1H1z"/>'},
    "empty": {"mau": "#000"},
    "notadict": "Shopee",
}
"""
PACK_MANIFEST = (
    'format: naota-pack\nspec: 1\nid: market-pack\nversion: 1.0.0\nname: {vi: M, en: M}\n'
    'description: {vi: M}\n'
    'compat: {app: ">=0.1.0"}\nprovides:\n  channels: [channels/marketbridge.py]\n'
)


def install_enabled_pack():
    pack_dir = Path(STATE) / 'packs' / 'market-pack'
    (pack_dir / 'channels').mkdir(parents=True)
    (pack_dir / 'naota-pack.yaml').write_text(PACK_MANIFEST, encoding='utf-8')
    (pack_dir / 'channels' / 'marketbridge.py').write_text(CHANNEL_MODULE, encoding='utf-8')
    ledger = {'market-pack': {'enabled': True, 'code_digest': _digest_thu_muc(pack_dir)}}
    packs.LEDGER.write_text(json.dumps(ledger))
    packs.invalidate()


install_enabled_pack()

listed = {channel['id']: channel for channel in channels.cho_giao_dien()}
expect('0. the pack channel is listed', 'marketbridge' in listed, list(listed))
networks = {
    entry['id']: entry for entry in (listed.get('marketbridge') or {}).get('network_logos') or []
}

shopee = networks.get('shopee') or {}
expect(
    '1. a good entry keeps its filtered logo, name and color',
    shopee.get('nhan') == 'Shopee'
    and shopee.get('mau') == '#EE4D2D'
    and shopee.get('logo_svg', '').startswith('<path')
    and 'd="M2 2h20v20H2z"' in shopee['logo_svg'],
    shopee,
)
tiktok = networks.get('tiktok_shop') or {}
expect(
    '2. a logo with a script is refused, the {vi, en} name stays',
    tiktok.get('logo_svg') == '' and tiktok.get('nhan') == 'TikTok Shop',
    tiktok,
)
expect('2. a color that is not a hex color is dropped', tiktok.get('mau') == '', tiktok)
expect(
    '2. a name-only network is kept',
    (networks.get('tokopedia') or {}).get('nhan') == 'Tokopedia'
    and networks['tokopedia']['logo_svg'] == '',
    networks.get('tokopedia'),
)
expect(
    '3. bad ids, non-dicts and empty entries are dropped',
    set(networks) == {'shopee', 'tiktok_shop', 'tokopedia'},
    sorted(networks),
)

core_ids = [channel_id for channel_id in listed if not listed[channel_id].get('pack')]
expect(
    '4. core channels carry an empty list',
    all(listed[channel_id].get('network_logos') == [] for channel_id in core_ids),
    [channel_id for channel_id in core_ids if listed[channel_id].get('network_logos')],
)
module_with_list_table = type('M', (), {'NETWORK_LOGOS': [1]})
expect(
    '4. a table that is not a dict gives nothing',
    channels._network_logos(module_with_list_table) == [],
)

print()
print('FAILED: ' + ', '.join(failures) if failures else 'all ok')
raise SystemExit(1 if failures else 0)
