"""Khi token OAuth của Google thiếu quyền, Naota phải nói ra ngay là thiếu quyền nào.

Chạy riêng: python tests/run.py scope_google
(chạy thẳng bằng python, không dùng pytest, không gọi mạng)

Chuyện đã xảy ra: nối Google Calendar xong, nhờ bộ não ChatGPT "tạo lịch sáng mai 9h" thì Google
báo ACCESS_TOKEN_SCOPE_INSUFFICIENT lúc xem giờ rảnh. Người dùng gỡ ra cài lại cả chục lần cũng
vậy, vì lỗi không do việc cài mà do danh sách quyền Naota xin. Server MCP Lịch của Google cần
từng quyền nhỏ (calendarlist.readonly, events.readonly, events.freebusy), một quyền chung
'auth/calendar' là chưa đủ. Không có freebusy thì suggest_time hỏng, mà đăng nhập vẫn báo xanh,
list_calendars (tool dùng để kiểm) vẫn chạy, nên nút Test cũng xanh theo.

Ba điều được giữ ở đây: catalog xin đủ quyền; Naota ghi lại quyền Google thật sự cấp và so với
danh sách xin; và mọi chỗ báo lỗi (nút Test, vòng kiểm sức khoẻ, lỗi của tool) gọi đúng tên
quyền còn thiếu.
"""

from _paths import ROOT, SERVER  # noqa: E402
import json
import sys

import mcp_hub
import oauth_mcp

failed = []


def check(label, passed):
    print(f'{"ok  " if passed else "FAIL"} {label}')
    if not passed:
        failed.append(label)


GAPI = 'https://www.googleapis.com/auth/'
CAL = GAPI + 'calendar'
FREEBUSY = GAPI + 'calendar.events.freebusy'
CALLIST = GAPI + 'calendar.calendarlist.readonly'
EVENTS_RO = GAPI + 'calendar.events.readonly'
EVENTS = GAPI + 'calendar.events'
USER_EMAIL = GAPI + 'userinfo.email'


def auth_of(connector):
    return connector.get('auth') or {}


# Phần 1: catalog xin từng quyền nhỏ mà server MCP của Google cần
catalog_path = ROOT / 'system' / 'mcp-catalog.json'
connectors = {
    c['id']: c for c in json.loads(catalog_path.read_text(encoding='utf-8'))['connectors']
}

calendar_scopes = auth_of(connectors['google-calendar']).get('scopes') or []
for label, scope in (
    ("Lịch: giữ scope gộp 'calendar' (create_event nhận nó)", CAL),
    ('Lịch: xin calendar.events (đường thứ hai cho tool ghi)', EVENTS),
    ('Lịch: xin calendar.calendarlist.readonly', CALLIST),
    ('Lịch: xin calendar.events.readonly', EVENTS_RO),
    ('Lịch: xin calendar.events.freebusy - THIẾU nó là suggest_time chết', FREEBUSY),
):
    check(label, scope in calendar_scopes)

gmail_scopes = auth_of(connectors['gmail']).get('scopes') or []
for short in ('gmail.modify', 'gmail.readonly', 'gmail.compose', 'gmail.labels'):
    check(f'Gmail: xin {short}', GAPI + short in gmail_scopes)

# prompt=consent phải còn: thiếu nó Google bỏ qua màn đồng ý với người đã từng cho phép và không
# cấp thêm quyền mới, khiến việc đăng nhập lại chẳng đổi được gì.
for cid in ('google-calendar', 'gmail'):
    params = auth_of(connectors[cid]).get('authorize_params') or {}
    check(
        f'{cid}: giữ prompt=consent để đăng nhập lại thật sự xin lại quyền',
        params.get('prompt') == 'consent',
    )

# Phần 2: scope_report đặt quyền đã được cấp cạnh quyền catalog xin
fake_conn = {'id': 'c1', 'connector': {'auth': {'scopes': ['openid', 'email', CAL, FREEBUSY]}}}
oauth_mcp._conn = lambda cid: fake_conn if cid == 'c1' else None


def stored_token(granted, has_token=True):
    entry = {'scopes': granted}
    if has_token:
        entry['access_token'] = 'enc'
    oauth_mcp._load = lambda: {'c1': entry}


stored_token(f'openid {USER_EMAIL} {CAL}')
report = oauth_mcp.scope_report('c1')
check('token cũ chỉ có scope gộp -> báo THIẾU freebusy', report['missing'] == [FREEBUSY])
check('token cũ chỉ có scope gộp -> known=True (đã biết, không phải mù)', report['known'] is True)

stored_token(f'openid {USER_EMAIL} {CAL} {FREEBUSY}')
check('token đủ quyền -> không thiếu gì', oauth_mcp.scope_report('c1')['missing'] == [])

# Google ghi quyền email thành URL userinfo.email trong khi catalog xin bằng chữ 'email'. Nếu đem
# so thẳng thì kết nối Google nào cũng bị báo đỏ dù chẳng thiếu gì.
stored_token(f'{CAL} {FREEBUSY}')
check(
    'scope định danh (openid/email) không bao giờ tính là thiếu',
    oauth_mcp.scope_report('c1')['missing'] == [],
)

# Token lưu từ trước khi có trường scopes: chưa biết thì không được kết luận là thiếu.
stored_token('')
report = oauth_mcp.scope_report('c1')
check('token cũ chưa ghi scope -> known=False', report['known'] is False)
check(
    'CANARY: chưa biết thì missing RỖNG, không bắt user đăng nhập lại vô cớ',
    report['missing'] == [],
)

# Phần 3: câu báo lỗi gọi tên quyền đang thiếu
stored_token('openid ' + CAL)
google_403 = (
    '{"code": 403, "message": "Request had insufficient authentication scopes.", '
    '"status": "PERMISSION_DENIED"}'
)
with_conn = mcp_hub._friendly_tool_error(google_403, 'c1')
check(
    'lỗi thiếu scope + biết conn -> nêu ĐÍCH DANH quyền còn thiếu',
    'calendar.events.freebusy' in with_conn,
)
check('lỗi thiếu scope -> nói rõ phải Đăng nhập lại', 'Đăng nhập lại' in with_conn)
reinstall = 'xoá kết nối rồi tạo lại'
check(
    'lỗi thiếu scope -> nói rõ xoá đi cài lại KHÔNG chữa được',
    reinstall in with_conn.lower() or reinstall in with_conn,
)

without_conn = mcp_hub._friendly_tool_error(google_403)
check('không truyền conn_id vẫn chạy (chữ ký cũ còn dùng được)', 'Đăng nhập lại' in without_conn)
check('không biết conn -> không bịa tên quyền', 'freebusy' not in without_conn)

# Màn chọn từng quyền của Google chỉ hiện quyền chưa cấp bao giờ, nên đăng nhập lại mà không thấy
# ô tick nào là chuyện bình thường (đã có người tưởng là hỏng). Câu báo phải nói vậy, và chỉ
# cách duy nhất còn lại: gỡ ứng dụng ở trang quyền của tài khoản Google.
check(
    'báo lỗi thiếu quyền có chỉ đường gỡ quyền cũ ở Google',
    'myaccount.google.com/permissions' in with_conn,
)
check('và nói rõ không hiện ô tick là bình thường', 'bình thường' in with_conn)
health_text = (SERVER / 'connect_health.py').read_text(encoding='utf-8')
check(
    'vòng check sức khoẻ cũng chỉ đường gỡ quyền cũ',
    'myaccount.google.com/permissions' in health_text,
)
for cid in ('google-calendar', 'gmail'):
    steps = auth_of(connectors[cid]).get('steps') or []
    step_text = ' '.join(step.get('text', '') for step in steps)
    step_links = [step.get('link', '') for step in steps]
    check(
        f'{cid}: có bước gỡ quyền cũ khi Google không hiện ô tick',
        'KHÔNG HIỆN LẠI CÁC Ô TICK QUYỀN' in step_text
        and 'https://myaccount.google.com/permissions' in step_links,
    )

# Phần 4: không chuỗi nào hiện cho người dùng có gạch dài hay gạch vừa (luật của dự án)
ui_texts = (
    with_conn,
    without_conn,
    mcp_hub._hidden_hint(
        {'c': {'perm': 'readonly', 'ns': 'google-calendar', 'tools': ['create_event']}}
    ),
)
check(
    'không có em/en dash trong thông báo',
    not any('\u2014' in text or '\u2013' in text for text in ui_texts),
)

# Phần 5: tool bị mức quyền giấu đi vẫn phải được nhắc tên, không lặng lẽ biến mất
hidden = {
    'c1': {
        'perm': 'readonly',
        'ns': 'google-calendar',
        'tools': ['create_event', 'update_event', 'delete_event'],
    }
}
hint = mcp_hub._hidden_hint(hidden)
check('tool bị ẩn -> nêu tên tool', 'create_event' in hint)
check('tool bị ẩn -> nêu mức quyền đang chặn', 'readonly' in hint)
check('tool bị ẩn -> dặn model đừng kết luận là kết nối hỏng', 'ĐỪNG kết luận' in hint)
check('lọc theo nguồn: nguồn khác thì không kể', mcp_hub._hidden_hint(hidden, {'pancake'}) == '')
check(
    'lọc theo nguồn: trúng nguồn thì có kể',
    'create_event' in mcp_hub._hidden_hint(hidden, {'google-calendar'}),
)
check('CANARY: không có gì bị ẩn -> chuỗi rỗng, không nhiễu', mcp_hub._hidden_hint({}) == '')

# Phần 6: các chỗ báo lỗi thật có gọi tới những hàm trên (không để hàm nằm không)
hub_text = (SERVER / 'mcp_hub.py').read_text(encoding='utf-8')
validate_body = hub_text.split('async def validate_connection')[1]
scope_check_body = hub_text.split('def _scope_check_error')[1].split('\ndef ')[0]
check(
    'validate_connection soát scope trước khi dial (nút Test hết báo xanh oan)',
    '_scope_check_error(conn_id)' in validate_body and 'scope_report' in scope_check_body,
)
check('vòng check sức khoẻ cũng soát scope', 'scope_report' in health_text)
oauth_text = (SERVER / 'oauth_mcp.py').read_text(encoding='utf-8')
check('handle_callback LƯU scope thật được cấp', "scopes=str(token.get('scope')" in oauth_text)
check('refresh giữ scope mới nhất', "ent['scopes'] = str(token['scope'])" in oauth_text)

if not failed:
    print('\nOK - test_scope_google: tất cả pass')
else:
    print(f'\nFAIL - test_scope_google: {len(failed)} lỗi: {failed}')
    sys.exit(1)
