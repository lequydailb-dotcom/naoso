"""Kiểm `naota_run_command`, tool cho engine không native chạy lệnh trên máy.

Chạy riêng: python tests/run.py run_command_quyen

Tool này nguy hiểm nhất trong bộ tool của Naota, nên phần lớn mục dưới đây kiểm việc CHẶN.
Có ba hàng rào, mỗi hàng rào một nhóm phép thử:
  - Không đi qua shell: chuỗi có `&&`, `;`, `|`, `$(...)` bị từ chối ngay. Thiếu nó thì chỉ một
    dấu chấm phẩy là vượt qua được danh sách lệnh cho phép.
  - Env chỉ gồm vài biến được chọn: lệnh model đặt ra không nhìn thấy API key của server. Cũng vì
    vậy mà model không được dùng PTY của `terminal.py`.
  - Thư mục chạy bị giữ trong thư mục làm việc: `cwd` model gửi lên không thoát ra ngoài được.
"""

from _paths import SERVER  # noqa: E402
import os
import sys
import tempfile
from pathlib import Path

_STATE = tempfile.mkdtemp(prefix='naota-runcmd-')
os.environ['NAOTA_STATE_DIR'] = _STATE
# Một biến giả làm bí mật trong env của tiến trình test: lệnh con phải không đọc được nó.
os.environ['NAOTA_TEST_SECRET'] = 'KHOA-BI-MAT-KHONG-DUOC-LO'

import run_command as rc  # noqa: E402
from coding_ctx import CodingToolContext  # noqa: E402

_failed = []


def check(label, passed):
    print(f'{"ok  " if passed else "FAIL"} {label}')
    if not passed:
        _failed.append(label)


WS = Path(_STATE) / 'du-an'
(WS / 'con').mkdir(parents=True, exist_ok=True)
(WS / 'a.txt').write_text('noi dung a', encoding='utf-8')


def ctx(muc='auto', root=None):
    return CodingToolContext(
        session_id='s', workspace_root=str(root or WS), permission_mode=muc, is_git_repo=False
    )


def run(cmd, muc='auto', **kw):
    return rc.chay(cmd, ctx(muc), **kw)


def allowed(argv, muc):
    return rc.kiem_quyen(argv, muc) == ''


def tool_names(tools):
    return [t['fn'] for t in tools]


# 1) Ký tự shell bị từ chối trước mọi thứ khác

SHELL_TRICKS = (
    'ls && rm -rf /',
    'ls; whoami',
    'cat a.txt | grep x',
    'echo $(whoami)',
    'ls > out.txt',
    'echo `id`',
)
for trick in SHELL_TRICKS:
    parts, err = rc.tach(trick)
    check(f'từ chối ký tự shell: {trick[:24]}', not parts and bool(err))

check(
    'lệnh thường tách được',
    rc.tach('pytest -q tests/test_a.py')[0] == ['pytest', '-q', 'tests/test_a.py'],
)
check(
    'nháy kép giữ nguyên thành một tham số',
    rc.tach('grep -r "hello world" .')[0][2] == 'hello world',
)
parts, err = rc.tach('')
check('lệnh rỗng bị từ chối', not parts and bool(err))


# 2) Chip suggest thì không chạy lệnh nào

res = run('ls', 'suggest')
check('suggest: không chạy', not res.da_chay)
check('suggest: nói rõ vì sao và chỉ cách nâng', 'suggest' in res.error and 'auto' in res.error)


# 3) Chip auto: chỉ những lệnh trong danh sách cho phép (True = được chạy)

AUTO_CASES = (
    ('auto: cho pytest', ['pytest'], True),
    ('auto: cho ls', ['ls', '-la'], True),
    ('auto: cho git status', ['git', 'status'], True),
    ('auto: cho git diff', ['git', 'diff'], True),
    ('auto: CHẶN git commit', ['git', 'commit', '-m', 'x'], False),
    ('auto: CHẶN git push', ['git', 'push'], False),
    ('auto: CHẶN git reset', ['git', 'reset', '--hard'], False),
    ('auto: CHẶN git checkout', ['git', 'checkout', 'main'], False),
    ('auto: cho npm test', ['npm', 'test'], True),
    (
        'auto: CHẶN npm install (đụng mạng, ghi ngoài workspace)',
        ['npm', 'install', 'left-pad'],
        False,
    ),
    ('auto: CHẶN chương trình lạ', ['docker', 'ps'], False),
)
for label, argv, want in AUTO_CASES:
    check(label, allowed(argv, 'auto') is want)
check(
    'auto: câu từ chối chỉ đúng cách nâng quyền',
    'full' in rc.kiem_quyen(['docker', 'ps'], 'auto'),
)

check(
    "so bằng TÊN CHƯƠNG TRÌNH, không phải chuỗi con: 'gitfoo' không lọt",
    not allowed(['gitfoo'], 'auto'),
)
check('đường dẫn đầy đủ vẫn nhận ra tên chương trình', allowed(['/usr/bin/git', 'status'], 'auto'))
check('đuôi .exe của Windows vẫn nhận ra', allowed(['git.exe', 'status'], 'auto'))


# 4) Chip full mở rộng hơn, nhưng vài lệnh bị chặn ở mọi chip

check('full: cho git commit', allowed(['git', 'commit', '-m', 'x'], 'full'))
check('full: cho npm install', allowed(['npm', 'install'], 'full'))
check('full: cho chương trình lạ', allowed(['docker', 'ps'], 'full'))

for prog in ('rm', 'dd', 'mkfs', 'shutdown', 'sudo', 'chmod', 'curl', 'wget'):
    check(f'CHẶN CỨNG ở MỌI mức kể cả full: {prog}', not allowed([prog, '-x'], 'full'))
check(
    'câu chặn cứng nói rõ là rào cứng, không phải thiếu quyền',
    'MỌI mức' in rc.kiem_quyen(['rm', '-rf', '/'], 'full'),
)


# 5) Lệnh chạy thật và chạy đúng chỗ

res = run('python -c "print(\'xin chao\')"')
check('chạy thật được', res.da_chay and res.ok)
check('bắt được stdout', 'xin chao' in res.output)
check('exit code 0', res.exit_code == 0)

res = run('python -c "import sys; sys.exit(3)"')
check('mã thoát khác 0 -> ok=False nhưng vẫn da_chay', res.da_chay and not res.ok)
check('giữ đúng mã thoát', res.exit_code == 3)

PRINT_CWD = 'python -c "import os; print(os.getcwd())"'
check('chạy ĐÚNG trong thư mục làm việc', str(WS.resolve()) in run(PRINT_CWD).output)
check('cwd con được phép', str((WS / 'con').resolve()) in run(PRINT_CWD, cwd='con').output)


# 6) Env của lệnh con là bản rút gọn, không mang bí mật của server

res = run("python -c \"import os; print(os.environ.get('NAOTA_TEST_SECRET', 'KHONG-THAY'))\"")
check(
    'lệnh con KHÔNG thấy biến bí mật của env server',
    'KHONG-THAY' in res.output and 'KHOA-BI-MAT' not in res.output,
)
res = run('python -c "import os; print(len(os.environ))"')
check(
    'env truyền xuống rất nhỏ, không phải nguyên env server',
    res.ok and int(res.output.strip().splitlines()[-1]) < 20,
)


# 7) cwd không thoát ra khỏi thư mục làm việc

res = run('ls', cwd='../..')
check('cwd trỏ ra ngoài workspace -> chặn', not res.da_chay)
check('câu chặn nêu thư mục làm việc', str(WS.resolve()) in res.error)
check('cwd tuyệt đối ra ngoài -> chặn', not run('ls', cwd='/etc').da_chay)
res = run('ls', cwd='khong-co-thu-muc-nay')
check(
    'cwd không tồn tại -> câu lỗi nói được, không nổ',
    not res.da_chay and 'thư mục' in res.error,
)


# 8) Giới hạn thời gian chạy

res = run('python -c "import time; time.sleep(30)"', timeout_s=1)
check('quá trần thời gian -> bị dừng', not res.ok)
check('quá trần -> câu lỗi nói rõ số giây', 'giây' in res.error)
check('quá trần -> không treo lâu hơn trần bao nhiêu', res.elapsed < 10)

check(
    'timeout model tự đặt bị kẹp ở trần trên (không treo cả lượt chat)',
    run('python -c "print(1)"', timeout_s=99999).ok,
)


# 9) Output quá dài bị cắt nhưng phần cuối vẫn còn

res = run("python -c \"print('x' * 50000); print('DONG-CUOI-QUAN-TRONG')\"")
check('output quá dài bị cắt', len(res.output) <= rc.OUTPUT_TOI_DA + 200)
check('cắt output vẫn GIỮ ĐUÔI (lỗi thật thường ở đuôi)', 'DONG-CUOI-QUAN-TRONG' in res.output)
check('có nói rõ đã cắt bao nhiêu', 'cắt' in res.output)


# 10) Phiên không gắn thư mục làm việc thì không chạy

res = rc.chay('ls', CodingToolContext())
check('phiên không gắn thư mục -> không chạy', not res.da_chay)
check('câu lỗi chỉ đúng chỗ cần làm', 'trang Coding' in res.error)


# 11) Chương trình không có trên máy: trả câu lỗi, không ném ngoại lệ

res = run('chuong-trinh-khong-co-that --x', 'full')
check(
    'chương trình không có -> không ném, trả câu nói được',
    not res.da_chay and 'Không tìm thấy' in res.error,
)


# 12) Chuỗi kết quả gửi lại cho model

packed = rc.ket_qua_cho_model(run('python -c "print(\'abc\')"'))
check('kết quả cho model: mã thoát đứng TRƯỚC (nén theo spec)', packed.startswith('exit=0'))
check('kết quả cho model: có thời gian chạy', 's)' in packed)
check('kết quả cho model: có output', 'abc' in packed)
check(
    'bị chặn -> gói thành ERROR cho model',
    rc.ket_qua_cho_model(run('ls', 'suggest')).startswith('ERROR:'),
)


# 13) Hub chỉ cấp tool này cho phiên coding có thư mục làm việc

import mcp_hub  # noqa: E402

plain_tools, _ = mcp_hub._builtin_tools('full', str(WS))
check(
    'phiên KHÔNG có thư mục làm việc -> hub KHÔNG cấp naota_run_command',
    'naota_run_command' not in tool_names(plain_tools),
)

code_tools, code_reg = mcp_hub._builtin_tools(
    'full', str(WS), workspace_root=str(WS), coding_ctx_cua_phien=ctx('auto')
)
check('phiên coding -> hub cấp naota_run_command', 'naota_run_command' in tool_names(code_tools))
check(
    'naota_run_command khai effect full (mức quyền cao nhất của hub)',
    code_reg['naota_run_command']['required_mode'] == 'full',
)
check(
    'naota_run_command nằm trong nhóm hạt nhân, không bị tầng lazy giấu',
    'naota_run_command' in mcp_hub.CORE_TOOL_FNS,
)

no_ctx_tools, _ = mcp_hub._builtin_tools('full', str(WS), workspace_root=str(WS))
check(
    'có workspace nhưng THIẾU ctx -> vẫn không cấp tool chạy lệnh',
    'naota_run_command' not in tool_names(no_ctx_tools),
)

# Chip suggest giờ không nhận tool này từ hub (bản cũ cấp rồi mới chặn lúc chạy). run_command
# vẫn tự chặn suggest khi bị gọi thẳng, như mục 2 ở trên.
_, suggest_reg = mcp_hub._builtin_tools(
    'full', str(WS), workspace_root=str(WS), coding_ctx_cua_phien=ctx('suggest')
)
check('qua hub, mức suggest không được cấp tool chạy lệnh', 'naota_run_command' not in suggest_reg)
_, plan_reg = mcp_hub._builtin_tools(
    'suggest', str(WS), workspace_root=str(WS), coding_ctx_cua_phien=ctx('auto')
)
check(
    'lượt /plan (trần suggest) ở chip Tự động cũng không có tool chạy lệnh',
    'naota_run_command' not in plan_reg,
)

hub_text = (SERVER / 'mcp_hub.py').read_text(encoding='utf-8')
check(
    'mức quyền của phiên nằm trong khoá cache (hai phiên cùng repo khác chip không lẫn nhau)',
    "chip = getattr(coding_ctx_cua_phien, 'permission_mode', '')" in hub_text
    and '_ten_goc(workspace_root), chip,' in ' '.join(hub_text.split()),
)


# 14) Những điều mã nguồn run_command.py không được làm

rc_text = (SERVER / 'run_command.py').read_text(encoding='utf-8')
check('TUYỆT ĐỐI không shell=True', 'shell=True' not in rc_text)
check('có nói rõ shell=False', 'shell=False' in rc_text)
check('không dùng PTY của terminal.py', 'import terminal' not in rc_text)
check('không thừa kế nguyên env server', 'os.environ.copy()' not in rc_text)
for banned in ('import main', 'from main', 'fastapi'):
    check(f"module thuần, không '{banned}'", banned not in rc_text)

print()
if not _failed:
    print('OK - test_run_command_quyen: tất cả pass')
else:
    print(f'THẤT BẠI {len(_failed)}: {_failed}')
    sys.exit(1)
