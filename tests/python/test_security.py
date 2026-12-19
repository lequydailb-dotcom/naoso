"""Kiểm các lớp bảo mật nền của Naota (mức P0).

Chạy riêng: python tests/run.py security

Chạy thẳng bằng python, không gọi mạng; STATE_DIR được đặt sang một thư mục tạm riêng.
Các phần: băm mật khẩu; require_login mặc định khoá khi mở ra ngoài; phiên đăng nhập có hạn;
máy public vẫn bắt đăng nhập; mã hoá bí mật lúc lưu; secrets_store mã hoá rồi giải mã; bảng quyền
tool MCP; chặn đường dẫn trèo ra khỏi vault; quyết định CSRF và DNS-rebinding; danh sách
_AUTH_LOCAL_EXACT (endpoint chỉ gọi từ máy mình thì khỏi đăng nhập); external_base; và lớp chặn
GET có tác dụng phụ khi trang khác kích hoạt.
"""

from _paths import moi_route  # noqa: E402
import inspect
import os
import sys
from tempfile import mkdtemp

os.environ['NAOTA_STATE_DIR'] = mkdtemp(prefix='naota-sectest-')
os.environ.pop('NAOTA_ALLOWED_HOSTS', None)

import config as cfg  # noqa: E402
import secrets_store  # noqa: E402
import mcp_catalog  # noqa: E402
import mcp_hub  # noqa: E402
import web_security  # noqa: E402
import main  # noqa: E402

failed = []


def check(label, passed):
    print(f'{"ok " if passed else "FAIL"} {label}')
    if not passed:
        failed.append(label)


def status_of(decision):
    """csrf_decision / navigation_decision trả None khi cho qua, hoặc bộ (mã, ...) khi chặn."""
    return (decision or (0,))[0]


# Mục 1: mật khẩu được băm, so đúng và so sai
digest, salt = cfg.hash_password('hunter2')
account = {'auth': {'password_hash': digest, 'salt': salt}}
check('password verify đúng', cfg.verify_password('hunter2', account))
check('password verify sai', not cfg.verify_password('wrong', account))
check('hash không phải plaintext', 'hunter2' not in digest and len(digest) >= 40)

# Mục 2: require_login theo địa chỉ lắng nghe, chưa rõ thì khoá
env_before = {name: os.environ.get(name) for name in ('NAOTA_HOST', 'NAOTA_REQUIRE_LOGIN')}
try:
    os.environ.pop('NAOTA_REQUIRE_LOGIN', None)
    for label, host, want in (
        ('public bind → bắt buộc login', '0.0.0.0', True),
        ('localhost bind → không ép login', '127.0.0.1', False),
        ('LAN IP bind → bắt buộc login', '192.168.1.50', True),
    ):
        os.environ['NAOTA_HOST'] = host
        check(label, cfg.require_login() is want)
    os.environ['NAOTA_REQUIRE_LOGIN'] = '0'
    os.environ['NAOTA_HOST'] = '0.0.0.0'
    check('NAOTA_REQUIRE_LOGIN=0 ép tắt kể cả public', cfg.require_login() is False)
finally:
    for name, value in env_before.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value

# Mục 3: phiên đăng nhập hết hạn thì bị loại và bị xoá
session = cfg.new_session()
check('session mới hợp lệ', cfg.valid_session(session))
# Lùi mốc tạo phiên quá TTL để giả như đã hết hạn.
cfg.SESSIONS[cfg._session_key(session)] = cfg.time.time() - (cfg._SESSION_TTL + 10)
check('session quá hạn bị loại', not cfg.valid_session(session))
check('session quá hạn bị xoá khỏi store', cfg._session_key(session) not in cfg.SESSIONS)

# Mục 4: mã thiết lập đã bỏ (xem test_ma_thiet_lap.py), nhưng máy mở ra internet vẫn phải có
# tài khoản mới vào được. Rào này phải ở lại.
os.environ['NAOTA_HOST'] = '0.0.0.0'
os.environ.pop('NAOTA_REQUIRE_LOGIN', None)
check('public → bắt buộc đăng nhập', cfg.require_login())
os.environ['NAOTA_HOST'] = '127.0.0.1'

# Mục 5: secrets_store mã hoá rồi giải mã lại được
SECRET = 'sk-secret-123'
sealed = secrets_store.encrypt(SECRET)
check('encrypt có prefix enc:', sealed.startswith('enc:'))
check('encrypt che giá trị gốc', SECRET not in sealed)
check('decrypt khôi phục', secrets_store.decrypt(sealed) == SECRET)
check('encrypt idempotent', secrets_store.encrypt(sealed) == sealed)
check('decrypt legacy plaintext', secrets_store.decrypt('sk-plain-legacy') == 'sk-plain-legacy')

# Mục 6: bí mật trong settings.json được mã hoá khi ghi xuống đĩa
settings = cfg.read_settings()
settings['model']['openrouter_key'] = 'sk-or-TESTKEY'
settings['telegram']['token'] = '123456:TELEGRAM-TESTTOKEN'
settings['model']['openai_oauth']['access_token'] = 'oauth-ACCESS-TEST'
cfg.write_settings(settings)
on_disk = cfg.SETTINGS_PATH.read_text(encoding='utf-8')
check(
    'settings.json KHÔNG chứa key plaintext',
    'sk-or-TESTKEY' not in on_disk and 'TELEGRAM-TESTTOKEN' not in on_disk,
)
check('settings.json có enc:', 'enc:' in on_disk)
check('caller giữ plaintext sau write', settings['model']['openrouter_key'] == 'sk-or-TESTKEY')
again = cfg.read_settings()
check(
    'read_settings giải mã lại đúng',
    (
        again['model']['openrouter_key'],
        again['telegram']['token'],
        again['model']['openai_oauth']['access_token'],
    )
    == ('sk-or-TESTKEY', '123456:TELEGRAM-TESTTOKEN', 'oauth-ACCESS-TEST'),
)

# Mục 7: bảng quyền tool MCP, lớp không nới được
conn = {
    'id': 'x',
    'tool_meta': {
        'read': ['list_*', '*_get'],
        'write': ['create_*'],
        'danger': ['delete_*', 'pay_*'],
    },
}
for label, tool, kind in (
    ('classify read', 'list_orders', 'read'),
    ('classify write', 'create_order', 'write'),
    ('classify danger', 'delete_order', 'danger'),
):
    check(label, mcp_catalog.classify(conn, tool) == kind)
# (nhãn, quyền của kết nối, chế độ, tool, có được gọi không)
for label, perm, mode, tool, want in (
    ('readonly chặn write', 'readonly', 'full', 'create_order', False),
    ('readonly cho read', 'readonly', 'full', 'list_orders', True),
    ('safe cho write', 'safe', 'full', 'create_order', True),
    ('safe chặn danger', 'safe', 'full', 'delete_order', False),
    ('full cho danger', 'full', 'full', 'delete_order', True),
    (
        'mode suggest ép readonly (chặn write dù perm full)',
        'full',
        'suggest',
        'create_order',
        False,
    ),
    ('mode auto trần safe (chặn danger dù perm full)', 'full', 'auto', 'delete_order', False),
):
    check(label, mcp_catalog.allowed(conn, perm, mode, tool)[0] is want)

# Mục 8: đường dẫn không trèo ra khỏi vault được
vault = mkdtemp(prefix='naota-vault-')
inside = mcp_hub._safe_path(vault, 'notes/report.md')
check('path hợp lệ trong vault', str(inside).startswith(os.path.realpath(vault)))
for escape in ('../etc/passwd', '../../secret', '/etc/passwd'):
    blocked = False
    try:
        mcp_hub._safe_path(vault, escape)
    except ValueError:
        blocked = True
    check(f'chặn traversal {escape}', blocked)

# Mục 9: CSRF và DNS-rebinding. Tham số: method, Host, Origin, đã bật đăng nhập chưa.
web_security.invalidate()
csrf = web_security.csrf_decision
check(
    'cùng-origin ghi → cho qua',
    csrf('POST', 'localhost:7777', 'http://localhost:7777', False) is None,
)
check(
    'cross-origin ghi → chặn 403',
    status_of(csrf('POST', 'localhost:7777', 'http://evil.example', False)) == 403,
)
check(
    'không có Origin (curl/CLI) ghi → cho qua', csrf('POST', 'localhost:7777', None, False) is None
)
check(
    'cross-origin ĐỌC (GET) → cho qua (không mutating)',
    csrf('GET', 'localhost:7777', 'http://evil.example', False) is None,
)
check(
    'no-auth + host lạ (rebinding) → chặn',
    status_of(csrf('GET', 'evil.example', None, False)) == 403,
)
check('no-auth + host localhost → cho qua', csrf('GET', '127.0.0.1:7777', None, False) is None)
check('no-auth + host IP → cho qua', csrf('GET', '192.168.1.9:7777', None, False) is None)
check(
    'đã bật auth + host lạ → cho qua (không khoá nhầm deploy)',
    csrf('GET', 'some-domain.com', None, True) is None,
)

# Mục 10: _AUTH_LOCAL_EXACT, các path gọi từ chính máy này được miễn đăng nhập.
# Lỗi đã vá: danh sách từng chỉ có "/telegram/send-file" và "/reminders", thiếu
# "/reminders/cancel". main.py so khớp nguyên path chứ không theo tiền tố, nên khi đã đặt mật
# khẩu (gate_active() là True), naota_schedule op=cancel (httpx.post từ localhost, không có
# cookie) lần nào cũng nhận 401, trong khi POST /reminders để tạo nhắc thì được miễn. Huỷ một
# nhắc còn nhẹ hơn tạo nhắc, nên miễn ngang nhau là hợp lý, không phải nới rào.
local_exact = main._AUTH_LOCAL_EXACT
check('rào: /reminders/cancel được miễn đăng nhập localhost', '/reminders/cancel' in local_exact)
check(
    'rào: /reminders (tạo nhắc) vẫn còn được miễn (không mất khi thêm /reminders/cancel)',
    '/reminders' in local_exact,
)
# Path nào không có trong danh sách thì không được miễn. Ví dụ /loops là route ghi
# self_improve, và plugin naota_schedule cũng tự tránh POST /loops vì nó cần đăng nhập.
check(
    'rào: /loops KHÔNG nằm trong _AUTH_LOCAL_EXACT (path lạ không tự nhiên được miễn)',
    '/loops' not in local_exact,
)
check(
    'rào: không còn webhook Zalo local sau khi chuyển sang MCP chuẩn',
    '/hook/zalo' not in local_exact,
)
# Tin Zalo do người lạ viết được chuyển thẳng sang Telegram của chủ, nên _notify_owner phải gửi
# chữ trơn. Thêm parse_mode (như MarkdownV2 của telegram_bot._send) là để khách tự dựng định dạng,
# đủ để giả làm lời của Naota.
check(
    'rào: _notify_owner gửi plain text, KHÔNG parse_mode (tin người lạ không dựng được markup)',
    'parse_mode' not in inspect.getsource(main._notify_owner),
)

# external_base dựng redirect OAuth theo địa chỉ người dùng nhìn thấy. Ca VPS Hostinger: uvicorn
# đứng sau proxy chỉ thấy http nội bộ, dựng redirect http:// và Meta từ chối vì "không bảo mật".
# Tham số: scheme, Host, X-Forwarded-Proto, X-Forwarded-Host.
base_of = web_security.external_base
check(
    'external_base: sau proxy https → lấy X-Forwarded-Proto',
    base_of('http', 'naota.example.com', 'https', '') == 'https://naota.example.com',
)
check(
    'external_base: X-Forwarded-Host thắng host nội bộ',
    base_of('http', '10.0.0.5:7777', 'https', 'naota.example.com') == 'https://naota.example.com',
)
check(
    'external_base: không proxy → giữ nguyên scheme/host của request',
    base_of('http', 'localhost:7777', '', '') == 'http://localhost:7777',
)
check(
    'external_base: header nhiều giá trị (proxy chồng) → lấy giá trị ĐẦU',
    base_of('http', 'x', 'https, http', 'a.com, b.com') == 'https://a.com',
)
check(
    'external_base: CHỈ dùng cho redirect_uri - không được lẫn vào quyết định localhost',
    'external_base' not in inspect.getsource(main._auth_guard),
)

# Mục 12: GET có tác dụng phụ bị chặn khi trang khác kích hoạt (theo Sec-Fetch-Site). Cần thêm
# lớp này vì điều hướng GET cấp cao nhất không gửi Origin, còn cookie naota_session là
# SameSite=lax nên vẫn đi kèm, và csrf_decision cho qua hết.
nav = web_security.navigation_decision
for label, path, site in (
    ('cross-site điều hướng vào /workflows/run → chặn 403', '/workflows/run', 'cross-site'),
    (
        'cross-site điều hướng vào /workflows/resume (duyệt ghi) → chặn 403',
        '/workflows/resume',
        'cross-site',
    ),
    ('same-site (khác cổng, vẫn là trang khác) → chặn 403', '/workflows/run', 'same-site'),
):
    check(label, status_of(nav(path, site)) == 403)
for label, path, site in (
    ('dashboard tự gọi (same-origin) → cho qua', '/workflows/run', 'same-origin'),
    ('user tự gõ URL / bookmark (none) → cho qua', '/workflows/run', 'none'),
    ('curl / Claude CLI / Codex (thiếu header) → cho qua, không khoá nhầm', '/workflows/run', None),
    ('endpoint ĐỌC không dính rào này', '/workflows', 'cross-site'),
):
    check(label, nav(path, site) is None)
check('header hoa/thường lẫn lộn vẫn chặn', status_of(nav('/workflows/run', ' Cross-Site ')) == 403)

# Lớp chặn chỉ có tác dụng khi từng path trong SIDE_EFFECT_GET khớp một route thật; đổi tên route
# mà quên danh sách là lặng lẽ mở cửa lại, nên đối chiếu ở đây. moi_route đi sâu vào các router
# con: từ fastapi 0.141, app.routes không còn liệt kê route GET của router con, và đọc nó thì
# path trỏ vào router con sẽ bị báo nhầm là không có thật.
get_paths = {
    route.path
    for route in moi_route(main.app)
    if 'GET' in (getattr(route, 'methods', None) or set())
}
for path in web_security.SIDE_EFFECT_GET:
    check(f"SIDE_EFFECT_GET '{path}' trỏ đúng một route GET có thật", path in get_paths)
check(
    'middleware _csrf_guard có thật sự gọi navigation_decision',
    'navigation_decision' in inspect.getsource(main._csrf_guard),
)

print()
if not failed:
    print('OK - test_security: tất cả pass')
else:
    print(f'THẤT BẠI {len(failed)}: {failed}')
    sys.exit(1)
