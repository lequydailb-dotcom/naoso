"""Thẻ kết nối Google Workspace phải nói ĐÚNG và ĐỦ để người dùng làm một mạch là xong.

    python tests/run.py google_workspace_setup

Không cần pytest, không đụng mạng.

Bối cảnh: hướng dẫn trong modal khó hiểu và có chỗ sai. Rà lại thì có ba lỗi thật, không phải
chuyện câu chữ:

1. Thiếu hẳn biến OAUTHLIB_INSECURE_TRANSPORT=1. workspace-mcp nhận Client ID + Secret nên chạy
   luồng OAuth confidential, và nơi nó đón kết quả là http://localhost:8000/oauth2callback. Mặc
   định oauthlib ném InsecureTransportError với http, nên đồng ý xong quay về vẫn lỗi, mà hướng
   dẫn không có câu nào gỡ được. README gốc ghi biến này là 'required'.
2. Chỉ bảo bật 4 API, trong khi tier 'core' còn lo cả Sheets, Slides, Forms, Tasks, Danh bạ. Mô
   tả thẻ hứa những thứ đó, làm theo hướng dẫn thì chúng hỏng mà không báo gì.
3. Câu "phải có màn hình" nằm ở BƯỚC CUỐI. Người cài trên VPS đọc tới đó đã mất 10 phút tạo
   project, bật API, tạo OAuth client, rồi mới biết đường này không đi được.

Test này khoá cả ba vì đều là lỗi im lặng: không có test thì lần sửa sau chỉ cần sơ ý là quay về
y như cũ mà CI vẫn xanh.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - đưa server/ vào sys.path
import json
import sys

import mcp_catalog

failures = []
ENV_FLAG = 'OAUTHLIB_INSECURE_TRANSPORT'
EM_DASH, EN_DASH = chr(0x2014), chr(0x2013)


def check(name, cond):
    print(f"{'ok  ' if cond else 'FAIL'} {name}")
    if not cond:
        failures.append(name)


def steps_of(connector):
    return (connector.get('auth') or {}).get('steps') or []


def joined_text(steps):
    return ' '.join(step.get('text', '') for step in steps)


catalog = json.loads((ROOT / 'system' / 'mcp-catalog.json').read_text(encoding='utf-8'))
workspace = next(c for c in catalog['connectors'] if c['id'] == 'google-workspace')
auth = workspace.get('auth') or {}
steps = steps_of(workspace)
guide = auth.get('guide') or ''
text = joined_text(steps)

# === 1. Biến môi trường mà luồng đăng nhập không thể thiếu ===
check(
    'có env tĩnh OAUTHLIB_INSECURE_TRANSPORT=1 (thiếu thì đăng nhập không bao giờ xong)',
    (workspace.get('env') or {}).get(ENV_FLAG) == '1',
)
child_env = mcp_catalog.build_env(
    mcp_catalog.get('google-workspace'),
    {
        'client_id': 'abc.apps.googleusercontent.com',
        'client_secret': 'GOCSPX-x',
        'user_email': 'a@b.com',
    },
)
check('build_env đúng là đưa biến đó xuống tiến trình con', child_env.get(ENV_FLAG) == '1')
check(
    'build_env vẫn đưa đủ client id, secret và email như cũ',
    all(
        child_env.get(k)
        for k in ('GOOGLE_OAUTH_CLIENT_ID', 'GOOGLE_OAUTH_CLIENT_SECRET', 'USER_GOOGLE_EMAIL')
    ),
)


# === 2. Cảnh báo "cần máy có màn hình" phải tới TRƯỚC khi bắt người ta làm ===
def step_index(keyword):
    return next((i for i, step in enumerate(steps) if keyword in step.get('text', '').lower()), -1)


screen_step = step_index('vps')
project_step = step_index('tạo một project')
check('có bước cảnh báo VPS / máy có màn hình', screen_step >= 0)
check(
    'cảnh báo đó đứng TRƯỚC bước tạo project (đọc xong mới quyết có làm hay không)',
    0 <= screen_step < project_step,
)
check(
    'cảnh báo chỉ sang thẻ Lịch/Gmail chạy được trên VPS',
    screen_step >= 0 and 'gmail' in steps[screen_step].get('text', '').lower(),
)

# === 3. Danh sách API phải phủ đúng những gì thẻ hứa ===
for api in ('Gmail API', 'Google Calendar API', 'Google Drive API', 'Google Docs API'):
    check(f'hướng dẫn nêu {api}', api in text)
core_apis = 'Google Sheets API|Google Slides API|Google Forms API|People API|Google Tasks API'
for api in core_apis.split('|'):
    check(f'hướng dẫn nêu cả {api} (tier core có nhóm tool này)', api in text)
check(
    'nói rõ quên bật API nào thì chỉ nhóm tool đó hỏng, kết nối vẫn còn',
    'phần còn lại vẫn chạy' in text,
)

# === 4. Không lẫn với thẻ Lịch/Gmail: Desktop app KHÔNG có URI chuyển hướng ===
check(
    'nói rõ client Desktop không cần khai URI chuyển hướng',
    'URI chuyển hướng' in text and 'KHÔNG' in text,
)
check('chốt loại client là Desktop app', 'Desktop app' in text)

# === 5. Ô email: nhãn phải nói bỏ trống thì sao ===
email_field = next((f for f in auth.get('fields') or [] if f.get('key') == 'user_email'), {})
check('ô email vẫn là tuỳ chọn (không chặn người dùng)', email_field.get('optional') is True)
check(
    "nhãn ô email nói bỏ trống sẽ phiền, không chỉ ghi 'tuỳ chọn'",
    'nên điền' in (email_field.get('label') or ''),
)
check('có bước dặn điền email trước khi bấm Kết nối', 'ô email' in text)

# === 6. Màn 'ứng dụng chưa được xác minh', chỗ người dùng hay khựng lại rồi bỏ ===
check(
    "có chỉ cách vượt màn 'ứng dụng chưa được xác minh'",
    'chưa được xác minh' in text and 'Nâng cao' in text,
)
check('có dặn tick hết các ô quyền', 'TICK HẾT' in text)

# === 7. guide (bản dự phòng cho giao diện cũ) phải khớp nội dung với steps ===
for word in ('VPS', 'Desktop app', 'Google Sheets API', 'TICK HẾT'):
    check(f"guide dự phòng cũng có '{word}'", word in guide)
check(
    "CANARY: guide đã bỏ câu cũ 'Bật Gmail API, Calendar API, Drive API, Docs API.'",
    'Bật Gmail API, Calendar API, Drive API, Docs API.' not in guide,
)

# === 8. Cách trình bày: mỗi step là MỘT <li> không giữ xuống dòng (CSS .conn-steps) ===
step_texts = [step.get('text', '') for step in steps]
check(
    'không step nào chứa ký tự xuống dòng (dashboard bỏ mất, chữ dính thành một cục)',
    not any('\n' in t for t in step_texts),
)
check('step không có em/en dash', not any(EM_DASH in t or EN_DASH in t for t in step_texts))

# === 9. MỌI connector chạy workspace-mcp đều phải có biến đó, không riêng google-workspace ===
# google-tasks dùng CHUNG server này (chỉ khác --tools tasks) nên bị y như vậy. Vá một mà bỏ một
# là để lại đúng nửa con bug, và nửa còn lại thì chẳng ai nhớ.
runners = [c for c in catalog['connectors'] if 'workspace-mcp@latest' in (c.get('args') or [])]
check('tìm thấy các connector chạy workspace-mcp', len(runners) >= 2)
no_flag = [c['id'] for c in runners if (c.get('env') or {}).get(ENV_FLAG) != '1']
check(
    'mọi connector workspace-mcp đều khai OAUTHLIB_INSECURE_TRANSPORT: '
    + (', '.join(no_flag) or 'đạt'),
    not no_flag,
)
# Cả hai thẻ đều mở trình duyệt trên máy chủ, nên cả hai phải cảnh báo trước chứ không riêng thẻ gộp.
no_warning = [c['id'] for c in runners if 'vps' not in joined_text(steps_of(c)).lower()]
check(
    'mọi connector workspace-mcp đều cảnh báo trước về VPS/màn hình: '
    + (', '.join(no_warning) or 'đạt'),
    not no_warning,
)

if failures:
    print(f'\nFAIL - test_google_workspace_setup: {len(failures)} lỗi: {failures}')
    sys.exit(1)
print('\nOK - test_google_workspace_setup: tất cả pass')
