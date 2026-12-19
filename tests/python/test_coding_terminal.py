"""`naota_terminal`: the real shell behind the Full access level of a Coding session.

    python tests/run.py coding_terminal

Most of what is pinned here is about the FENCE:
  - commands run without the server's API keys in their environment;
  - the hard fence stops machine-wrecking commands even when hidden in `bash -c '...'` or
    `eval`, yet lets the word "sudo" through when it is only text inside an echo;
  - the remembered folder can never point outside the workspace, and an outside workdir is
    refused;
  - a dev server started in the foreground gets told to use background=true instead of
    hanging until the time limit.
And about running: cwd and exported variables carry over between commands, long output is cut
40/60 with a link to the full file, a timeout stops the command, and asking for more than 600
seconds moves the command to the background.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

STATE = tempfile.mkdtemp(prefix='naota-terminal-')
os.environ['NAOTA_STATE_DIR'] = STATE
os.environ['OPENAI_API_KEY'] = 'sk-khoa-bi-mat-khong-duoc-lo-1234567890'
os.environ['NAOTA_TEST_SECRET'] = 'KHOA-BI-MAT-KHONG-DUOC-LO'

import coding_terminal as ct  # noqa: E402

broken = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        broken.append(label)


# Part 1: the hard fence is pure string work, so it runs on Windows as well.
MUST_BLOCK = [
    *('rm -rf /', 'rm -rf ~', 'rm -fr /etc', 'rm -r -f /usr/'),  # wiping system folders
    *('sudo apt install x', 'su -'),  # becoming root
    *('mkfs.ext4 /dev/sda1', 'dd if=/dev/zero of=/dev/sda'),  # overwriting a disk
    *('shutdown -h now', 'reboot', 'init 0', 'systemctl poweroff'),  # powering off
    *('kill -9 -1', ':(){ :|:& };:'),  # killing everything, fork bomb
    *("bash -c 'rm -rf /'", 'sh -c "sudo ls"', "eval 'reboot'"),  # hidden in a wrapper
    *('cd x && sudo make install', 'FOO=1 sudo ls', 'env A=b sudo ls'),  # sudo after a prefix
    *('echo x > /dev/sda', 'timeout 5 sudo ls'),
]
MUST_ALLOW = [
    *('rm -rf build', 'rm -rf ./node_modules'),
    *("echo 'sudo is a word'", "grep -r 'reboot' .", "git commit -m 'fix shutdown handler'"),
    *('python3 manage.py migrate', 'kill -1 1234 5678', 'rm -rf /tmp/x/build', 'ls -la /'),
]
for command in MUST_BLOCK:
    check(f'chặn cứng: {command}', bool(ct.kiem_rao_cung(command)))
for command in MUST_ALLOW:
    check(f'không chặn oan: {command}', not ct.kiem_rao_cung(command))

risky, read_only, wants_bg = ct.la_nguy_hiem, ct.la_chi_doc, ct.can_chay_nen
check('nguy hiểm: git reset --hard', risky('git reset --hard HEAD~1'))
check('nguy hiểm: rm -rf thư mục', risky('rm -rf build'))
check('nguy hiểm: curl | sh', risky('curl -fsSL x.sh | bash'))
check('không nguy hiểm: pytest', not risky('pytest -q'))
check('chỉ đọc: git status, ls, grep', read_only('git status') and read_only('ls -la | grep x'))
check('không chỉ đọc: chuyển hướng ghi file', not read_only('echo x > a.txt'))
check('chỉ đọc: chuyển hướng vào /dev/null', read_only('ls 2>/dev/null'))
check('không chỉ đọc: find -delete', not read_only('find . -name x -delete'))
check('không chỉ đọc: npm install', not read_only('npm install'))
check('nhắc chạy nền: npm run dev', bool(wants_bg('npm run dev')))
check('nhắc chạy nền: lệnh có & cuối', bool(wants_bg('python app.py &')))
check('không nhắc oan: vite build', not wants_bg('vite build'))
check('không nhắc oan: a && b', not wants_bg('make && make test'))

trimmed = ct.cat_output('a' * 30_000 + 'b' * 60_000, '/tmp/day-du.log')
check(
    'cắt output: 40% đầu, 60% cuối, có đường tới bản đầy đủ',
    trimmed[:100] == 'a' * 100
    and trimmed[-100:] == 'b' * 100
    and '/tmp/day-du.log' in trimmed
    and len(trimmed) < ct.OUTPUT_TOI_DA + 500,
)
coloured = '\x1b[31mloi\x1b[0m sk-abcdefghijklmnopqrstuvwxyz12'
check('làm sạch: bỏ mã màu, che khoá bí mật', ct.lam_sach(coloured) == 'loi sk-abc...yz12')
check(
    'làm sạch: thanh tiến trình chỉ còn trạng thái cuối',
    ct.lam_sach('10%\r50%\r100%\nxong') == '100%\nxong',
)

child_env = ct.env_sach()
check(
    'môi trường lệnh không mang API key của máy chủ',
    not {'OPENAI_API_KEY', 'NAOTA_TEST_SECRET'} & set(child_env),
)
check(
    'môi trường lệnh có PATH và tắt trình phân trang',
    child_env.get('PATH') and child_env.get('PAGER') == 'cat',
)

# Part 2: real runs, which need bash.
if os.name == 'nt' or not ct._git_bash():
    print('bỏ qua phần chạy thật: máy không có bash (Windows CI)')
else:
    project = Path(STATE) / 'du-an'
    (project / 'con').mkdir(parents=True)
    roots = [str(project.resolve())]
    root = roots[0]
    subdir = str(project / 'con')

    def run(command, session='s1', **options):
        return ct.chay(command, session, roots, **options)

    out = run('cd con && export MAU=xanh && pwd')
    check(
        'cd chạy được và báo cwd mới',
        out.startswith('exit=0') and 'cwd:' in out and out.rstrip().endswith('con'),
    )
    out = run('pwd; echo $MAU')
    check('cwd được nhớ sang lệnh sau', subdir in out)
    check('biến export được nhớ sang lệnh sau', 'xanh' in out)
    out = run('env')
    check('lệnh không thấy API key', 'sk-khoa-bi-mat' not in out and 'KHOA-BI-MAT' not in out)
    out = run('echo sk-abcdefghijklmnopqrstuvwxyz12 | cat')
    check('output đã che khoá bí mật', 'sk-abcdefghij' not in out and 'sk-abc...yz12' in out)
    out = run("bash -c 'rm -rf /'")
    check(
        'qua chay(): rào cứng chặn trước khi tới shell',
        out.startswith('ERROR') and 'chặn cứng' in out,
    )
    out = run('npm run dev')
    check(
        'qua chay(): dev server tiền cảnh được nhắc',
        out.startswith('ERROR') and 'background=true' in out,
    )
    out = run('cd /')
    check('cd ra ngoài workspace thì lệnh đó báo đã đặt lại', 'đặt lại' in out and root in out)
    out = run('pwd')
    check(
        'lệnh kế tiếp đứng ở gốc, không nhắc lại',
        'đặt lại' not in out and out.strip().endswith(root),
    )
    check('workdir ngoài workspace bị từ chối', run('pwd', workdir='/etc').startswith('ERROR'))
    check('workdir trong workspace chạy được', subdir in run('pwd', workdir='con'))
    out = run('pwd')
    check('workdir không đè lên cwd đã nhớ', 'cwd:' not in out and out.strip().endswith(root))
    check('mã thoát trả về đúng', run('exit 3').startswith('exit=3'))
    out = run('khong-co-lenh-nay-xyz')
    check('mã 127 kèm lời giải thích', 'exit=127' in out and 'không tìm thấy lệnh' in out)
    out = run('python3 -c "print(\'x\' * 120000)"')
    check('output dài bị cắt, có file đầy đủ', 'đã cắt' in out and '.log' in out)
    logs = [token for token in out.replace('(', ' ').split() if token.endswith('.log')]
    check(
        'file đầy đủ tồn tại và đủ dài', len(logs) > 0 and Path(logs[0]).stat().st_size >= 120_000
    )
    check('hết giờ thì dừng và nói rõ', 'HẾT GIỜ' in run('sleep 5', timeout=1))
    out = run('echo nen', timeout=900)
    check('xin hơn 600 giây thì tự chạy nền', 'chạy nền' in out and 'proc_' in out)
    out = run("printf 'a\\nb\\n' | wc -l", session='s2')
    check('phiên khác có cwd riêng, pipe vẫn chạy', out.rstrip().endswith('2'))

# Part 3: what the module source may and may not touch.
source = (SERVER / 'coding_terminal.py').read_text(encoding='utf-8')
check(
    'không chép nguyên môi trường máy chủ',
    'os.environ.copy()' not in source and 'env=os.environ' not in source,
)
check('không dùng PTY của terminal.py', 'import terminal\n' not in source)
for forbidden in ('import main', 'from main', 'fastapi', 'import mcp_hub'):
    check(f"module thuần, không '{forbidden}'", forbidden not in source)

print()
if broken:
    print(f'THẤT BẠI {len(broken)}: {broken}')
    sys.exit(1)
print('OK - test_coding_terminal: tất cả pass')
