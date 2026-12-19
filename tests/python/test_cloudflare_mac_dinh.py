"""Cloudflare comes built into Naota as a connector, the same way GitHub does.

    python tests/run.py cloudflare_mac_dinh

Before, Cloudflare was only in the Naota Store (pack `naota.cloudflare`, and later
`naota.cloudflare-oauth` for signing in on the web). Both ways of connecting now sit in
`system/mcp-catalog.json` and share one group card.

What this file holds in place:
1. The core offers both ways (pasting a token, signing in with OAuth) inside one group; the
   `execute` tool is still flagged dangerous and Read-only stays the default.
2. On a machine that installed the store pack before this release there is no red "id đã có
   trong kho" error. A pack the core names in `thay_goi` steps aside for that id without a
   fuss, and the existing connection keeps working on the core version.
3. Only those packs get that pass: a foreign pack that declares id `cloudflare` is still
   refused as it was before.

Runs without pytest or network and never touches the real `STATE_DIR/packs`.
"""

from _paths import ROOT
import json
import os
import sys
import tempfile
from pathlib import Path

import mcp_catalog
import packs

failures = []

OFFICIAL_URL = 'https://mcp.cloudflare.com/mcp'
# The store packs the core now replaces, each with the connector id it used to bring.
REPLACED_PACKS = (
    ('naota.cloudflare', 'cloudflare'),
    ('naota.cloudflare-oauth', 'cloudflare-oauth'),
)


def check(name, cond) -> None:
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


def manifest_text(pack_id):
    lines = [
        'format: naota-pack',
        'spec: 1',
        f'id: {pack_id}',
        'version: 1.0.1',
        'name: {vi: "Cloudflare"}',
        'compat: {app: ">=0.1.0"}',
        'provides:',
        '  connectors: [connectors/c.json]',
    ]
    return '\n'.join(lines) + '\n'


def connector_text(connector_id):
    token_field = {'key': 'api_token', 'label': 'API token'}
    connector = {
        'id': connector_id,
        'name': 'Cloudflare',
        'transport': 'http',
        'url': 'https://vi-du.dev/mcp',
        'auth': {'type': 'apikey', 'fields': [token_field]},
    }
    return json.dumps(connector) + '\n'


def install_fake_pack(store_dir, pack_id, connector_id) -> None:
    pack_dir = store_dir / pack_id
    (pack_dir / 'connectors').mkdir(parents=True, exist_ok=True)
    (pack_dir / 'naota-pack.yaml').write_text(manifest_text(pack_id), encoding='utf-8')
    (pack_dir / 'connectors' / 'c.json').write_text(connector_text(connector_id), encoding='utf-8')


def reset_caches() -> None:
    packs.invalidate()
    mcp_catalog._cache.update(sig=None, by_id={})


def auth(entry):
    return entry.get('auth') or {}


def check_core_catalog():
    catalog = mcp_catalog.tat_ca()
    by_token = catalog.get('cloudflare') or {}
    by_oauth = catalog.get('cloudflare-oauth') or {}
    check('lõi có connector cloudflare (dán API token)', auth(by_token).get('type') == 'apikey')
    check(
        'lõi có connector cloudflare-oauth (đăng nhập web)', auth(by_oauth).get('type') == 'oauth'
    )
    check(
        'đường OAuth tự đăng ký (không khai authorize_url, không bắt dán client id)',
        not auth(by_oauth).get('authorize_url') and not auth(by_oauth).get('fields'),
    )
    check(
        'hai cách cùng một máy chủ MCP chính chủ',
        by_token.get('url') == by_oauth.get('url') == OFFICIAL_URL,
    )
    check(
        'hai cách gom chung nhóm cloudflare',
        by_token.get('group') == by_oauth.get('group') == 'cloudflare',
    )
    logo_exists = (ROOT / 'dashboard' / 'logos' / 'cloudflare.jpg').is_file()
    for entry in (by_token, by_oauth):
        label = entry.get('id')
        danger = (entry.get('tool_meta') or {}).get('danger') or []
        check(f'{label}: execute ở nhóm danger', 'execute' in danger)
        check(f'{label}: mặc định Chỉ đọc', entry.get('default_perm') == 'readonly')
        check(f'{label}: có group_line', bool(entry.get('group_line')))
        check(
            f'{label}: logo nằm trong app',
            entry.get('icon') == '/static/logos/cloudflare.jpg' and logo_exists,
        )
    check(
        'lõi khai đúng gói mình thay',
        by_token.get('thay_goi') == ['naota.cloudflare']
        and by_oauth.get('thay_goi') == ['naota.cloudflare-oauth'],
    )


def check_installed_packs():
    by_id = {pack['id']: pack for pack in packs.installed()}
    for pack_id, connector_id in REPLACED_PACKS:
        pack = by_id.get(pack_id) or {}
        check(
            f'{pack_id} đã cài từ trước: không báo lỗi đỏ',
            pack.get('ok') and not pack.get('error'),
        )
        check(f'{pack_id}: không góp connector trùng', pack.get('connectors') == [])
        check(f'{pack_id}: ghi nhận id đã có sẵn trong lõi', pack.get('built_in') == [connector_id])

    foreign = by_id.get('acme.gian') or {}
    check(
        'gói lạ khai id cloudflare vẫn bị từ chối',
        foreign.get('connectors') == [] and 'đã có trong kho' in (foreign.get('error') or ''),
    )
    running = mcp_catalog.get('cloudflare') or {}
    check(
        'connector cloudflare đang chạy là bản của lõi, không phải của gói',
        bool(running) and not running.get('_pack') and running.get('url') == OFFICIAL_URL,
    )
    shown = {entry['id'] for entry in mcp_catalog.public_catalog()}
    check('trang Kết nối thấy cả hai cách', {'cloudflare', 'cloudflare-oauth'} <= shown)


def check_with_old_store_packs():
    # Plant the two replaced packs plus an impostor in a throwaway store folder.
    with tempfile.TemporaryDirectory() as scratch:
        store_dir = Path(scratch) / 'packs'
        store_dir.mkdir()
        real_store = packs.PACKS_DIR
        packs.PACKS_DIR = store_dir
        disable_flag = os.environ.pop('NAOTA_DISABLE_PACKS', None)
        try:
            for pack_id, connector_id in REPLACED_PACKS:
                install_fake_pack(store_dir, pack_id, connector_id)
            install_fake_pack(store_dir, 'acme.gian', 'cloudflare')
            reset_caches()
            check_installed_packs()
        finally:
            packs.PACKS_DIR = real_store
            if disable_flag is not None:
                os.environ['NAOTA_DISABLE_PACKS'] = disable_flag
            reset_caches()


check_core_catalog()
check_with_old_store_packs()

if failures:
    print(f'\nFAIL - test_cloudflare_mac_dinh: {len(failures)} lỗi: {failures}')
    sys.exit(1)
print('\nOK - test_cloudflare_mac_dinh: tất cả pass')
