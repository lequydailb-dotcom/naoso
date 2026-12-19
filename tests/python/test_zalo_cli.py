"""Kiểm lớp gọi CLI Zalo `naota-zalo` (server/zalo_cli.py) mà plugin zalo-image, zalo-group dùng chung.

    python tests/run.py zalo_cli      (chạy offline, không đụng npx hay npm thật)

Ba nhóm lỗi dưới đây từng làm (hoặc suýt làm) hỏng tin Zalo gửi thật, nên mỗi nhóm có canary riêng:
  1. Vị trí tham số. Commander 14.0.3 (bản CLI đóng gói kèm) cho cờ nhiều giá trị như `--mention a b`
     ăn hết mọi thứ đứng sau, kể cả tham số vị trí; còn chuỗi mở đầu bằng "-" ("- Họp lúc 9h") lại
     bị hiểu là cờ. Cách đúng: tham số vị trí trước, cờ sau; gặp chuỗi mở đầu bằng "-" thì cờ trước,
     chèn `--`, rồi mới tới tham số vị trí.
  2. Mã thoát không đủ tin. Zalo từ chối thì CLI chỉ in "✗ ..." (hàm `error()` trong
     src/utils/output.js) và vẫn thoát 0. Muốn coi là gửi được thì phải vừa mã 0 vừa có JSON ở stdout.
  3. cmd.exe trên Windows. Chạy `npx.cmd` qua `cmd /c` thì `& | ^ %` trong tin bị cmd hiểu thành lệnh:
     tin hỏng và mở đường chèn lệnh. Phải gọi thẳng `node npx-cli.js`; buộc phải qua cmd thì chặn
     những tham số có ký tự nguy hiểm.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import os
import sys
import tempfile
import time
import types
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import zalo_cli as Z  # noqa: E402

# Cô lập: chỗ cài trỏ vào một thư mục rỗng và tắt tự cài, để test không bao giờ gọi npm hay ra mạng.
BLANK_ROOT = Path(tempfile.mkdtemp(prefix='zcli-empty-'))
Z.install_dir = lambda: BLANK_ROOT / 'tools' / Z.CLI_NAME
Z.AUTO_INSTALL = False

ANSI_ESC = chr(27)
POSIX_NPX = '/usr/bin/npx'
POSIX_NODE = '/usr/bin/node'
WIN_NPX = 'C:/Program Files/nodejs/npx.cmd'
WIN_NODE = 'C:/Program Files/nodejs/node.exe'
WIN_NPX_CLI = 'C:/Program Files/nodejs/node_modules/npm/bin/npx-cli.js'
NPX_PREFIX = [POSIX_NPX, '-y', '--prefer-offline', Z.CLI_PACKAGE, '--json']

ORIGINAL_OS = Z.os
ORIGINAL_SHUTIL = Z.shutil
failures = []


def expect(label, passed, detail=''):
    shown = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + shown)
    if not passed:
        failures.append(label)


def tail_after(argv, word):
    """Phần argv nằm sau lệnh con `word`."""
    return argv[argv.index(word) + 1 :]


def fake_which(table):
    return types.SimpleNamespace(which=lambda name: table.get(name))


def use_env(windows, commands, existing_files=None):
    """Đặt hệ điều hành giả, bảng lệnh tìm thấy và tập file coi như có; trả về Path.is_file trước đó."""
    known = existing_files or {}
    Z.os = types.SimpleNamespace(
        name='nt' if windows else 'posix', environ=os.environ, path=os.path
    )
    Z.shutil = fake_which(commands)
    previous = Path.is_file
    Path.is_file = lambda self: str(self).replace('\\', '/') in known or previous(self)
    return previous


@contextlib.contextmanager
def simulated(windows, commands, existing_files=None):
    previous = use_env(windows, commands, existing_files)
    try:
        yield
    finally:
        Path.is_file = previous


def send_argv(texts, flags=()):
    return Z.build_argv(['msg', 'send'], texts, list(flags))


# ---- 1. vị trí tham số ----
with simulated(False, {'npx': POSIX_NPX}):
    mention_argv = send_argv(
        ['T1', 'xin chào @Vương'], ['-t', '1', '--mention', '0:111:5', '9:222:4']
    )
    expect(
        'tham số vị trí nằm trước, cờ nhiều giá trị nằm cuối (để --mention không nuốt threadId và nội dung)',
        tail_after(mention_argv, 'send')
        == ['T1', 'xin chào @Vương', '-t', '1', '--mention', '0:111:5', '9:222:4'],
        mention_argv,
    )
    expect(
        'cờ --json trước lệnh con, đúng gói đã ghim, npx đọc cache trước (tag cố định)',
        mention_argv[:5] == NPX_PREFIX and mention_argv.index('--json') < mention_argv.index('msg'),
        mention_argv,
    )

    dashed_argv = send_argv(['T1', '- họp lúc 9h'], ['-t', '1', '--mention', '0:111:5'])
    expect(
        "nội dung mở đầu bằng '-': cờ lên trước, chèn `--`, rồi tham số vị trí (không bị hiểu là cờ)",
        tail_after(dashed_argv, 'send')
        == ['-t', '1', '--mention', '0:111:5', '--', 'T1', '- họp lúc 9h'],
        dashed_argv,
    )
    note_argv = Z.build_argv(['group', 'note-create'], ['G1', '- ghi chú'], [])
    expect(
        "không cờ nào mà nội dung mở đầu bằng '-' thì vẫn chèn `--`",
        tail_after(note_argv, 'note-create') == ['--', 'G1', '- ghi chú'],
        note_argv,
    )
    poll_argv = Z.build_argv(
        ['poll', 'create'], ['G1', 'Ăn gì?', 'Phở', 'Bún'], ['--multi', '--expire', '30']
    )
    expect(
        'poll: câu hỏi và các lựa chọn (tham số biến thiên) nằm trước cờ',
        tail_after(poll_argv, 'create')
        == ['G1', 'Ăn gì?', 'Phở', 'Bún', '--multi', '--expire', '30'],
        poll_argv,
    )
    expect(
        'máy không có npx thì trả None, không đoán đường',
        (use_env(False, {}) and send_argv(['a', 'b'])) is None,
    )

# ---- 2. Windows: tránh cmd.exe ----
with simulated(True, {'npx': WIN_NPX, 'node': WIN_NODE}, {WIN_NPX_CLI: True}):
    launcher = Z.npx_command()
    expect(
        'CANARY: Windows có node và npx-cli.js thì gọi node TRỰC TIẾP, không qua cmd.exe',
        launcher is not None
        and os.path.basename(launcher[0]).lower() == 'node.exe'
        and launcher[1].replace('\\', '/') == WIN_NPX_CLI,
        launcher,
    )
    symbol_argv = send_argv(['T1', 'Họp & chốt, giảm 50%!'])
    expect(
        'vì vậy nội dung chứa & % ! được giữ nguyên và không bị chặn',
        Z.unsafe_for_cmd(symbol_argv) is None and 'Họp & chốt, giảm 50%!' in symbol_argv,
        symbol_argv,
    )

with simulated(True, {'npx': WIN_NPX, 'node': None}, {}):
    launcher = Z.npx_command()
    expect(
        'chỉ khi thiếu npx-cli.js mới phải dùng cmd.exe /c',
        launcher[:2] == ['cmd.exe', '/c'],
        launcher,
    )
    risky_argv = send_argv(['T1', 'a & calc'])
    expect(
        'CANARY: đã phải qua cmd mà nội dung có ký tự cmd hiểu thành lệnh thì TỪ CHỐI (chèn lệnh)',
        '&' in (Z.unsafe_for_cmd(risky_argv) or ''),
        Z.unsafe_for_cmd(risky_argv),
    )
    for symbol in ('|', '<', '>', '^', '%', '!', '"', '\n'):
        expect(
            f'qua cmd thì chặn ký tự {symbol!r}',
            Z.unsafe_for_cmd(send_argv(['T1', f'x{symbol}y'])) is not None,
        )
    plain_argv = send_argv(['T1', 'Họp lúc 9h nhé'], ['-t', '1'])
    expect('qua cmd vẫn để tin bình thường đi qua', Z.unsafe_for_cmd(plain_argv) is None)
Z.os, Z.shutil = ORIGINAL_OS, ORIGINAL_SHUTIL

# ---- 3. đọc kết quả: thoát 0 chưa chắc đã thành công ----
ok, data, err = Z.interpret(0, '{"message":{"msgId":"9"}}', '')
expect(
    'thoát 0 kèm JSON là thành công, có dữ liệu',
    ok and data['message']['msgId'] == '9' and err == '',
)

colored_refusal = ANSI_ESC + '[31m  ✗ Create poll failed: Bạn không có quyền' + ANSI_ESC + '[39m\n'
ok, data, err = Z.interpret(0, '', colored_refusal)
expect(
    'CANARY: thoát 0 mà stdout rỗng, stderr có dòng ✗ là THẤT BẠI (CLI không đổi mã thoát)',
    ok is False and 'không có quyền' in err,
    err,
)
expect('câu lỗi đã bỏ mã màu ANSI', ANSI_ESC not in err and '✗' not in err, repr(err))

ok, data, err = Z.interpret(0, '', '')
expect('thoát 0 mà không in gì cũng tính thất bại, kèm lý do', ok is False and err != '')

ok, data, err = Z.interpret(1, '', 'Thread not found')
expect(
    'thoát khác 0 là thất bại và nêu nguyên nhân',
    ok is False and 'Thread not found' in err and 'mã 1' in err,
)

ok, data, err = Z.interpret(None, None, 'quá 120 giây chưa xong')
expect('quá giờ thì báo là quá giờ', ok is False and '120' in err)
expect(
    'JSON lẫn giữa các dòng trạng thái vẫn tách ra được',
    Z.parse_json('đang tải…\n{"a": [1, 2]}\nxong') == {'a': [1, 2]},
)
expect(
    'chuỗi không phải JSON cho ra None (không đoán)',
    Z.parse_json('hello') is None and Z.parse_json('') is None and Z.parse_json(None) is None,
)
expect('đọc được cả mảng JSON', Z.parse_json('[1,2]') == [1, 2])

# ---- 3b. dấu ✗ nằm ở stdout ----
ok, data, err = Z.interpret(0, '✗ Not logged in. Run: zalo-agent login', '')
expect(
    "thoát 0 nhưng stdout là '✗ ...' (chưa đăng nhập) thì thất bại, câu lỗi bỏ dấu ✗",
    ok is False and err == 'Not logged in. Run: zalo-agent login',
    err,
)


# ---- 3c. bản cài sẵn: gọi node trực tiếp, bỏ qua npx ----
class InstallSpot:
    """Thư mục cài hiện hành mà Z.install_dir trỏ vào; đổi sang thư mục mới cho từng ca."""

    root = None

    @classmethod
    def renew(cls, reset_state=True):
        cls.root = Path(tempfile.mkdtemp(prefix='zcli-inst-')) / 'tools' / Z.CLI_NAME
        Z.install_dir = lambda: cls.root
        if reset_state:
            Z._install_state.update(task=None, failed_at=0.0)
        return cls.root

    @classmethod
    def entry(cls):
        return cls.root / 'node_modules' / Z.CLI_NAME / 'src' / 'index.js'

    @classmethod
    def mark(cls, text):
        (cls.root / Z._INSTALL_MARK).write_text(text, encoding='utf-8')


InstallSpot.renew(reset_state=False)
entry_js = InstallSpot.entry()
posix_tools = {'npx': POSIX_NPX, 'node': POSIX_NODE, 'npm': '/usr/bin/npm'}

with simulated(False, posix_tools):
    expect(
        'chưa cài thì không gọi trực tiếp, vẫn đi qua npx',
        Z.direct_command() is None and send_argv(['a', 'b'])[:5] == NPX_PREFIX,
    )

    entry_js.parent.mkdir(parents=True)
    entry_js.write_text('', encoding='utf-8')
    expect(
        'CANARY: có index.js mà CHƯA có dấu cài xong (đang cài dở) thì không dùng',
        Z.cli_entry() is None and Z.direct_command() is None,
    )
    InstallSpot.mark('zalo-agent-cli@1.0.0')
    expect(
        'CANARY: dấu cài ghi phiên bản KHÁC bản đang ghim thì bỏ qua (đổi bản ghim là phải cài lại)',
        Z.cli_entry() is None,
    )
    InstallSpot.mark(Z.CLI_PACKAGE)
    expect(
        'cài xong đúng bản ghim thì dùng',
        Z.cli_entry() == entry_js and Z.direct_command() == [POSIX_NODE, str(entry_js)],
        Z.direct_command(),
    )

    direct_argv = send_argv(['T1', 'xin chào'], ['-t', '1', '--mention', '0:111:5'])
    expected_direct = [POSIX_NODE, str(entry_js), '--json', 'msg', 'send', 'T1', 'xin chào']
    expected_direct += ['-t', '1', '--mention', '0:111:5']
    expect(
        'gọi trực tiếp: node index.js --json <lệnh>, không còn npx hay -y',
        direct_argv == expected_direct,
        direct_argv,
    )
    dashed_direct = send_argv(['T1', '- họp'], ['-t', '1'])
    expect(
        "gọi trực tiếp vẫn theo luật vị trí: chuỗi mở đầu bằng '-' thì cờ trước rồi `--`",
        tail_after(dashed_direct, 'send') == ['-t', '1', '--', 'T1', '- họp'],
        dashed_direct,
    )

    entry_js.unlink()
    expect(
        'index.js biến mất thì trở lại npx',
        Z.cli_entry() is None and send_argv(['a', 'b'])[:2] == [POSIX_NPX, '-y'],
    )
    entry_js.write_text('', encoding='utf-8')
    Z.shutil = fake_which({'npx': POSIX_NPX})
    expect('có bản cài mà máy thiếu node thì trở lại npx', Z.direct_command() is None)
    Z.shutil = fake_which(posix_tools)

    with simulated(True, {'npx': WIN_NPX, 'node': WIN_NODE}, {}):
        windows_argv = send_argv(['T1', 'Họp & chốt 50%'])
        expect(
            'CANARY: Windows gọi thẳng node.exe nên không qua cmd.exe, nội dung có & % còn nguyên',
            os.path.basename(windows_argv[0]).lower() == 'node.exe'
            and Z.unsafe_for_cmd(windows_argv) is None
            and 'Họp & chốt 50%' in windows_argv,
            windows_argv,
        )
    Z.os, Z.shutil = ORIGINAL_OS, ORIGINAL_SHUTIL

# ---- 3d. cài ngầm ----
Z.os, Z.shutil = ORIGINAL_OS, ORIGINAL_SHUTIL

# npm giả: đọc --prefix, in lại tham số ra stderr và tạo index.js như một lần cài thật.
FAKE_NPM_SCRIPT = '\n'.join(
    [
        'import sys, pathlib',
        "root = pathlib.Path(sys.argv[sys.argv.index('--prefix') + 1])",
        "sys.stderr.write(' '.join(sys.argv[1:]))",
        "(root / 'node_modules' / 'naota-zalo' / 'src').mkdir(parents=True)",
        "(root / 'node_modules' / 'naota-zalo' / 'src' / 'index.js').write_text('')",
        '',
    ]
)


def install_with(script):
    """Cài vào thư mục mới bằng một lệnh python giả làm npm; trả kết quả của Z._install()."""
    InstallSpot.renew()
    Z.npm_command = lambda: [sys.executable, '-c', script]
    return asyncio.run(Z._install())


InstallSpot.renew()
legacy_pkg = InstallSpot.root.parent / 'zalo-agent-cli'
legacy_src = legacy_pkg / 'node_modules' / 'zalo-agent-cli' / 'src'
legacy_src.mkdir(parents=True)
(legacy_src / 'index.js').write_text('', encoding='utf-8')
Z.npm_command = lambda: [sys.executable, '-c', FAKE_NPM_SCRIPT]
installed = asyncio.run(Z._install())
expect(
    'cài xong bản mới thì xoá bản cài của gói cũ (zalo-agent-cli) nằm cạnh',
    installed and not legacy_pkg.exists(),
)
expect(
    'cài bằng npm giả: có index.js VÀ dấu cài xong',
    installed and Z.cli_entry() is not None and (InstallSpot.root / 'package.json').is_file(),
    installed,
)
expect(
    'CANARY: dấu cài chỉ được ghi SAU khi đã có index.js (cài dở không tính là xong)',
    (InstallSpot.root / Z._INSTALL_MARK).read_text(encoding='utf-8') == Z.CLI_PACKAGE,
)

installed = install_with('import sys; sys.exit(3)')
expect(
    'npm thoát khác 0 là cài hỏng, không có dấu cài',
    installed is False
    and Z.cli_entry() is None
    and not (InstallSpot.root / Z._INSTALL_MARK).exists(),
)

installed = install_with('pass')
expect(
    'npm báo xong mà thiếu index.js vẫn là cài hỏng', installed is False and Z.cli_entry() is None
)

Z.INSTALL_TIMEOUT = 1
installed = install_with('import time; time.sleep(30)')
Z.INSTALL_TIMEOUT = 300
expect(
    'npm quá giờ thì bị giết, báo hỏng, không treo', installed is False and Z.cli_entry() is None
)

# start_install: mỗi lúc chỉ một lần cài, vừa hỏng thì nghỉ, cài rồi thì thôi.
install_runs = []


async def fake_install_succeeds():
    install_runs.append(1)
    await asyncio.sleep(0.05)
    return True


async def fake_install_fails():
    install_runs.append(1)
    return False


async def trigger_installs(times=3):
    for _ in range(times):
        Z.start_install()
    pending = Z._install_state['task']
    if pending is not None:
        await pending


Z.AUTO_INSTALL = True
Z.npm_command = lambda: ['npm']
InstallSpot.renew()
Z._install = fake_install_fails
asyncio.run(trigger_installs())
expect('gọi start_install dồn dập cũng chỉ chạy đúng MỘT lần', len(install_runs) == 1, install_runs)
expect('cài hỏng thì lưu thời điểm hỏng', Z._install_state['failed_at'] > 0)

install_runs.clear()
asyncio.run(trigger_installs())
expect(
    'CANARY: vừa hỏng thì lượt sau KHÔNG thử lại (không cài lại mỗi lần trả lời)',
    install_runs == [],
)
Z._install_state['failed_at'] = time.time() - Z.INSTALL_RETRY - 1
asyncio.run(trigger_installs())
expect('hết thời gian chờ thì thử lại', len(install_runs) == 1, install_runs)

install_runs.clear()
InstallSpot.renew()
Z.AUTO_INSTALL = False
asyncio.run(trigger_installs())
expect('tắt AUTO_INSTALL thì không cài', install_runs == [])

Z.AUTO_INSTALL = True
Z.npm_command = lambda: None
asyncio.run(trigger_installs())
expect('máy không có npm thì bỏ qua, không cài, không báo lỗi', install_runs == [])

Z.npm_command = lambda: ['npm']
Z.start_install()
expect(
    'gọi khi không có vòng lặp sự kiện thì không làm gì và không lỗi',
    install_runs == [] and Z._install_state['task'] is None,
)

ready_entry = InstallSpot.entry()
ready_entry.parent.mkdir(parents=True)
ready_entry.write_text('', encoding='utf-8')
InstallSpot.mark(Z.CLI_PACKAGE)
asyncio.run(trigger_installs())
expect('đã cài xong thì không cài thêm', install_runs == [])

# run_cli: thiếu bản cài thì khởi động cài ngầm, có rồi thì không.
install_requests = []
saved_start_install = Z.start_install
saved_run = Z.run


async def fake_run(argv, home, timeout=120):
    return 0, '{}', ''


Z.start_install = lambda: install_requests.append(1)
Z.run = fake_run
asyncio.run(Z.run_cli({'home': '/h'}, ['msg', 'send'], ['T', 'x']))
expect('đã cài xong: run_cli không khởi động cài', install_requests == [])

InstallSpot.renew()
asyncio.run(Z.run_cli({'home': '/h'}, ['msg', 'send'], ['T', 'x']))
expect(
    'chưa cài: run_cli khởi động cài ngầm (lượt này vẫn đi bằng npx)',
    install_requests == [1],
    install_requests,
)
Z.start_install = saved_start_install
Z.run = saved_run
Z.AUTO_INSTALL = False

# ---- 4. tiến trình con thật: HOME đúng, đọc hết đầu ra, quá giờ thì giết ----
session_home = tempfile.mkdtemp(prefix='naota-zcli-')
print_home = (
    'import os,sys;'
    "print(os.environ['HOME']);print(os.environ['USERPROFILE']);sys.stderr.write('loi')"
)
rc, out, err = asyncio.run(Z.run([sys.executable, '-c', print_home], session_home))
expect(
    'CANARY: tiến trình con thấy HOME và USERPROFILE là thư mục phiên (sai thì CLI bắt quét QR lại)',
    rc == 0 and out.split() == [session_home, session_home] and err == 'loi',
    (rc, out, err),
)
rc, out, err = asyncio.run(
    Z.run([sys.executable, '-c', 'import time;time.sleep(30)'], session_home, timeout=1)
)
expect(
    'quá giờ thì giết tiến trình, báo quá giờ, không treo',
    rc is None and out is None and '1 giây' in err,
    (rc, err),
)

# ---- 5. nhận biết "quá giờ" (tin có thể đã đi) và thư mục phiên ----
expect(
    'CANARY: câu quá giờ sau khi qua interpret vẫn được is_timeout nhận ra (bên gọi không gửi lại đường khác)',
    Z.is_timeout(Z.interpret(None, None, 'quá 40 ' + Z.TIMEOUT_MARK)[2]),
)
expect(
    'lỗi thường không bị coi là quá giờ',
    not Z.is_timeout('Thread not found') and not Z.is_timeout('') and not Z.is_timeout(None),
)
home_cases = [
    ({'env': {'HOME': '/h/a'}}, '/h/a'),
    ({'env': {'USERPROFILE': 'C:/u'}}, 'C:/u'),
    ({'env': {}}, ''),
    ({}, ''),
    (None, ''),
]
expect(
    'home_of đọc HOME, rồi tới USERPROFILE, không có thì chuỗi rỗng',
    all(Z.home_of(conn) == want for conn, want in home_cases),
)
ok, data, err = asyncio.run(Z.run_cli({'home': ''}, ['msg', 'send'], ['T1', 'hi']))
expect('thiếu thư mục phiên thì không chạy và nêu lý do', ok is False and 'thư mục phiên' in err)

# ---- 4b. chọn tài khoản: có nhiều thì phải hỏi ----
SINGLE = [{'id': 'c1', 'label': 'Zalo chính', 'home': '/h/a'}]
PAIR = SINGLE + [{'id': 'c2', 'label': 'Zalo phụ', 'home': '/h/b'}]
expect('chỉ một tài khoản thì lấy luôn', Z.pick_connection(SINGLE, '')[0]['id'] == 'c1')
chosen, reason = Z.pick_connection(PAIR, '')
expect(
    'CANARY: hai tài khoản mà không chỉ rõ thì TỪ CHỐI và kể tên cả hai',
    chosen is None and 'Zalo chính' in reason and 'Zalo phụ' in reason,
)
expect(
    'có connection_id thì chọn đúng tài khoản đó',
    Z.pick_connection(PAIR, 'c2')[0]['home'] == '/h/b',
)
expect('connection_id không khớp thì báo lỗi', Z.pick_connection(PAIR, 'zz')[0] is None)
expect('chưa có kết nối nào thì báo lỗi', Z.pick_connection([], '')[0] is None)

# ---- 4c. điều kiện trước khi chạy ----
Z.connections = lambda: []
Z.shutil = fake_which({})
expect('thiếu Node thì nói rõ', 'nodejs.org' in (Z.check() or ''))
Z.shutil = types.SimpleNamespace(which=lambda name: POSIX_NPX)
expect('có Node mà chưa nối Zalo thì chỉ tới chỗ cần bấm', 'trang Kết nối' in (Z.check() or ''))
Z.connections = lambda: SINGLE
expect('đủ điều kiện thì trả None', Z.check() is None)

LONG_DASH = chr(0x2014)
expect(
    'file này không có dấu gạch dài',
    LONG_DASH not in open(__file__, encoding='utf-8').read()
    and LONG_DASH not in (SERVER / 'zalo_cli.py').read_text(encoding='utf-8'),
)

if failures:
    print('\nFAIL - test_zalo_cli: ' + str(len(failures)) + ' lỗi: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_zalo_cli: tất cả pass')
