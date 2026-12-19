"""Kiểm việc nối Google Ads bằng OAuth, thay cho bắt người dùng chạy `gcloud auth application-default login`.

    python tests/run.py google_ads_oauth

Không cần pytest, KHÔNG đụng mạng (token giả được ghi thẳng vào kho oauth).

Bối cảnh: file ADC do gcloud tạo thật ra chỉ gồm {type: authorized_user, client_id, client_secret,
refresh_token}. Naota vốn có luồng OAuth Google (dùng cho Gmail/Lịch), nên chỉ việc chạy luồng đó
với scope adwords rồi TỰ TẠO file ADC. Chỗ vướng duy nhất: oauth_mcp tạo HTTP header (cho transport
http), còn google-ads chạy stdio và cần credential ở dạng FILE kèm biến môi trường. Test này canh
đúng đoạn nối đó.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - đưa server/ vào sys.path (xem tests/python/_paths.py)
import json
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-adstest-'))

import mcp_catalog  # noqa: E402
import mcp_store  # noqa: E402
import oauth_mcp  # noqa: E402
import secrets_store  # noqa: E402

failures = []
ENV_KEY = 'GOOGLE_APPLICATION_CREDENTIALS'


def check(name, cond):
    print(f"{'ok  ' if cond else 'FAIL'} {name}")
    if not cond:
        failures.append(name)


def resolved_env(conn_id):
    entry = next((c for c in mcp_store.resolved(enabled_only=False) if c['id'] == conn_id), None)
    return entry, (entry or {}).get('env') or {}


def read_file(path):
    with open(path, encoding='utf-8') as fh:
        return fh.read()


# === Catalog phải khai báo đúng ===
entry = mcp_catalog.get('google-ads')
auth = (entry or {}).get('auth') or {}
check('catalog có google-ads', entry is not None)
check('đã chuyển sang đăng nhập OAuth (bỏ dán file gcloud)', auth.get('type') == 'oauth')
check('provider là google', auth.get('provider') == 'google')
check('xin scope adwords', any('adwords' in scope for scope in auth.get('scopes') or []))
check(
    'xin refresh_token (access_type=offline)',
    (auth.get('authorize_params') or {}).get('access_type') == 'offline',
)

oauth_file = (entry or {}).get('oauth_file') or {}
check('có khai oauth_file để tạo credential dạng FILE', oauth_file.get('format') == 'google_adc')
check('oauth_file chỉ đúng biến môi trường', oauth_file.get('env') == ENV_KEY)

fields = {field['key']: field for field in auth.get('fields') or []}
check('có ô Client ID và Client Secret', {'client_id', 'client_secret'} <= fields.keys())
check('vẫn còn ô developer_token', 'developer_token' in fields)
check('vẫn còn đường lui dán tay file ADC', bool(fields.get('adc_json', {}).get('optional')))
# google-ads-mcp đã thôi đọc GOOGLE_PROJECT_ID, file ADC do Naota tạo cũng không cần.
check('đã bỏ ô Project ID (server không còn đọc)', 'project_id' not in fields)
check(
    'chạy bản PyPI chính thức mới nhất, không chạy code từ GitHub',
    (entry or {}).get('args') == ['google-ads-mcp@latest'],
)

guide = auth.get('guide') or ''
guide_lower = guide.lower()
# Nhắc gcloud như ĐƯỜNG LUI cho người lỡ chạy rồi thì được; bắt CÀI hay bắt CHẠY thì không.
needs_line = next((line for line in guide.split('\n') if line.startswith('Cần trước')), '').lower()
check(
    "dòng 'Cần trước' KHÔNG bắt cài gcloud / Google Cloud CLI",
    'gcloud' not in needs_line and 'cloud cli' not in needs_line,
)
shell_bits = ('application-default login', '--client-id-file', 'winget install', '--scopes=')
check('hướng dẫn không còn một dòng lệnh shell nào', not any(bit in guide for bit in shell_bits))
check(
    'hướng dẫn nói rõ KHÔNG cần chạy lệnh',
    'không phải chạy lệnh' in guide_lower or 'không cần chạy lệnh' in guide_lower,
)
check('hướng dẫn có nhắc dán Redirect URI', 'callback' in guide)

# === Tạo nội dung file ADC ===
check(
    'format không biết thì trả rỗng, không nổ',
    oauth_mcp.credentials_file('khong-co', 'linh tinh') == '',
)
check('chưa đăng nhập thì trả rỗng', oauth_mcp.credentials_file('khong-co', 'google_adc') == '')

oauth_conn, err = mcp_store.add_connection(
    'google-ads',
    {
        'label': 'thử',
        'auth': 'oauth',
        'fields': {
            'client_id': 'CID.apps.googleusercontent.com',
            'client_secret': 'GOCSPX-bimat',
            'developer_token': 'DEVTOK',
            'login_customer_id': '123-456-7890',
        },
    },
)
check('tạo được connection oauth', bool(oauth_conn) and not err)

# Coi như đã đăng nhập xong: đặt refresh_token vào kho oauth giống handle_callback.
tokens = oauth_mcp._load()
tokens[oauth_conn] = {
    'access_token': secrets_store.encrypt('AT'),
    'refresh_token': secrets_store.encrypt('RT-BI-MAT'),
    'provider': 'google',
    'expires_at': 0,
}
oauth_mcp._save(tokens)

blob = oauth_mcp.credentials_file(oauth_conn, 'google_adc')
check('đăng nhập rồi thì tạo được nội dung ADC', bool(blob))
adc = json.loads(blob or '{}')
expected = {
    'type': ('ADC đúng loại authorized_user', 'authorized_user'),
    'client_id': ('ADC có client_id', 'CID.apps.googleusercontent.com'),
    'client_secret': ('ADC có client_secret', 'GOCSPX-bimat'),
    'refresh_token': ('ADC có refresh_token lấy từ kho oauth', 'RT-BI-MAT'),
}
for key, (label, value) in expected.items():
    check(label, adc.get(key) == value)

# === Đầu cuối: resolved() phải ghi file và trỏ env vào file đó ===
found, env = resolved_env(oauth_conn)
check('resolved() thấy connection', found is not None)
adc_path = env.get(ENV_KEY, '')
check('biến GOOGLE_APPLICATION_CREDENTIALS đã được đặt', bool(adc_path))
check('BẢO MẬT: env chứa ĐƯỜNG DẪN chứ không chứa nội dung credential', 'RT-BI-MAT' not in str(env))
on_disk = bool(adc_path) and os.path.exists(adc_path)
check('file ADC có thật trên đĩa', on_disk)
if on_disk:
    saved = json.loads(read_file(adc_path))
    check(
        'file trên đĩa mang đúng nội dung ADC',
        saved.get('refresh_token') == 'RT-BI-MAT' and saved.get('type') == 'authorized_user',
    )

check(
    'các biến môi trường khác vẫn được chuyển đi',
    env.get('GOOGLE_ADS_DEVELOPER_TOKEN') == 'DEVTOK'
    and env.get('GOOGLE_ADS_LOGIN_CUSTOMER_ID') == '123-456-7890',
)

# === Đường lui: file ADC dán tay KHÔNG bị OAuth ghi đè ===
pasted = json.dumps({'type': 'authorized_user', 'refresh_token': 'TU-DAN-TAY'})
manual_conn, _ = mcp_store.add_connection(
    'google-ads',
    {
        'label': 'dán tay',
        'fields': {
            'client_id': 'x',
            'client_secret': 'y',
            'developer_token': 'D',
            'adc_json': pasted,
        },
    },
)
manual_path = resolved_env(manual_conn)[1].get(ENV_KEY, '')
check('dán tay thì env vẫn trỏ tới một file', bool(manual_path))
if manual_path and os.path.exists(manual_path):
    check(
        'dán tay thì giữ ĐÚNG nội dung người dùng dán, OAuth không ghi đè',
        'TU-DAN-TAY' in read_file(manual_path),
    )

# === CANARY: cho thấy phép kiểm 'file ADC có refresh_token' thật sự có tác dụng ===
check(
    'CANARY: connection CHƯA đăng nhập OAuth thì credentials_file PHẢI rỗng '
    '-> tức là hàm đọc kho token thật chứ không tự bịa file',
    oauth_mcp.credentials_file(manual_conn, 'google_adc') == '',
)

if failures:
    print(f'\nFAIL - test_google_ads_oauth: {len(failures)} lỗi: {failures}')
    sys.exit(1)
print('\nOK - test_google_ads_oauth: tất cả pass')
