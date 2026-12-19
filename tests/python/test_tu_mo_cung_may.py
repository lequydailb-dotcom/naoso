"""Installing on Windows or macOS makes Naota start with the computer and open the browser.

    python tests/run.py tu_mo_cung_may

The owner wanted a default install on Windows or macOS to start with the machine and show itself
in the browser. Before this, autostart had to be switched on by hand (naota-autostart.bat
install, ./bin/naota-autostart.sh install, or the dashboard button), and even then it only ran
in the BACKGROUND, so after boot there was no sign of Naota. What is checked:
  1. Windows: start-naota.vbs has an /open mode that waits for /health a bounded number of times
     and opens an app window, or the default browser when neither Edge nor Chrome exists.
     Without /open it still runs hidden, which is how the Update button calls it (no new tab).
  2. Windows: the dashboard and naota-autostart.ps1 write ONE identical command, the older
     command without /open is not flagged as a stale path, and install.ps1 and setup.bat turn
     autostart on by default with a way to opt out.
  3. macOS: naota-autostart.sh also writes a run-once agent (no KeepAlive) that opens the
     browser, and install.sh uses it on Darwin instead of nohup. The script really runs against
     a fake launchctl and the plists are read back with plistlib.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-tumo-'))

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

failed_labels = []


def expect(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failed_labels.append(label)


def repo_text(relative):
    """A repo file as text with Windows line endings folded to \\n."""
    return (ROOT / relative).read_bytes().decode('utf-8').replace('\r\n', '\n')


def ascii_only(text):
    return all(ord(char) < 128 for char in text)


# Part 1: start-naota.vbs and its /open mode.
vbs = repo_text('start-naota.vbs')
server_start = vbs.find('server\\main.py')
open_branch = vbs.find('If LCase(WScript.Arguments(0)) = "/open" Then MoDashboard')
expect(
    'vbs: /open chỉ chạy SAU khi đã bật server',
    0 < server_start < open_branch,
    (server_start, open_branch),
)
expect(
    'vbs: chờ /health có giới hạn (60 lần, mỗi lần 1 giây)',
    'For i = 1 To 60' in vbs and '"/health"' in vbs,
)
expect('vbs: tôn trọng NAOTA_PORT', '%NAOTA_PORT%' in vbs)
expect(
    'vbs: mở dạng cửa sổ app như NAOTA.bat',
    all(piece in vbs for piece in ('--app=', 'msedge.exe', 'chrome.exe')),
)
expect('vbs: không có Edge/Chrome thì mở trình duyệt mặc định', 'sh.Run url, 1, False' in vbs)
expect(
    'vbs: phần mới chỉ dùng ASCII (wscript đọc file theo ANSI)',
    ascii_only(vbs[vbs.find("' 0.306.0") :]),
)
updater_py = (ROOT / 'server' / 'updater.py').read_text(encoding='utf-8')
expect(
    'nút Cập nhật vẫn gọi vbs KHÔNG /open (cập nhật không được bật thêm cửa sổ)',
    "str(ROOT / 'start-naota.vbs')]" in updater_py and '/open' not in updater_py,
)

# Part 2: Windows writes one command everywhere, and installing switches autostart on.
import main  # noqa: E402

autostart = main._autostart_command()
expect(
    'dashboard: lệnh có /open',
    autostart.startswith('wscript.exe //nologo ') and autostart.endswith('start-naota.vbs" /open'),
    autostart,
)
expect(
    'dashboard: lệnh cũ là đúng lệnh trước đây',
    main._autostart_legacy_command() + ' /open' == autostart,
)
main_py = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
expect(
    'lệnh cũ không bị báo đường dẫn cũ (vẫn chạy được, chỉ chưa mở trình duyệt)',
    'known = (expected, _autostart_legacy_command())' in main_py
    and 'command.strip() not in known' in main_py,
)
autostart_ps1 = repo_text('naota-autostart.ps1')
expect(
    'naota-autostart.ps1 ghi đúng chuỗi của dashboard',
    '$cmd = "wscript.exe //nologo `"$vbs`" /open"' in autostart_ps1
    and '$Name = "Naota"' in autostart_ps1,
)
expect(
    'naota-autostart.ps1 gỡ cờ chặn của Task Manager như nút trong dashboard',
    'StartupApproved' in autostart_ps1 and '-band 1' in autostart_ps1,
)
expect(
    'naota-autostart.ps1 dọn shortcut kiểu cũ (tránh hai bản giành cổng)',
    'Remove-Item $Lnk' in autostart_ps1,
)
expect('naota-autostart.ps1 chỉ dùng ASCII', ascii_only(autostart_ps1))
install_ps1 = repo_text('install.ps1')
expect(
    'install.ps1: bật tự khởi động mặc định, tắt bằng -NoAutostart',
    all(
        piece in install_ps1
        for piece in ('[switch]$NoAutostart', 'if (-not $NoAutostart)', 'naota-autostart.ps1')
    ),
)
expect(
    'install.ps1: cài xong mở luôn dashboard (/open)', '"//nologo `"$vbs`" /open"' in install_ps1
)
expect('install.ps1 vẫn ASCII', ascii_only(install_ps1))
setup_bat = repo_text('setup.bat')
expect(
    'setup.bat: bật tự khởi động, NAOTA_NO_AUTOSTART=1 để bỏ',
    'if not "%NAOTA_NO_AUTOSTART%"=="1"' in setup_bat
    and 'naota-autostart.ps1" install' in setup_bat,
)
expect(
    'setup.bat bật trước khi chạy server ở cửa sổ',
    setup_bat.find('naota-autostart.ps1') < setup_bat.find('python main.py'),
)

# Part 3: macOS, by running the real script in a sandbox HOME with a fake launchctl.
BASH = shutil.which('bash')
if BASH:
    sandbox = Path(tempfile.mkdtemp(prefix='tumo-mac-'))
    install_dir = sandbox / 'app'
    fake_bin = sandbox / 'fake'
    venv_python = install_dir / '.venv' / 'bin' / 'python'
    for folder in (install_dir / 'bin', venv_python.parent, fake_bin):
        folder.mkdir(parents=True)
    script = install_dir / 'bin' / 'naota-autostart.sh'
    shutil.copy(ROOT / 'bin' / 'naota-autostart.sh', script)
    venv_python.write_text('#!/bin/sh\n')
    venv_python.chmod(0o755)
    launchctl = fake_bin / 'launchctl'
    launchctl.write_text(f'#!/bin/sh\necho "$@" >> {sandbox}/lc.log\n')
    launchctl.chmod(0o755)

    def run_script(action, **extra_env):
        env = dict(
            os.environ,
            HOME=str(sandbox),
            PATH=f'{sandbox}/fake:' + os.environ.get('PATH', ''),
            **extra_env,
        )
        return subprocess.run(
            [BASH, str(script), action], env=env, capture_output=True, text=True, timeout=30
        )

    run_script('install', NAOTA_PORT='7790')
    agents_dir = sandbox / 'Library' / 'LaunchAgents'
    server_agent = plistlib.loads((agents_dir / 'com.naota.os.plist').read_bytes())
    opener_agent = plistlib.loads((agents_dir / 'com.naota.os.open.plist').read_bytes())
    expect(
        'mac: agent server giữ nhãn com.naota.os (updater/watchdog nhận diện)',
        server_agent['Label'] == 'com.naota.os' and server_agent['KeepAlive'] is True,
    )
    expect(
        'mac: agent mở trình duyệt chạy một lần mỗi lần đăng nhập, KHÔNG KeepAlive',
        opener_agent['Label'] == 'com.naota.os.open'
        and opener_agent.get('RunAtLoad') is True
        and 'KeepAlive' not in opener_agent,
    )
    opener_shell = opener_agent['ProgramArguments'][2]
    expect(
        'mac: chờ /health có giới hạn rồi mở đúng cổng',
        'seq 1 60' in opener_shell
        and 'http://127.0.0.1:7790/health && break' in opener_shell
        and opener_shell.endswith('open http://127.0.0.1:7790'),
        opener_shell,
    )
    parses = subprocess.run(['sh', '-n', '-c', opener_shell]).returncode == 0
    expect('mac: lệnh trong plist là shell hợp lệ', parses)
    launchctl_log = (sandbox / 'lc.log').read_text()
    expect(
        'mac: nạp cả hai agent (nạp agent mở là trình duyệt mở luôn sau khi cài)',
        f'load {agents_dir}/com.naota.os.plist' in launchctl_log
        and f'load {agents_dir}/com.naota.os.open.plist' in launchctl_log,
        launchctl_log,
    )
    run_script('install', NAOTA_AUTOSTART_OPEN='0')
    expect(
        'mac: NAOTA_AUTOSTART_OPEN=0 chỉ chạy nền',
        (agents_dir / 'com.naota.os.plist').exists()
        and not (agents_dir / 'com.naota.os.open.plist').exists(),
    )
    run_script('install')
    run_script('uninstall')
    expect('mac: uninstall gỡ cả hai', not list(agents_dir.glob('*.plist')))
else:
    print('skip mac script run (no bash)')

install_sh = repo_text('install.sh')
darwin_branch = install_sh.find('if [ "$(uname -s)" = "Darwin" ]')
systemd_branch = install_sh.find('command -v systemctl')
expect(
    'install.sh: macOS đi LaunchAgent trước nhánh systemd/nohup', 0 < darwin_branch < systemd_branch
)
expect(
    'install.sh: có cách bỏ (NAOTA_NO_AUTOSTART=1), bản thứ hai (NAOTA_NAME) không đè nhãn',
    '"${NAOTA_NO_AUTOSTART:-0}" != "1"' in install_sh and '[ -z "${NAOTA_NAME:-}" ]' in install_sh,
)

DASH_FREE_FILES = (
    'start-naota.vbs',
    'naota-autostart.ps1',
    'install.ps1',
    'setup.bat',
    'bin/naota-autostart.sh',
    'install.sh',
    'tests/python/test_tu_mo_cung_may.py',
)
for relative in DASH_FREE_FILES:
    text = repo_text(relative)
    expect('no em or en dash in ' + relative, chr(0x2014) not in text and chr(0x2013) not in text)

if failed_labels:
    print(f'\n{len(failed_labels)} FAIL')
    sys.exit(1)
print('\nPASS')
