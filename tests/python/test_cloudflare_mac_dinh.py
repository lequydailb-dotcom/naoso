"""Cloudflare ships with Naota as a built-in connector, alongside GitHub.

    python tests/run.py cloudflare_mac_dinh

It used to exist only in the Naota Store (pack `naota.cloudflare`, later also
`naota.cloudflare-oauth` for the web sign-in). Both ways now live in
`system/mcp-catalog.json`, shown under one group card.

Three things are guarded:
1. The core offers both ways (paste a token, OAuth sign-in) in one group, with the
   `execute` tool still marked dangerous and Read-only as the default.
2. A machine that installed the store pack before this release gets no red "id đã có
   trong kho" error: a pack the core lists in `thay_goi` quietly yields that id to the
   core, and the existing connection carries on with the core version.
3. That way out is NOT open to other packs: a foreign pack declaring id `cloudflare` is
   still rejected as before.

No pytest, no network, and the real `STATE_DIR/packs` is never touched.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

import mcp_catalog
import packs

_fails = []

OFFICIAL_URL = 'https://mcp.cloudflare.com/mcp'
REPLACED_PACKS = (
    ('naota.cloudflare', 'cloudflare'),
    ('naota.cloudflare-oauth', 'cloudflare-oauth'),
)

PACK_MANIFEST = """format: naota-pack
spec: 1
id: {pid}
version: 1.0.1
name: {{vi: "Cloudflare"}}
compat: {{app: ">=0.1.0"}}
provides:
  connectors: [connectors/c.json]
"""

PACK_CONNECTOR = """{{"id": "{cid}", "name": "Cloudflare", "transport": "http", "url": "https://vi-du.dev/mcp",
 "auth": {{"type": "apikey", "fields": [{{"key": "api_token", "label": "API token"}}]}}}}
"""


def check(name, cond) -> None:
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


def write_pack(packs_root, pack_id, connector_id) -> None:
    connectors_dir = packs_root / pack_id / 'connectors'
    connectors_dir.mkdir(parents=True, exist_ok=True)
    manifest = PACK_MANIFEST.format(pid=pack_id)
    (packs_root / pack_id / 'naota-pack.yaml').write_text(manifest, encoding='utf-8')
    connector = PACK_CONNECTOR.format(cid=connector_id)
    (connectors_dir / 'c.json').write_text(connector, encoding='utf-8')


def forget_caches() -> None:
    packs.invalidate()
    mcp_catalog._cache.update(sig=None, by_id={})


def auth_of(row):
    return row.get('auth') or {}


# --- 1. What the core catalog provides ------------------------------------------------------
core = mcp_catalog.tat_ca()
token_row = core.get('cloudflare') or {}
oauth_row = core.get('cloudflare-oauth') or {}
check('lõi có connector cloudflare (dán API token)', auth_of(token_row).get('type') == 'apikey')
check(
    'lõi có connector cloudflare-oauth (đăng nhập web)',
    auth_of(oauth_row).get('type') == 'oauth',
)
check(
    'đường OAuth tự đăng ký (không khai authorize_url, không bắt dán client id)',
    not auth_of(oauth_row).get('authorize_url') and not auth_of(oauth_row).get('fields'),
)
check(
    'hai cách cùng một máy chủ MCP chính chủ',
    token_row.get('url') == oauth_row.get('url') == OFFICIAL_URL,
)
check(
    'hai cách gom chung nhóm cloudflare',
    token_row.get('group') == oauth_row.get('group') == 'cloudflare',
)
logo_on_disk = (ROOT / 'dashboard' / 'logos' / 'cloudflare.jpg').is_file()
for row in (token_row, oauth_row):
    row_id = row.get('id')
    dangerous_tools = (row.get('tool_meta') or {}).get('danger') or []
    check(f'{row_id}: execute ở nhóm danger', 'execute' in dangerous_tools)
    check(f'{row_id}: mặc định Chỉ đọc', row.get('default_perm') == 'readonly')
    check(f'{row_id}: có group_line', bool(row.get('group_line')))
    check(
        f'{row_id}: logo nằm trong app',
        row.get('icon') == '/static/logos/cloudflare.jpg' and logo_on_disk,
    )
check(
    'lõi khai đúng gói mình thay',
    token_row.get('thay_goi') == ['naota.cloudflare']
    and oauth_row.get('thay_goi') == ['naota.cloudflare-oauth'],
)

# --- 2 and 3. Old store packs still installed, plus an impostor ---------------------------
with tempfile.TemporaryDirectory() as work_dir:
    fake_store = Path(work_dir) / 'packs'
    fake_store.mkdir()
    real_packs_dir, packs.PACKS_DIR = packs.PACKS_DIR, fake_store
    saved_disable_flag = os.environ.pop('NAOTA_DISABLE_PACKS', None)
    try:
        for pack_id, connector_id in REPLACED_PACKS:
            write_pack(fake_store, pack_id, connector_id)
        write_pack(fake_store, 'acme.gian', 'cloudflare')
        forget_caches()

        installed = {pack['id']: pack for pack in packs.installed()}
        for pack_id, connector_id in REPLACED_PACKS:
            pack = installed.get(pack_id) or {}
            check(
                f'{pack_id} đã cài từ trước: không báo lỗi đỏ',
                pack.get('ok') and not pack.get('error'),
            )
            check(f'{pack_id}: không góp connector trùng', pack.get('connectors') == [])
            check(
                f'{pack_id}: ghi nhận id đã có sẵn trong lõi',
                pack.get('built_in') == [connector_id],
            )

        impostor = installed.get('acme.gian') or {}
        check(
            'gói lạ khai id cloudflare vẫn bị từ chối',
            impostor.get('connectors') == [] and 'đã có trong kho' in (impostor.get('error') or ''),
        )
        active = mcp_catalog.get('cloudflare') or {}
        check(
            'connector cloudflare đang chạy là bản của lõi, không phải của gói',
            bool(active) and not active.get('_pack') and active.get('url') == OFFICIAL_URL,
        )
        listed_ids = {row['id'] for row in mcp_catalog.public_catalog()}
        check('trang Kết nối thấy cả hai cách', {'cloudflare', 'cloudflare-oauth'} <= listed_ids)
    finally:
        packs.PACKS_DIR = real_packs_dir
        if saved_disable_flag is not None:
            os.environ['NAOTA_DISABLE_PACKS'] = saved_disable_flag
        forget_caches()

if _fails:
    print(f'\nFAIL - test_cloudflare_mac_dinh: {len(_fails)} lỗi: {_fails}')
    sys.exit(1)
print('\nOK - test_cloudflare_mac_dinh: tất cả pass')
