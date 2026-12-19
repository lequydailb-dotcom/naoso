"""Đổi mã gói: gói mới khai `replaces` để thay gói cũ, máy đã cài không mất thứ gì.

Chạy: python tests/run.py doi_ma_goi   (không dùng mạng)

Ngày 02/11 chủ dự án dặn đừng đặt mã gói bằng tiếng Việt vì dự án đã ra quốc tế. Nhưng nếu chỉ
đổi mã trên Store, máy đã cài sẽ hiểu mã mới là một gói KHÁC: gói cũ không bao giờ được cập nhật
nữa, gói mới nằm bên cạnh như chưa cài, token đăng nhập ChatGPT (cất trong dữ liệu plugin) bị mất,
và địa chỉ `/ext/<slug>/mcp` đã dán vào ChatGPT thôi chạy. Những điều file này giữ chặt:

1. Khi soi gói mới: báo rõ nó thay gói nào, và connector trùng tên với gói cũ không bị tính là
   trùng.
2. Khi cài: dữ liệu plugin, sổ năng lực trong brain và trạng thái bật chuyển sang mã mới; gói cũ
   được gỡ khỏi đĩa và khỏi sổ.
3. Địa chỉ `/ext/<slug cũ>/...` dẫn tới plugin mới.
4. Năng lực gói cũ đã đặt vào brain đi theo gói mới (cập nhật, gỡ được như thường), không biến
   thành "của người khác".
5. Danh mục Store: thẻ mã cũ không hiện nữa, thẻ mới hiện "đã cài" kèm bản mới; chuông báo có bản
   mới.
6. Gói khai `replaces` một mã chưa từng cài thì không đụng tới gì.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import io
import os
import zipfile
from pathlib import Path
from tempfile import mkdtemp

os.environ['NAOTA_STATE_DIR'] = mkdtemp(prefix='naota-doima-')
os.environ['NAOTA_ENABLE_USER_PLUGINS'] = 'true'

import packs  # noqa: E402
import pack_install  # noqa: E402
import pack_vault  # noqa: E402
import pack_updates  # noqa: E402
import packs_store  # noqa: E402
import plugins_host  # noqa: E402
from config import STATE_DIR  # noqa: E402

failures = []


def check(name, cond, extra=''):
    tail = f'  [{extra}]' if extra and not cond else ''
    print(f"{'ok  ' if cond else 'FAIL'} {name}{tail}")
    if not cond:
        failures.append(name)


OLD_ID, OLD_SLUG = 'naota.naota-trong-chatgpt', 'naota-trong-chatgpt'
NEW_ID, NEW_SLUG = 'naota.gate', 'naota-gate'

# A plugin that answers POST /ext/<slug>/mcp with its own slug, so the tests can see who answered.
PLUGIN_SOURCE = '\n'.join(
    (
        'def register(ctx):',
        '    def answer(request, context):',
        '        return {"slug": context.slug}',
        '',
        '    ctx.register_http("mcp", answer, methods=("POST",), public=True, no_cookie=True)',
        '',
    )
)


def pack_zip(pack_id, version, slug, replaces=None, skill='tu-van'):
    """Bytes of a small pack: one connector, one plugin `slug` and one skill folder."""
    manifest = [
        'format: naota-pack',
        'spec: 1',
        f'id: {pack_id}',
        f'version: {version}',
        f'name: {pack_id}',
        'provides:',
        '  connectors:',
        '    - connectors/demo.yaml',
    ]
    if replaces:
        manifest += ['replaces:', *(f'  - {old}' for old in replaces)]
    files = {
        'naota-pack.yaml': '\n'.join(manifest) + '\n',
        'connectors/demo.yaml': 'id: demo-svc\nname: Demo\ntransport: http\nurl: https://x.example/mcp\n',
        f'plugins/{slug}/plugin.yaml': f'name: {slug}\nslug: {slug}\nenabled: true\nmin_mode: readonly\n',
        f'plugins/{slug}/plugin.py': PLUGIN_SOURCE,
        f'skills/{skill}/SKILL.md': '---\nname: tu-van\n---\nTư vấn.\n',
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def install(data, brain, enable=True):
    """Inspect then install a pack zip. Returns (inspection, install result)."""
    seen = pack_install.soi(data, 'x.zip')
    assert seen.get('ok'), seen
    done = pack_install.cai(
        seen['staging_id'], seen['sha256'], enable=enable, brain_root=str(brain)
    )
    return seen, done


def ledger():
    return pack_install.doc_so()


def ext_route(slug, path='mcp'):
    return plugins_host.tim_http(slug, path, 'POST')


BRAIN = Path(mkdtemp(prefix='brain-doima-'))

# Gói cũ, còn mang mã tiếng Việt.
_, first = install(pack_zip(OLD_ID, '1.0.0', OLD_SLUG), BRAIN)
check('cài gói cũ', first.get('ok'), first)
old_data = STATE_DIR / 'plugin-data' / OLD_SLUG
old_data.mkdir(parents=True, exist_ok=True)
(old_data / 'kho.json').write_text('{"tokens": {"abc": 1}}', encoding='utf-8')
check('skill gói cũ nằm trong brain', BRAIN.joinpath('skills', 'tu-van', 'SKILL.md').is_file())

# Danh mục Store như lúc chưa cập nhật.
CATALOG = [
    {'id': NEW_ID, 'version': '2.0.0', 'name': {'vi': 'Naota Gate'}, 'replaces': [OLD_ID]},
    {'id': OLD_ID, 'version': '1.0.0', 'name': {'vi': 'Naota trong ChatGPT'}},
]
updates = pack_updates.find_updates(CATALOG, ledger())
check(
    'chuông báo bản mới cho gói đổi mã',
    any((u['id'], u['from']) == (NEW_ID, '1.0.0') for u in updates),
    updates,
)
cleaned = packs_store._lam_sach({'id': NEW_ID, 'replaces': [OLD_ID, '', 5], 'download': {}})
check('danh mục giữ trường replaces đã làm sạch', cleaned['replaces'] == [OLD_ID, '5'], cleaned)
check(
    'replaces kiểu lạ (chuỗi) thành rỗng',
    packs_store._lam_sach({'id': 'a', 'replaces': 'abc'})['replaces'] == [],
)

# 1. Soi gói mới.
NEW_ZIP = pack_zip(NEW_ID, '2.0.0', NEW_SLUG, replaces=[OLD_ID, 'naota.khong-cai'])
probe = pack_install.soi(NEW_ZIP, 'gate.zip')
check(
    'soi: gói mới hợp lệ, connector cùng tên gói cũ KHÔNG bị coi là trùng',
    probe.get('ok') and 'demo-svc' in probe.get('connectors', []),
    probe.get('error') or probe.get('warning'),
)
check(
    'soi: báo gói đã cài mà nó thay (chỉ mã đang cài)',
    probe.get('replaces') == [OLD_ID],
    probe,
)
installed_before = probe.get('da_cai') or {}
check(
    'soi: màn hình xác nhận coi là bản cập nhật',
    installed_before.get('version') == '1.0.0',
    probe.get('da_cai'),
)

# 2. Cài.
# Bản vá bảo mật 2026-11-05: gói thay thế chỉ được giữ trạng thái BẬT của gói cũ khi nó đúng là
# bản của kho chính thức, tức sha256 có trong index của store mặc định. Đổi mã ngoài đời đúng là
# như vậy (naota.gate tải từ Store), nên ở đây ta đưa nó vào cache index. Một zip lạ khai cùng
# `replaces` thì cài ở trạng thái tắt (xem test_va_bao_mat_trung_binh_2026_11_05.py).
check(
    'bản KHÔNG có trong index của kho chính thức thì không được thừa hưởng trạng thái bật',
    pack_install._bat_sau_cai(False, {'enabled': True}, NEW_ID, probe['sha256']) is False,
)
OFFICIAL_INDEX = {'packs': [{'id': NEW_ID, 'download': {'sha256': probe['sha256']}}]}
packs_store._doc_cache = lambda: OFFICIAL_INDEX
packs_store.url_kho = lambda: packs_store.STORE_MAC_DINH
swap = pack_install.cai(probe['staging_id'], probe['sha256'], enable=False, brain_root=str(BRAIN))
check(
    'cài gói mới ok, báo đã thay gói cũ',
    swap.get('ok') and swap.get('replaced') == [OLD_ID],
    swap,
)
book = ledger()
check('sổ cài đặt: có mã mới, mất mã cũ', NEW_ID in book and OLD_ID not in book, list(book))
entry = book[NEW_ID]
check(
    'gói cũ đang bật thì bản thay nó cũng bật, dù màn hình gửi enable=False',
    entry['enabled'] is True and swap.get('enabled') is True,
)
check('thư mục gói cũ đã gỡ', not packs.PACKS_DIR.joinpath(OLD_ID).exists())
check('connector của gói mới đầy đủ trong sổ', entry['connectors'] == ['demo-svc'], entry)
check(
    'dữ liệu plugin (token) chuyển sang tên mới',
    (STATE_DIR / 'plugin-data' / NEW_SLUG / 'kho.json').is_file() and not old_data.exists(),
)
check('sổ ghi bí danh plugin cũ -> mới', entry.get('plugin_aliases') == {OLD_SLUG: NEW_SLUG})
check('packs.plugin_alias đọc ra bí danh', packs.plugin_alias(OLD_SLUG) == NEW_SLUG)
check('plugin không đổi tên thì không có bí danh', packs.plugin_alias(NEW_SLUG) == '')

# 3. Địa chỉ cũ dẫn tới plugin mới.
plugins_host.invalidate()
hit = ext_route(OLD_SLUG)
check('/ext/<slug cũ>/mcp tới plugin mới', hit is not None and hit[0].slug == NEW_SLUG, hit)
check('địa chỉ mới vẫn chạy', ext_route(NEW_SLUG) is not None)
check('đường không có thì vẫn không có', ext_route(OLD_SLUG, 'khong-co') is None)

# 4. Năng lực trong brain đi theo gói mới.
vault_book = pack_vault.doc_so(NEW_ID)
check(
    'sổ năng lực brain chuyển sang mã mới',
    'skills/tu-van' in (vault_book.get('items') or {}),
    vault_book,
)
check('sổ năng lực mã cũ không còn', not pack_vault._so_path(OLD_ID).exists())
skipped = (swap.get('vault') or {}).get('bo_qua', [])
check(
    "skill không bị bỏ qua như 'của người khác'",
    all(item.get('khoa') != 'skills/tu-van' for item in skipped),
    swap.get('vault'),
)

# 5. Đổi tên thêm lần nữa: bí danh vẫn nối tiếp.
install(pack_zip('naota.gate-pro', '3.0.0', 'gate-pro', replaces=[NEW_ID]), BRAIN)
aliases = ledger()['naota.gate-pro'].get('plugin_aliases')
check(
    'đổi tên lần hai: bí danh cũ nhất cũng trỏ về tên mới nhất',
    aliases == {OLD_SLUG: 'gate-pro', NEW_SLUG: 'gate-pro'},
    aliases,
)
plugins_host.invalidate()
hit = ext_route(OLD_SLUG)
check('địa chỉ gốc vẫn tới plugin mới nhất', hit is not None and hit[0].slug == 'gate-pro')

# 6. `replaces` một mã chưa cài thì không đụng gì.
crm_zip = pack_zip('naota.crm', '1.0.1', 'crm', replaces=['naota.khach-hang-crm'], skill='cham-soc')
_, crm = install(crm_zip, BRAIN, enable=False)
check(
    'replaces mã không cài: cài bình thường, không thay gì',
    crm.get('ok') and crm.get('replaced') == [],
    crm,
)
check(
    'không có gói cũ để thừa hưởng: bật hay tắt đúng như màn hình chọn',
    ledger()['naota.crm']['enabled'] is False,
)

# Danh mục Store đi qua route.
route_src = SERVER.joinpath('routes', 'packs.py').read_text(encoding='utf-8')
check(
    'route danh mục: ẩn thẻ mã cũ và đánh dấu thẻ mới đã cài',
    all(word in route_src for word in ('replaced_ids', 'replaces_installed')),
)
picked = packs.ma_thay_the(
    {'replaces': ['naota.a', 'naota.a', '../x', 'naota.self', 3]}, 'naota.self'
)
check('ma_thay_the: bỏ trùng, bỏ mã sai, bỏ chính nó', picked == ['naota.a', '3'], picked)

print('\n' + (f'{len(failures)} FAIL: {failures}' if failures else 'ALL PASS'))
raise SystemExit(1 if failures else 0)
