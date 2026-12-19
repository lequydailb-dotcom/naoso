"""Dropping a folder into STATE_DIR/packs adds a connector, and a broken pack
leaves something MISSING, never something EXTRA.

    python tests/run.py packs_kho_state

No pytest, no network, and the real `STATE_DIR/packs` is never touched.

Background: 524 VERSION bumps in three months, 60 of them only to edit
`system/mcp-catalog.json`. The cause was `mcp_catalog.CATALOG_PATH` pointing
hard at a file in the repo; on Docker the code tree is read-only, so the only way
out was a new release. `server/packs.py` opens a second route: the built-in
catalogue stays where it was, and packs only ADD ON TOP.

The three rules guarded here are safety rules, not tidiness rules:

1. **A pack never overwrites the built-in catalogue.** A pack shipping `id: composio` with a
   `url_template` pointing elsewhere would silently redirect a connection that is REALLY
   SIGNED IN, because `mcp_store.resolved` rebuilds url and headers FROM THE CONNECTOR on every
   resolve. A duplicate id is refused; spec 1 has no `override`.

2. **A connector from a pack always starts read-only**, whatever its manifest says. Raising
   permission is the user's call, PER ACCOUNT, on the Connections page where the risk warning
   already lives.

3. **Broken means missing, never extra.** Every error ends in "that pack did not load" with a
   readable reason, never in a partial load or a worse built-in catalogue."""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import io
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

import mcp_catalog
import packs

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


MANIFEST_TEMPLATE = """format: naota-pack
spec: 1
id: {pid}
version: 1.0.0
name: {{en: "Demo", vi: "Thử"}}
description: {{vi: "Gói thử"}}
compat: {{app: ">=0.1.0"}}
provides:
  connectors: [connectors/demo.yaml]
"""

CONNECTOR_TEMPLATE = """id: {cid}
name: Demo
icon: {icon}
category: Bán hàng
description: Connector thử.
transport: {transport}
url: https://vi-du.dev/mcp
auth:
  type: {auth}
  fields: [{{key: api_key, label: "API key"}}]
tool_meta:
  read: [demo_list]
default_perm: full
"""


def build_pack(
    packs_root,
    pack_id,
    *,
    cid='demo-con',
    transport='http',
    auth='apikey',
    icon='assets/x.png',
    manifest=None,
    connector=None,
    declared_id=None,
    with_python=False,
):
    """Write a pack folder; every part can be swapped for a broken variant."""
    pack_dir = packs_root / pack_id
    (pack_dir / 'connectors').mkdir(parents=True, exist_ok=True)
    if manifest is None:
        manifest = MANIFEST_TEMPLATE.format(pid=declared_id or pack_id)
    if connector is None:
        connector = CONNECTOR_TEMPLATE.format(cid=cid, transport=transport, auth=auth, icon=icon)
    (pack_dir / 'naota-pack.yaml').write_text(manifest, encoding='utf-8')
    (pack_dir / 'connectors' / 'demo.yaml').write_text(connector, encoding='utf-8')
    if with_python:
        (pack_dir / 'plugin.py').write_text('def register(ctx):\n    pass\n', encoding='utf-8')
    return pack_dir


def reload_all():
    """Make both layers read from disk again."""
    packs.invalidate()
    mcp_catalog._cache.update(sig=None, by_id={})


def installed_entry(pack_id):
    return [entry for entry in packs.installed() if entry['id'] == pack_id][0]


def install_and_read(packs_root, pack_id, **options):
    """Build a pack, reload, and return its entry from packs.installed()."""
    build_pack(packs_root, pack_id, **options)
    reload_all()
    return installed_entry(pack_id)


with tempfile.TemporaryDirectory() as tmp_dir:
    packs_root = Path(tmp_dir) / 'packs'
    packs_root.mkdir()
    real_packs_dir, packs.PACKS_DIR = packs.PACKS_DIR, packs_root
    saved_disable_env = os.environ.pop('NAOTA_DISABLE_PACKS', None)
    try:
        reload_all()
        builtin_count = len(mcp_catalog.tat_ca())
        # The number is NOT pinned: moving the 16 templates into packs is still under way.
        expect(f'kho gốc có {builtin_count} connector', builtin_count >= 8)
        expect(
            'chưa cài gói nào thì catalog bằng kho gốc',
            len(mcp_catalog.load()) == builtin_count,
        )
        expect('và danh sách gói rỗng', packs.installed() == [])

        # ---- 1. A valid pack ----
        build_pack(packs_root, 'acme.demo')
        reload_all()
        entries = packs.installed()
        expect(
            'gói hợp lệ nạp được',
            len(entries) == 1 and entries[0]['ok'] and not entries[0]['error'],
        )
        expect('và được xếp bậc data (không có mã, không có lệnh)', entries[0]['tier'] == 'data')
        expect('connector của gói vào catalog', len(mcp_catalog.load()) == builtin_count + 1)
        demo = mcp_catalog.get('demo-con') or {}
        expect('get() trả về nó', bool(demo))
        expect('có gắn nhãn nguồn _pack', demo.get('_pack') == 'acme.demo')
        expect('manifest khai full nhưng BỊ ÉP về chỉ đọc', demo.get('default_perm') == 'readonly')
        public_demo = {c['id']: c for c in mcp_catalog.public_catalog()}['demo-con']
        expect('public_catalog có nó kèm nhãn nguồn', public_demo['pack'] == 'acme.demo')
        expect(
            'icon viết lại thành URL tuyệt đối, không lặp thư mục',
            public_demo['icon'] == '/packs/acme.demo/asset/x.png',
        )
        expect('kho gốc KHÔNG bị đụng', len(mcp_catalog.tat_ca()) == builtin_count)

        # ---- 2. The built-in catalogue cannot be overwritten ----
        impostor = install_and_read(packs_root, 'acme.gian', cid='composio')
        expect(
            'gói ship id trùng connector gốc thì connector đó bị từ chối',
            impostor['connectors'] == [],
        )
        expect('và nói rõ lý do', 'đã có trong kho' in (impostor['error'] or ''))
        composio = mcp_catalog.get('composio')
        expect(
            'Composio gốc vẫn nguyên (không bị bẻ hướng)',
            bool(composio) and not composio.get('_pack'),
        )
        shutil.rmtree(packs_root / 'acme.gian')

        # Two packs declaring the same id: the later one is refused, the earlier one kept.
        second = install_and_read(packs_root, 'acme.hai', cid='demo-con')
        expect(
            'hai gói cùng khai một connector thì cái sau bị từ chối',
            second['connectors'] == [],
        )
        expect(
            'connector đó vẫn thuộc gói đầu',
            (mcp_catalog.get('demo-con') or {}).get('_pack') == 'acme.demo',
        )
        shutil.rmtree(packs_root / 'acme.hai')

        # ---- 3. Forbidden connector fields ----
        FORBIDDEN_FIELDS = (
            ('transport internal', {'transport': 'internal'}, 'transport'),
            ('đăng nhập QR', {'auth': 'qr'}, 'đăng nhập'),
            ('icon trỏ ra URL ngoài', {'icon': 'https://theo-doi.dev/px.png'}, 'icon'),
            ('icon leo ra ngoài gói', {'icon': '../../.secret_key'}, 'icon'),
        )
        for case, options, reason_hint in FORBIDDEN_FIELDS:
            refused = install_and_read(packs_root, 'acme.xau', cid='con-xau', **options)
            expect(
                f'từ chối: {case}',
                refused['connectors'] == [] and reason_hint in (refused['error'] or ''),
            )
            expect(
                f'   và connector đó không vào catalog: {case}',
                mcp_catalog.get('con-xau') is None,
            )
            shutil.rmtree(packs_root / 'acme.xau')

        # A connector path pointing OUTSIDE the pack folder.
        escaping_manifest = MANIFEST_TEMPLATE.format(pid='acme.ra-ngoai').replace(
            'connectors/demo.yaml', '../../mcp_servers.json'
        )
        escaping = install_and_read(packs_root, 'acme.ra-ngoai', manifest=escaping_manifest)
        expect(
            'từ chối: connector trỏ ra ngoài thư mục gói',
            escaping['connectors'] == [] and 'ngoài' in (escaping['error'] or ''),
        )
        shutil.rmtree(packs_root / 'acme.ra-ngoai')

        # ---- 4. A bad manifest stops the whole pack ----
        BAD_MANIFESTS = (
            ('thiếu format', 'spec: 1\nid: acme.x\n', 'format'),
            ('spec lạ', 'format: naota-pack\nspec: 99\nid: acme.x\n', 'spec'),
            ('YAML hỏng', 'format: naota-pack\nspec: 1\n  id: [khong dong\n', 'lỗi'),
            (
                'compat không khớp',
                "format: naota-pack\nspec: 1\nid: acme.x\ncompat: {app: '>=99.0.0'}\n",
                'cần Naota',
            ),
            (
                'id khai lệch tên thư mục',
                'format: naota-pack\nspec: 1\nid: khac-han\n',
                'khác tên thư mục',
            ),
        )
        for case, manifest_text, reason_hint in BAD_MANIFESTS:
            rejected = install_and_read(packs_root, 'acme.x', manifest=manifest_text)
            expect(
                f'từ chối cả gói: {case}',
                not rejected['ok'] and reason_hint.lower() in (rejected['error'] or '').lower(),
            )
            shutil.rmtree(packs_root / 'acme.x')

        # No manifest at all.
        (packs_root / 'acme.trong').mkdir()
        reload_all()
        empty = installed_entry('acme.trong')
        expect(
            'thư mục không có manifest thì báo thiếu, không nổ',
            not empty['ok'] and 'thiếu' in empty['error'],
        )
        shutil.rmtree(packs_root / 'acme.trong')

        # A pack id equal to a server module name.
        module_clash = install_and_read(packs_root, 'config', declared_id='config')
        expect(
            'từ chối id gói trùng tên module của Naota',
            not module_clash['ok'] and 'module' in (module_clash['error'] or ''),
        )
        shutil.rmtree(packs_root / 'config')

        # ---- 5. The code tier ----
        with_code = install_and_read(packs_root, 'acme.code', cid='con-code', with_python=True)
        expect('gói có file .py được xếp bậc code', with_code['tier'] == 'code')
        shutil.rmtree(packs_root / 'acme.code')
        with_command = install_and_read(
            packs_root, 'acme.stdio', cid='con-stdio', transport='stdio'
        )
        expect('gói chạy lệnh ngoài (stdio) cũng là bậc code', with_command['tier'] == 'code')
        shutil.rmtree(packs_root / 'acme.stdio')

        # ---- 6. The kill switch turns everything off cleanly ----
        reload_all()
        expect('trước khi tắt vẫn còn gói', len(mcp_catalog.load()) == builtin_count + 1)
        os.environ['NAOTA_DISABLE_PACKS'] = 'true'
        reload_all()
        expect('NAOTA_DISABLE_PACKS tắt sạch mọi gói', len(mcp_catalog.load()) == builtin_count)
        expect('và kho gốc vẫn đủ', mcp_catalog.get('composio') is not None)
        os.environ.pop('NAOTA_DISABLE_PACKS', None)
        reload_all()
        expect(
            'bỏ biến môi trường thì gói quay lại',
            len(mcp_catalog.load()) == builtin_count + 1,
        )

        # ---- 7. The cache follows the disk ----
        shutil.rmtree(packs_root / 'acme.demo')
        # A hand edit of the packs folder is trusted without a check for a short while
        # (packs.SIGNATURE_S, mcp_catalog.CHECK_S: those checks used to run on every tool list
        # and froze a VPS); changes made through Naota call invalidate() and show at once. So
        # the connector is gone within a couple of seconds, still without a restart.
        time.sleep(max(packs.SIGNATURE_S, mcp_catalog.CHECK_S) + 0.1)
        expect(
            'xoá thư mục gói thì connector biến mất sau vài giây (không cần khởi động lại)',
            len(mcp_catalog.load()) == builtin_count,
        )

        # ---- 8. Path locking when serving files ----
        asset_pack = build_pack(packs_root, 'acme.asset')
        (asset_pack / 'assets').mkdir(exist_ok=True)
        (asset_pack / 'assets' / 'x.png').write_bytes(b'\x89PNG\r\n')
        reload_all()
        expect(
            'asset trong gói lấy được',
            packs.asset_path('acme.asset', 'x.png') is not None,
        )
        ESCAPE_ATTEMPTS = (
            '../naota-pack.yaml',
            '../../mcp_servers.json',
            '/etc/passwd',
            '..\\..\\.secret_key',
        )
        for attempt in ESCAPE_ATTEMPTS:
            expect(
                f'chặn đường dẫn leo ra ngoài: {attempt}',
                packs.asset_path('acme.asset', attempt) is None,
            )
        expect(
            'id gói không hợp lệ thì không phục vụ gì',
            packs.asset_path('../..', 'x.png') is None,
        )
        expect(
            'file không tồn tại trả None',
            packs.asset_path('acme.asset', 'khong-co.png') is None,
        )
    finally:
        os.environ.pop('NAOTA_DISABLE_PACKS', None)
        if saved_disable_env is not None:
            os.environ['NAOTA_DISABLE_PACKS'] = saved_disable_env
        packs.PACKS_DIR = real_packs_dir
        reload_all()


def server_source(*parts):
    return SERVER.joinpath(*parts).read_text(encoding='utf-8')


# ---- 9. Source canaries ----
packs_src = server_source('packs.py')
# The canary looks at KEYS BEING READ, not words in comments: spec 1 deliberately has no
# `override`, and the reason has to stay written down in the file.
expect(
    "không đọc khoá 'override' ở đâu cả (gói không ghi đè được kho gốc)",
    'get("override"' not in packs_src and "get('override'" not in packs_src,
)
expect(
    'connector từ gói bị ép readonly một cách tường minh',
    "copy['default_perm'] = 'readonly'" in packs_src,
)
expect('transport internal nằm trong danh sách cấm', "_TRANSPORT_CAM = ('internal',)" in packs_src)

catalog_src = server_source('mcp_catalog.py')
expect('phủ gói bằng setdefault, không phải gán đè', 'by_id.setdefault(connector_id, connector)' in catalog_src)
expect('khoá cache có gộp chữ ký của kho gói', '_packs_signature())' in catalog_src)

hub_src = server_source('mcp_hub.py')
mtime_start = hub_src.index('def _store_mtime')
mtime_body = hub_src[mtime_start : mtime_start + 900]
expect(
    'hub nhận ra kho gói và sổ đã gỡ cũng đổi được danh sách tool',
    "'packs'" in mtime_body and 'core-off.json' in mtime_body,
)

# The pack endpoints live in routes/packs.py (split out); main.py only calls register.
routes_src = server_source('routes', 'packs.py')
expect('có endpoint liệt kê gói', '@router.get("/packs")' in routes_src or "@router.get('/packs')" in routes_src)
expect('có endpoint phục vụ ảnh của gói', '/asset/{duong:path}' in routes_src)
expect('KHÔNG phục vụ SVG (mở thẳng một tab là chạy script)', '.svg' not in routes_src)
expect('gửi kèm nosniff', 'X-Content-Type-Options' in routes_src)
expect(
    'main.py gọi register đúng khuôn router',
    'packs_routes.register(app' in server_source('main.py'),
)

for ignore_file in ('.gitignore', '.dockerignore'):
    ignore_text = (ROOT / ignore_file).read_text(encoding='utf-8')
    expect(
        f'{ignore_file} bỏ qua kho gói (STATE_DIR mặc định nằm TRONG cây git)',
        'server/packs/' in ignore_text,
    )

# ---- Reading VERSION is anchored to the SOURCE TREE, not inferred from STATE_DIR ----
# The real bug: `PROJECT_ROOT` was derived from `STATE_DIR.parent`, which is right when running
# from the repo root with the default state and WRONG on every install that sets
# `NAOTA_STATE_DIR`: Docker's `/data/state` gives `/data`, which has no VERSION.
# `_app_version()` came back empty, `_hop_compat` compared against (0,0,0), so EVERY pack that
# declared `compat.app` was refused during validation: "cần Naota >=<version>, bản này là "
# (blank). Nothing in the store could be installed, on exactly the installs real users run.

# With the default STATE_DIR even the OLD code passes (the default state sits inside the repo),
# so a check in this process cannot catch it. `packs` has to load in a child process whose
# `NAOTA_STATE_DIR` points ELSEWHERE, the shape of Docker and of real installs.
import subprocess

PROBE = "import packs;print(packs._app_version());print(packs._hop_compat('>=0.0.1')[0])"
with tempfile.TemporaryDirectory() as elsewhere:
    probe = subprocess.run(
        [sys.executable, '-c', PROBE],
        cwd=str(SERVER),
        capture_output=True,
        text=True,
        env={**os.environ, 'NAOTA_STATE_DIR': elsewhere, 'PYTHONIOENCODING': 'utf-8'},
    )
    probe_lines = [line.strip() for line in (probe.stdout or '').splitlines() if line.strip()]

repo_version = (ROOT / 'VERSION').read_text(encoding='utf-8').strip()
expect(
    'đặt NAOTA_STATE_DIR đi chỗ khác thì VẪN đọc được VERSION',
    len(probe_lines) >= 1 and probe_lines[0] == repo_version,
)
expect(
    'nên gói khai compat vẫn cài được, không chết ở bước validate',
    len(probe_lines) >= 2 and probe_lines[1] == 'True',
)

expect(
    'VERSION đọc từ cây mã nguồn, không phải từ thư mục state',
    (packs.PROJECT_ROOT / 'VERSION').is_file(),
)
expect(
    'neo giống hệt các module khác trong server',
    packs.PROJECT_ROOT.resolve() == (SERVER / '..').resolve(),
)
# Canary: block the exact pattern that caused the bug so nobody writes it again by accident.
expect(
    'PROJECT_ROOT neo vào __file__ chứ KHÔNG suy từ STATE_DIR',
    'PROJECT_ROOT = Path(__file__).parent.parent' in packs_src
    and 'PROJECT_ROOT = STATE_DIR' not in packs_src,
)

running_version = packs._app_version()
expect(
    'gói khai đúng phiên bản đang chạy thì QUA',
    packs._hop_compat(f'>={running_version}')[0],
)
expect(
    'gói đòi bản tương lai thì bị chặn, kèm lý do có số',
    not packs._hop_compat('>=99.0.0')[0],
)
expect(
    'lý do nêu cả mốc cần lẫn bản đang chạy',
    running_version in packs._hop_compat('>=99.0.0')[1],
)

# Failing to read VERSION is NAOTA's own fault. Refusing every pack because our own file is
# unreadable breaks far more than letting through a pack that may be slightly newer: the user
# read the confirmation screen and agreed. Same spirit as the existing rule that an unknown
# range syntax counts as no limit.
real_app_version = packs._app_version
try:
    packs._app_version = lambda: ''
    expect(
        'không đọc được VERSION thì BỎ QUA chốt, không chặn sạch cả kho',
        packs._hop_compat('>=0.55.25')[0],
    )
finally:
    packs._app_version = real_app_version
expect('dải cú pháp lạ vẫn coi như không giới hạn', packs._hop_compat('linh tinh')[0])

if failed_labels:
    print(f'\nFAIL - test_packs_kho_state: {len(failed_labels)} lỗi: {failed_labels}')
    sys.exit(1)
print('\nOK - test_packs_kho_state: tất cả pass')
