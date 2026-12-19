"""Gỡ một kết nối phải dọn hết dấu vết của nó, và không bao giờ xoá lấn ra ngoài vùng được phép.

    python tests/run.py purge_ket_noi

Chạy thẳng bằng python, không cần mạng, không chạm STATE_DIR thật.

Chuyện đã gặp trên một máy thật: trong `server/connector-home/` còn 5 thư mục `zalo-*` không chủ,
dù `mcp_servers.json` đã hết kết nối Zalo, và một thư mục vẫn giữ credential đăng nhập. Tức là nút
"Xoá kết nối" để sót lại chính thứ người dùng muốn bỏ.

Có ba nguyên nhân, test này giữ cả ba:

1. Thứ tự gọi. Bản cũ của `/connect/delete` xoá hàng bằng `mcp_store.delete_connection` rồi mới
   gọi `mcp_hub.invalidate_cache`, mà hàm này lại tra `list_connections()` để biết phiên nào cần
   đóng. Hàng đã mất nên phiên không được đóng, tiến trình con sống thêm tới `_IDLE_TTL` = 900
   giây. Phải đóng phiên trước rồi mới xoá.

2. Hai kiểu tên thư mục. `mcp_store.resolved` đặt tên `<connector_id>-<slug>`, còn
   `zalo_login.start` đặt `zalo-<slug>-<sid6>` và lưu đường dẫn thật vào `config.home_dir`. Chỉ
   suy tên từ id và slug thì sót đúng loại thư mục quét QR sinh ra, loại có credential.

3. Chốt an toàn. Người dùng sửa được `config.home_dir` qua `POST /connect/update`; thiếu chốt thì
   xoá kết nối thành lệnh rmtree tới bất cứ đâu.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import asyncio
import json
import re
import sys
import tempfile
from pathlib import Path

import purge

failed_labels = []


def check(name, condition):
    print(('ok   ' if condition else 'FAIL ') + name)
    if not condition:
        failed_labels.append(name)


def make_home(root):
    home_root = root / 'connector-home'
    home_root.mkdir()
    return home_root


def read_jsonl(path):
    return [json.loads(row) for row in path.read_text(encoding='utf-8').splitlines() if row.strip()]


class Swaps:
    """Replace attributes for one block and put the originals back afterwards."""

    def __init__(self):
        self._saved = []

    def set(self, owner, name, value):
        self._saved.append((owner, name, getattr(owner, name)))
        setattr(owner, name, value)

    def restore(self):
        for owner, name, value in reversed(self._saved):
            setattr(owner, name, value)
        self._saved.clear()


# --- 1. Chốt an toàn: chỉ được xoá bên trong vùng home ----------------------------------------
is_safe = purge._an_toan_de_xoa
with tempfile.TemporaryDirectory() as scratch:
    root = Path(scratch)
    home = make_home(root)
    (home / 'that').mkdir()

    check('thư mục con có thật trong vùng: được xoá', is_safe(home / 'that', home))
    check('chính thư mục gốc của vùng: không cho', not is_safe(home, home))
    drive_root = Path('C:/' if sys.platform == 'win32' else '/')
    check('gốc ổ đĩa: không cho', not is_safe(drive_root, home))
    check('đi ngược ../.. ra khỏi vùng: không cho', not is_safe(home / '..' / '..', home))
    check('thư mục ngang hàng với vùng: không cho', not is_safe(root / 'khac', home))
    check('đường dẫn None: không cho', not is_safe(None, home))

    # Một symlink chĩa ra ngoài chỉ bị bắt khi resolve cả hai phía. Máy không cho tạo symlink
    # (Windows cần quyền riêng) thì bỏ qua, vì đó không phải lỗi của mã đang kiểm.
    outside = root / 'ngoai'
    outside.mkdir()
    try:
        (home / 'lien_ket').symlink_to(outside, target_is_directory=True)
        check('symlink chĩa ra ngoài vùng: không cho', not is_safe(home / 'lien_ket', home))
    except (OSError, NotImplementedError):
        print('bỏ qua symlink (hệ điều hành không cho tạo)')


# --- 2. Tìm thư mục home phải nhận cả hai kiểu tên ---------------------------------------------
with tempfile.TemporaryDirectory() as scratch:
    root = Path(scratch)
    swaps = Swaps()
    swaps.set(purge, 'HOME_DIR', make_home(root))
    try:
        home = purge.HOME_DIR
        # Kiểu zalo_login: tên có đuôi sid, đường dẫn thật nằm trong config.home_dir.
        qr_dir = home / 'zalo-vuong-a9bef8'
        qr_dir.mkdir()
        qr_conn = {
            'id': 'c1',
            'connector_id': 'zalo',
            'slug': 'vuong',
            'config': {'home_dir': str(qr_dir)},
        }
        check('nhận ra thư mục quét QR nhờ config.home_dir', qr_dir in purge._thu_muc_home(qr_conn))

        # Kiểu mcp_store.resolved: tên <connector_id>-<slug>, không có config.home_dir.
        derived_dir = home / 'notebooklm-tk-chinh'
        derived_dir.mkdir()
        derived_conn = {'id': 'c2', 'connector_id': 'notebooklm', 'slug': 'tk-chinh', 'config': {}}
        check(
            'nhận ra thư mục đặt tên theo id-slug', derived_dir in purge._thu_muc_home(derived_conn)
        )

        # config.home_dir chĩa ra ngoài vùng thì bị bỏ, không lọt vào danh sách xoá.
        precious_dir = root / 'thu-muc-quy'
        precious_dir.mkdir()
        rogue_conn = {
            'id': 'c3',
            'connector_id': 'zalo',
            'slug': 'x',
            'config': {'home_dir': str(precious_dir)},
        }
        check('home nằm ngoài vùng: không vào danh sách xoá', not purge._thu_muc_home(rogue_conn))
        check('thư mục ngoài vùng còn nguyên vẹn', precious_dir.is_dir())
    finally:
        swaps.restore()


# --- 3. Thứ tự: đóng phiên trước, xoá hàng sau --------------------------------------------------
# Đây là lỗi gốc, nên test ghi lại thứ tự lời gọi thật thay vì đọc mã nguồn.
import capability_registry  # noqa: E402
import connect_health  # noqa: E402
import mcp_catalog  # noqa: E402
import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402
import mcp_store  # noqa: E402
import oauth_mcp  # noqa: E402

with tempfile.TemporaryDirectory() as scratch:
    root = Path(scratch)
    for folder in ('connector-home', 'connector-cred', 'connector-files', 'purge-trash'):
        (root / folder).mkdir()
    session_dir = root / 'connector-home' / 'zalo-vuong-aa11bb'
    session_dir.mkdir()
    (session_dir / 'cred.json').write_text('{}', encoding='utf-8')
    connection = {
        'id': 'cid1',
        'connector_id': 'zalo',
        'slug': 'vuong',
        'label': 'Zalo của Vương',
        'secrets': {'x': 'enc:...'},
        'config': {'home_dir': str(session_dir)},
    }
    calls = []

    async def fake_close_now(key):
        calls.append('close_now')
        return True

    class FakeRegistry:
        def drop_connection(self, cid):
            calls.append('registry')
            return 1

    def fake_delete(cid):
        calls.append('delete_connection')
        return True

    def fake_audit_scrub(cid, drop=False):
        calls.append('audit')
        return 3

    swaps = Swaps()
    swaps.set(purge, 'HOME_DIR', root / 'connector-home')
    swaps.set(purge, 'CRED_DIR', root / 'connector-cred')
    swaps.set(purge, 'FILES_DIR', root / 'connector-files')
    swaps.set(purge, 'TRASH_DIR', root / 'purge-trash')
    swaps.set(mcp_store, 'get_connection', lambda cid: connection if cid == 'cid1' else None)
    swaps.set(mcp_store, 'delete_connection', fake_delete)
    swaps.set(oauth_mcp, 'forget', lambda cid: calls.append('oauth'))
    swaps.set(connect_health, 'forget', lambda cid: calls.append('health'))
    swaps.set(mcp_hub, 'forget_rate', lambda cid: calls.append('rate'))
    swaps.set(mcp_hub, 'audit_scrub', fake_audit_scrub)
    swaps.set(mcp_hub, 'invalidate_cache', lambda: calls.append('invalidate'))
    swaps.set(capability_registry, 'get_registry', FakeRegistry)
    swaps.set(mcp_client.pool, 'close_now', fake_close_now)
    swaps.set(mcp_client.pool, 'dang_ban_theo_key', lambda key: False)

    try:
        result = asyncio.run(purge.purge_connection('cid1'))
        check('purge_connection báo ok', bool(result.get('ok')))
        check(
            'đóng phiên xảy ra trước khi xoá hàng (lỗi gốc: xoá trước thì không còn phiên để đóng)',
            calls.index('close_now') < calls.index('delete_connection'),
        )
        check(
            'làm mới cache là bước cuối',
            calls.index('invalidate') > calls.index('delete_connection'),
        )
        for step in ('oauth', 'health', 'rate', 'registry', 'audit'):
            check('bước dọn có được gọi: ' + step, step in calls)

        # Thư mục chứa credential phải rời chỗ cũ (mặc định là chuyển vào thùng rác).
        check('thư mục home không còn trong connector-home', not session_dir.exists())
        trashed = list((root / 'purge-trash').glob('conn-cid1__*'))
        check(
            'nó nằm trong thùng rác cùng phiếu ghi nguồn gốc',
            len(trashed) == 1 and (trashed[0] / 'manifest.json').is_file(),
        )
        if trashed:
            manifest = json.loads((trashed[0] / 'manifest.json').read_text(encoding='utf-8'))
            check('phiếu ghi đúng mã kết nối', manifest.get('conn_id') == 'cid1')

        # Nhật ký mặc định được giữ lại.
        kept = result.get('kept', [])
        check('mặc định nhật ký được giữ lại', any(str(item).startswith('audit:') for item in kept))

        # Kết nối đang chạy dở một việc thì từ chối, không cắt ngang.
        calls.clear()
        mcp_client.pool.dang_ban_theo_key = lambda key: True
        busy_result = asyncio.run(purge.purge_connection('cid1'))
        check(
            'đang có tool chạy dở: từ chối gỡ',
            busy_result.get('busy') is True and not busy_result.get('ok'),
        )
        check('và không động vào thứ gì', not calls)

        # gc_trash chỉ dọn thứ đã quá hạn.
        check('chưa quá hạn thì gc_trash không dọn', purge.gc_trash(days=30) == 0)
        check('quá hạn thì gc_trash dọn', purge.gc_trash(days=0) == 1)
    finally:
        swaps.restore()


# --- 4. audit_scrub giữ dòng nhật ký, chỉ xoá nhãn -----------------------------------------------
with tempfile.TemporaryDirectory() as scratch:
    audit_file = Path(scratch) / 'mcp_audit.jsonl'
    entries = [
        {'conn_id': 'a', 'label': 'Cửa hàng của Vương', 'tool': 'pos_order'},
        {'conn_id': 'b', 'label': 'Khác', 'tool': 'x'},
    ]
    audit_file.write_text(
        ''.join(json.dumps(e, ensure_ascii=False) + '\n' for e in entries), encoding='utf-8'
    )
    swaps = Swaps()
    swaps.set(mcp_hub, '_AUDIT_PATH', audit_file)
    try:
        touched = mcp_hub.audit_scrub('a')
        remaining = read_jsonl(audit_file)
        labels = {row['conn_id']: row['label'] for row in remaining}
        check('audit_scrub sửa đúng một dòng', touched == 1)
        check('số dòng không đổi (nhật ký không tự xoá được)', len(remaining) == 2)
        check('nhãn của kết nối đã gỡ bị xoá trắng', labels['a'] == '')
        check('dòng của kết nối khác không bị động tới', labels['b'] == 'Khác')
        mcp_hub.audit_scrub('a', drop=True)
        after_drop = read_jsonl(audit_file)
        check(
            'chỉ khi drop=True dòng mới thật sự bị xoá',
            len(after_drop) == 1 and after_drop[0]['conn_id'] == 'b',
        )
    finally:
        swaps.restore()


# --- 5. Route và catalog --------------------------------------------------------------------------
main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
delete_at = main_src.index('@app.post("/connect/delete")')
delete_route = main_src[delete_at : delete_at + 1600]
check(
    '/connect/delete chuyển việc cho purge.purge_connection',
    'purge.purge_connection' in delete_route,
)
check(
    '/connect/delete không còn tự gọi delete_connection (chỉ một nơi biết cách dọn)',
    'mcp_store.delete_connection' not in delete_route,
)
check('route /connect/purge-plan có mặt', '@app.get("/connect/purge-plan")' in main_src)
check('vòng nền có gọi dọn thùng rác', 'purge.gc_trash' in main_src)

catalog = json.loads((ROOT / 'system' / 'mcp-catalog.json').read_text(encoding='utf-8'))
connectors = {item['id']: item for item in catalog['connectors']}
for connector_id in ('zalo', 'notebooklm'):
    warning = (connectors.get(connector_id) or {}).get('purge_warning') or ''
    check(f'{connector_id} có lời cảnh báo mất phiên đăng nhập khi gỡ', len(warning) > 30)
    check(f'{connector_id}: lời cảnh báo nói phải đăng nhập lại', 'lại' in warning)
# Lời cảnh báo phải lấy từ catalog, không viết cứng trong JS.
console_src = (DASHBOARD / 'console.js').read_text(encoding='utf-8')
# Biến nhận kết quả /connect/purge-plan tên gì cũng được, cảnh báo phải đọc từ biến đó.
plan_match = re.search(r"""(\w+) = await \(await fetch\(['"]/connect/purge-plan""", console_src)
check(
    'giao diện lấy lời cảnh báo từ dữ liệu trả về',
    plan_match is not None and (plan_match.group(1) + '.warning') in console_src,
)
check('hộp xác nhận dựng từ /connect/purge-plan', '/connect/purge-plan' in console_src)


# --- 6. safeHref cho qua đường dẫn nội bộ nhưng vẫn chặn XSS --------------------------------------
href_at = console_src.index('const safeHref =')
safe_href_src = console_src[href_at : href_at + 400]
check(
    'safeHref nhận đường dẫn cùng origin (link Hướng dẫn tự host không còn chết)',
    '^\\\\/(?!\\\\/)' in safe_href_src or '/^\\/(?!\\/)/' in safe_href_src,
)
# Mọi chỗ đưa guide_url vào href đều phải qua safeHref. esc() chỉ thoát dấu ngoặc, không chặn
# được javascript:, nên sót một chỗ là mở lại đúng lỗ vừa bịt.
unguarded_lines = [
    number
    for number, line in enumerate(console_src.splitlines(), 1)
    if 'guide_url' in line and 'href="' in line and 'safeHref' not in line
]
verdict = str(unguarded_lines) if unguarded_lines else 'đạt'
check('guide_url ở mọi chỗ đều đi qua safeHref: ' + verdict, not unguarded_lines)

# --- 7. close_now phải chờ đóng xong, khác với invalidate gọi rồi bỏ đó -------------------------
client_src = (SERVER / 'mcp_client.py').read_text(encoding='utf-8')
close_at = client_src.index('async def close_now')
check(
    'close_now chờ close() xong chứ không _close_later',
    "await entry['obj'].close()" in client_src[close_at : close_at + 900],
)
check(
    'kill_tree chỉ có ở winproc, mcp_client không chép lại',
    'winproc.kill_tree' in client_src and 'taskkill' not in client_src,
)
check(
    'zalo_login huỷ đăng nhập cũng hạ cả cây tiến trình',
    'winproc.kill_tree' in (SERVER / 'zalo_login.py').read_text(encoding='utf-8'),
)

if failed_labels:
    print(f'\nFAIL - test_purge_ket_noi: {len(failed_labels)} lỗi: {failed_labels}')
    sys.exit(1)
print('\nOK - test_purge_ket_noi: tất cả pass')
