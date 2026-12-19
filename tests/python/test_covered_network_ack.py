"""A pack channel may not silently answer a network that a core channel already answers.

    python tests/run.py covered_network_ack

Offline. Two answers to the same customer would be the result, so the routes demand an explicit
acknowledgement. Setup: Messenger (core) answers Facebook and Instagram; a consented pack channel
`bridge` in a temp state dir bridges several networks the way Zernio does, and its verify step
reports the account's `network`. Driven through the real routes:
1. `covered_networks()` maps networks to the core channel answering them (Messenger takes facebook
   and instagram; pack channels and `api` never appear), and the dashboard channel list fills
   `networks` for core channels only.
2. Adding an account on a covered network without `dup_ack=<network>` gives 400
   `network_covered_by_core`. With it the account is created and `meta.network` is stored and
   returned even though PUBLIC_META does not list it.
3. A network nobody covers (TikTok) needs no acknowledgement.
4. Accounts saved before networks were recorded never get locked out: an edit that keeps the same
   `external_id` passes without the box and stores the network, and later edits on an unchanged
   network are not asked again. Pointing such an account at a different covered account does need
   the box.
5. `_token_form` keeps `options.network` on a declared select.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import json
import os
import tempfile
from pathlib import Path

STATE = tempfile.mkdtemp(prefix='naota-covered-net-')
os.environ['NAOTA_STATE_DIR'] = STATE

import main  # noqa: E402
import packs  # noqa: E402
import channels  # noqa: E402
import channel_accounts  # noqa: E402
from plugins_host import _digest_thu_muc  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = '  [' + str(detail)[:400] + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


# The pack channel: tokens look like "ig-shop"; the prefix decides which network it reaches.
BRIDGE_CHANNEL_SOURCE = """
from channels import KenhSpec
SPEC = KenhSpec(id="bridge", nhan="Bridge", kind="bot")
PUBLIC_META = ("platform",)
NETWORKS = ("instagram",)      # has no effect: only CORE channels can cover a network

PREFIX_TO_NETWORK = {"ig": "instagram", "fb": "facebook", "tt": "tiktok"}

class Transport:
    pass

def prepare_token(new, old=None):
    stored = new if new.startswith("P:") else "P:" + new
    return {"ok": True, "token": stored}

async def verify_token(token):
    handle = token[2:]
    network = PREFIX_TO_NETWORK.get(handle.split("-")[0], "")
    return {"ok": True, "username": handle, "network": network, "meta": {"platform": network}}
"""

PACK_MANIFEST = (
    'format: naota-pack\nspec: 1\nid: bridge-pack\nversion: 1.0.0\nname: {vi: B, en: B}\n'
    'description: {vi: B}\ncompat: {app: ">=0.1.0"}\nprovides:\n  channels: [channels/bridge.py]\n'
)


def install_bridge_pack():
    pack_dir = Path(STATE) / 'packs' / 'bridge-pack'
    (pack_dir / 'channels').mkdir(parents=True)
    (pack_dir / 'naota-pack.yaml').write_text(PACK_MANIFEST, encoding='utf-8')
    (pack_dir / 'channels' / 'bridge.py').write_text(BRIDGE_CHANNEL_SOURCE, encoding='utf-8')
    consent = {'bridge-pack': {'enabled': True, 'code_digest': _digest_thu_muc(pack_dir)}}
    packs.LEDGER.write_text(json.dumps(consent))
    packs.invalidate()
    channels.reload_registry()


def add_account(token, label, ack=None):
    form = {'channel': 'bridge', 'token': token, 'label': label}
    if ack is not None:
        form['dup_ack'] = ack
    return client.post('/channels/accounts', data=form)


def edit_account(account_id, token, ack=None):
    form = {'token': token}
    if ack is not None:
        form['dup_ack'] = ack
    return client.post(f'/channels/accounts/{account_id}/update', data=form)


def is_covered_refusal(resp):
    return resp.status_code == 400 and resp.json().get('code') == 'network_covered_by_core'


def seed_legacy(token, label, meta, external_id=None):
    record = {'channel': 'bridge', 'token': token, 'label': label, 'meta': meta}
    if external_id is not None:
        record['external_id'] = external_id
    return channel_accounts.create_account(record)


def stored_network(account_id):
    return (channel_accounts.get_account(account_id)['meta'] or {}).get('network')


install_bridge_pack()
check('bridge pack channel loaded', channels.spec('bridge') is not None, channels.ids())

# Part 1: which networks the core channels answer.
covered = channels.covered_networks()
check(
    '1. Messenger covers facebook and instagram',
    covered.get('facebook') == 'messenger' and covered.get('instagram') == 'messenger',
    covered,
)
check(
    '1. Telegram covers telegram (default: its logo)',
    covered.get('telegram') == 'telegram',
    covered,
)
check('1. the internal API covers nothing', 'api' not in covered, covered)
check('1. a pack channel never covers a network', 'bridge' not in covered.values(), covered)
listed = {entry['id']: entry for entry in channels.cho_giao_dien()}
check(
    '1. dashboard list: networks on core channels only',
    listed['messenger']['networks'] == ['facebook', 'instagram']
    and listed['bridge']['networks'] == [],
    (listed['messenger'].get('networks'), listed['bridge'].get('networks')),
)

client = TestClient(main.app, base_url='http://127.0.0.1:8080')

# Part 2: a covered network asks for the acknowledgement.
resp = add_account('ig-shop', 'IG')
check('2. Instagram without dup_ack is refused', is_covered_refusal(resp), resp.text)
check(
    '2. the refusal names the core channel', 'Messenger' in resp.json().get('error', ''), resp.text
)
check('2. nothing was stored', not channel_accounts.list_accounts('bridge'))
resp = add_account('ig-shop', 'IG', ack='facebook')
check('2. an ack for another network does not count', resp.status_code == 400, resp.text)
resp = add_account('ig-shop', 'IG', ack='Instagram')
check(
    '2. with dup_ack the account is created',
    resp.status_code == 200 and resp.json().get('ok'),
    resp.text,
)
created = resp.json().get('account') or {}
check(
    '2. network recorded and visible despite PUBLIC_META',
    (created.get('meta') or {}).get('network') == 'instagram',
    created,
)

# Part 3: nobody in core answers TikTok.
resp = add_account('tt-shop', 'TT')
check(
    '3. TikTok needs no acknowledgement',
    resp.status_code == 200 and resp.json().get('ok'),
    resp.text,
)

# Part 4: editing accounts, old and new.
fb_legacy, err = seed_legacy('P:fb-old', 'old', {'platform': 'facebook'}, external_id='fb-old')
check(
    '4. legacy account stored without a network',
    not err and not stored_network(fb_legacy),
    err,
)
resp = edit_account(fb_legacy, 'fb-old')
check('4. a legacy account stays editable without the box', resp.status_code == 200, resp.text)
check(
    '4. the edit records its network',
    stored_network(fb_legacy) == 'facebook',
    channel_accounts.get_account(fb_legacy),
)
resp = edit_account(fb_legacy, 'fb-old')
check('4. an unchanged recorded network is not asked again', resp.status_code == 200, resp.text)

tt_legacy, err = seed_legacy('P:tt-old', 'old2', {'platform': 'tiktok'}, external_id='tt-old')
resp = edit_account(tt_legacy, 'ig-other')
check(
    '4. a legacy account repointed to Instagram needs the ack',
    is_covered_refusal(resp),
    resp.text,
)
check(
    '4. the refused repoint changed nothing',
    channel_accounts.get_account(tt_legacy).get('external_id') == 'tt-old',
    channel_accounts.get_account(tt_legacy),
)

no_identity, err = seed_legacy('P:ig-noid', 'old3', {})
resp = edit_account(no_identity, 'ig-noid')
check(
    '4. a legacy account with no recorded identity is not waved through',
    resp.status_code == 400,
    resp.text,
)

tiktok_account = next(
    acc for acc in channel_accounts.list_accounts('bridge') if acc.get('external_id') == 'tt-shop'
)
resp = edit_account(tiktok_account['id'], 'ig-moved')
check(
    '4. an edit that moves a TikTok account to Instagram needs the ack',
    is_covered_refusal(resp),
    resp.text,
)
resp = edit_account(tiktok_account['id'], 'ig-moved', ack='instagram')
check('4. with the ack the move goes through', resp.status_code == 200, resp.text)

# Part 5: `_token_form` keeps a valid `options.network` and blanks an invalid one.
import types  # noqa: E402

fake_channel = types.ModuleType('stand_in')
fake_channel.TOKEN_FORM = {
    'fields': [
        {
            'key': 'account_id',
            'type': 'select',
            'label': 'A',
            'options': {
                'url': '/ext/bridge-pack/accounts',
                'list': 'accounts',
                'network': 'platform',
            },
        },
        {
            'key': 'b',
            'type': 'select',
            'label': 'B',
            'options': {'url': '/ext/bridge-pack/x', 'network': 'Bad Key'},
        },
    ]
}
fields = {field['key']: field for field in channels._token_form(fake_channel)['fields']}
check('5. options.network kept', fields['account_id']['options']['network'] == 'platform', fields)
check('5. a bad options.network is dropped', fields['b']['options']['network'] == '', fields)

print('\n' + ('ALL OK' if not failures else f'{len(failures)} FAIL: {failures}'))
raise SystemExit(1 if failures else 0)
