"""Kiểm connector Google Keep trong system/mcp-catalog.json. Chạy tay hoặc trên CI:

    python tests/run.py google_keep

Không cần pytest, không đụng mạng, không cần master token thật.
Các ca: entry có mặt và chạy đúng runner, 3 ô đăng nhập ánh xạ đúng env, luật opt-in của
UNSAFE_MODE (điểm then chốt giữ bản fork sạch), và lớp chặn cứng theo 3 mức quyền cộng trần của mode.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - đưa server/ vào sys.path (xem tests/python/_paths.py)
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-keeptest-'))

import mcp_catalog  # noqa: E402

failures = []

# 23 tool mà README của keep-mcp (feuerdev/keep-mcp) công bố.
OFFICIAL_TOOLS = """
find get_note create_note create_list update_note add_list_item update_list_item delete_list_item
set_note_color pin_note archive_note trash_note restore_note delete_note list_labels create_label
delete_label add_label_to_note remove_label_from_note list_note_collaborators add_note_collaborator
remove_note_collaborator list_note_media
""".split()


def check(name, cond):
    print(f"{'ok  ' if cond else 'FAIL'} {name}")
    if not cond:
        failures.append(name)


def finish():
    if failures:
        print(f'\nFAIL - test_google_keep: {len(failures)} lỗi: {failures}')
        sys.exit(1)


keep = mcp_catalog.get('google-keep')
check("catalog có connector 'google-keep'", keep is not None)
if keep is None:
    finish()

# === Hình dạng của entry ===
check('transport là stdio', keep.get('transport') == 'stdio')
check('chạy bằng uvx (giống các connector stdio đang có)', keep.get('command') == 'uvx')
# BẪY ĐÃ GẶP, ĐỪNG "rút gọn" thành `uvx keep-mcp`: gói keep-mcp khai console script tên `mcp`
# (server.cli:main), TRÙNG với CLI của MCP SDK (mcp.cli:app) mà nó phụ thuộc. Cài xong thì SDK thắng,
# nên `uvx --from keep-mcp mcp` chạy nhầm CLI của SDK. Cách duy nhất không mơ hồ là module
# `server/__main__.py`, đã thử bằng một lần bắt tay MCP thật.
check(
    'args dùng --from + python -m server (KHÔNG phải `uvx keep-mcp`, xem ghi chú trên)',
    (keep.get('args') or []) == ['--from', 'keep-mcp@latest', 'python', '-m', 'server'],
)
check(
    'default_perm là readonly (đấu xong chỉ đọc, nâng quyền sau)',
    keep.get('default_perm') == 'readonly',
)
check('có mô tả rủi ro của master token', 'MASTER TOKEN' in (keep.get('risk') or '').upper())

# === 3 ô đăng nhập ánh xạ đúng env ===
fields = {field['key']: field for field in (keep.get('auth') or {}).get('fields') or []}


def field(key):
    return fields.get(key) or {}


for key, env_name, label in (
    ('google_email', 'GOOGLE_EMAIL', 'ô email -> GOOGLE_EMAIL'),
    ('master_token', 'GOOGLE_MASTER_TOKEN', 'ô token -> GOOGLE_MASTER_TOKEN'),
    ('unsafe_mode', 'UNSAFE_MODE', 'ô unsafe -> UNSAFE_MODE'),
):
    check(label, field(key).get('env') == env_name)
check('ô unsafe là TUỲ CHỌN (để trống vẫn đấu được)', bool(field('unsafe_mode').get('optional')))
check('email là BẮT BUỘC', not field('google_email').get('optional'))
# Có ô App Password và Naota tự đổi nó ra token, nên master_token KHÔNG còn bắt buộc. Luật "phải có
# ÍT NHẤT MỘT trong hai" do cred_exchange kiểm ở server (xem test_cred_exchange), vì schema field chỉ
# nói được bắt buộc hay tuỳ chọn cho TỪNG ô, không nói được "một trong hai".
check(
    'app_password và master_token đều TUỲ CHỌN (có một trong hai là được)',
    bool(field('app_password').get('optional')) and bool(field('master_token').get('optional')),
)

# === Luật opt-in của UNSAFE_MODE: then chốt giữ bản fork sạch ===
login = {'google_email': 'a@gmail.com', 'master_token': 'aas_et/x'}
safe_env = mcp_catalog.build_env(keep, login)
check(
    'để trống ô unsafe -> env KHÔNG có UNSAFE_MODE (bản fork mặc định an toàn)',
    'UNSAFE_MODE' not in safe_env,
)
check(
    'để trống ô unsafe -> email và token vẫn được chuyển',
    safe_env.get('GOOGLE_EMAIL') == 'a@gmail.com'
    and safe_env.get('GOOGLE_MASTER_TOKEN') == 'aas_et/x',
)
unsafe_env = mcp_catalog.build_env(keep, {**login, 'unsafe_mode': 'true'})
check('gõ true vào ô unsafe -> env có UNSAFE_MODE=true', unsafe_env.get('UNSAFE_MODE') == 'true')

# === tool_meta phủ đúng 23 tool, không thừa không thiếu ===
meta = keep.get('tool_meta') or {}
declared = [tool for group in ('read', 'write', 'danger') for tool in meta.get(group) or []]
check('không tool nào bị khai hai lần', len(declared) == len(set(declared)))
check('phủ đủ 23 tool mà keep-mcp công bố', sorted(declared) == sorted(OFFICIAL_TOOLS))


# === Lớp chặn cứng theo mức quyền ===
def allowed(perm, tool, mode='full'):
    ok, _ = mcp_catalog.allowed(keep, perm, mode, tool)
    return ok


PASS, BLOCK = 'CHO QUA', 'BỊ CHẶN'
for perm, tool, verdict, note in (
    ('readonly', 'find', PASS, ''),
    ('readonly', 'get_note', PASS, ''),
    ('readonly', 'list_labels', PASS, ''),
    ('readonly', 'create_note', BLOCK, ''),
    ('readonly', 'update_note', BLOCK, ''),
    ('safe', 'create_note', PASS, ''),
    ('safe', 'update_note', PASS, ''),
    ('safe', 'add_label_to_note', PASS, ''),
    ('safe', 'delete_note', BLOCK, ' (xoá vĩnh viễn)'),
    ('safe', 'delete_label', BLOCK, ''),
    # Cố ý không đối xứng: mức Ghi nháp lấy lại được note nhưng không tự vứt đi được.
    ('safe', 'restore_note', PASS, ' (luôn gỡ lại được)'),
    ('safe', 'trash_note', BLOCK, ' (không tự vứt được)'),
    # Chia sẻ note cho người khác là đưa dữ liệu ra ngoài, khác hẳn sửa nội dung trong nhà.
    ('safe', 'add_note_collaborator', BLOCK, ' (chia sẻ ra ngoài)'),
    ('safe', 'remove_note_collaborator', BLOCK, ''),
    ('full', 'add_note_collaborator', PASS, ''),
    ('full', 'delete_note', PASS, ''),
):
    got = allowed(perm, tool)
    check(f'{perm}: {tool} {verdict}{note}', got if verdict == PASS else not got)

# === Trần của mode (loop nền) đè lên perm ===
check(
    'mode suggest ép về readonly: full + create_note vẫn BỊ CHẶN',
    not allowed('full', 'create_note', mode='suggest'),
)
check('mode suggest: find vẫn CHO QUA', allowed('full', 'find', mode='suggest'))
check(
    'mode auto ép tối đa safe: full + create_note CHO QUA',
    allowed('full', 'create_note', mode='auto'),
)
check('mode auto: full + delete_note vẫn BỊ CHẶN', not allowed('full', 'delete_note', mode='auto'))

# === Bản gửi cho UI không lộ secret ===
public = next((c for c in mcp_catalog.public_catalog() if c['id'] == 'google-keep'), None) or {}
check('public_catalog có google-keep', bool(public))
check(
    'public_catalog trả đủ 5 ô nhập (email, app password, oauth_token, master token, unsafe)',
    len(public.get('fields') or []) == 5,
)
check(
    "public_catalog có nút setup để UI vẽ 'Tạo App Password'",
    bool((public.get('setup') or {}).get('links')),
)
check(
    'public_catalog KHÔNG lộ tool_meta/validate nội bộ',
    'tool_meta' not in public and 'validate' not in public,
)

# === CANARY: cho thấy các phép kiểm trên có tác dụng thật, không phải lúc nào cũng xanh ===
fake = {'tool_meta': {'read': ['find'], 'write': ['create_note'], 'danger': ['delete_note']}}
check(
    'CANARY: connector giả cho phép create_note ở mức readonly thì check phải BẮT được '
    '-> tức là mcp_catalog.allowed đang chặn thật, không trả True vô điều kiện',
    not mcp_catalog.allowed(fake, 'readonly', 'full', 'create_note')[0],
)

finish()
print('\nOK - test_google_keep: tất cả pass')
