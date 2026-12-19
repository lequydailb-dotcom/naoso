"""Fresh install on Windows: finding the CLIs must not rely on PATH alone. Run by hand or in CI:

    python tests/run.py cai_windows

Three symptoms came in from people who asked Claude to install Naota on a new Windows machine, all
with one root:

  1. Install done, open localhost:7777, sign in, and it says "missing CLI".
  2. After Claude fixes that, chat works, but installing Antigravity CLI afterwards makes Claude
     Code show up as "not installed" again and demand a full reinstall.
  3. Sometimes it also complains that claude-agent-sdk is missing.

The root:
  - Naota looked for binaries on PATH plus a folder list made ENTIRELY of Unix/mac paths
    (/opt/homebrew, ~/.npm-global...). On Windows that list is useless.
  - Windows keeps PATH in the registry and every installer writes to it. `setx` TRUNCATES PATH at
    1024 characters, so another installer (Antigravity, exactly) can wipe `%APPDATA%\\npm` out of
    PATH, and a CLI still sitting on disk becomes "not installed".
  - The server process keeps the PATH it STARTED with, so a CLI installed later stays invisible.
  - setup.bat ignored the exit code of `pip install`, so a broken pip ran on and the user only met
    "missing SDK" on the sign-in screen.

Covered: binary lookup (remembering where it was found, Windows folders, env overrides), a
missing-CLI message that lists everything to do, and the three installers (install.ps1, setup.bat,
install.sh) installing all FOUR CLIs.

NO network.
NO em dash character.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import stat
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-caiwin-')

import claude_cli as cc  # noqa: E402

failed = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed.append(label)


def fresh_dir(prefix):
    return Path(tempfile.mkdtemp(prefix=prefix))


def fake_binary(folder: Path, name: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    exe = folder / name
    exe.write_text('#!/bin/sh\necho gia\n', encoding='utf-8')
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return exe


def read(base, *parts):
    return base.joinpath(*parts).read_text(encoding='utf-8')


def forget_memory():
    """Make the module reload its remembered paths from disk, as a new process would."""
    cc._BIN_NHO['data'] = None


# ---- 1. REMEMBERING where a binary was: a truncated PATH still finds what is on disk ----
original_path = os.environ.get('PATH', '')
bin_dir = fresh_dir('naota-fakebin-')
fake = fake_binary(bin_dir, 'naotafakecli')
os.environ['PATH'] = str(bin_dir)
check('tìm được binary trên PATH', cc.tim_binary('naotafakecli') == str(fake))

# The Antigravity case: another installer overwrote or truncated PATH, the binary is still there.
os.environ['PATH'] = str(fresh_dir('naota-empty-'))
forget_memory()
check('PATH bị cắt cụt vẫn dùng lại được chỗ đã nhớ', cc.tim_binary('naotafakecli') == str(fake))
memory_file = Path(os.environ['NAOTA_STATE_DIR']) / 'bin_paths.json'
check('bản nhớ ghi xuống file trong STATE_DIR', memory_file.exists())

# A REAL uninstall must read as not installed: the memory must not turn into a lie.
fake.unlink()
forget_memory()
check('gỡ CLI thật thì trả None, không giữ đường dẫn chết', cc.tim_binary('naotafakecli') is None)
os.environ['PATH'] = original_path

# ---- 2. Windows install folders ----
WIN_DIRS = cc._THU_MUC_BIN_WINDOWS


def listed(*needles):
    return any(all(n in entry for n in needles) for entry in WIN_DIRS)


check(
    'danh sách thư mục Windows có npm global, nvm, volta, scoop',
    all(listed(word) for word in ('npm', 'NVM', 'Volta', 'scoop')),
)
check('có cả %LOCALAPPDATA%\\npm, không chỉ %APPDATA%\\npm', listed('LOCALAPPDATA', 'npm'))
# Expanding variables: an unset variable drops the entry instead of leaving a string with % in it.
appdata = tempfile.mkdtemp(prefix='naota-appdata-')
os.environ['APPDATA'] = appdata
Path(appdata, 'npm').mkdir(exist_ok=True)
os.environ.pop('NVM_SYMLINK', None)
expanded = cc._thu_muc_bin_windows()
check(
    'bung được %APPDATA%\\npm khi thư mục tồn tại',
    any(appdata in d and d.endswith('npm') for d in expanded),
)
check(
    'biến môi trường không có thì bỏ, không trả chuỗi còn dấu %',
    all('%' not in d for d in expanded),
)

# ---- 3. an env override for all four CLIs (`claude` used to be the one without) ----
claude_stub = fake_binary(fresh_dir('naota-cl-'), 'claude-gia')
os.environ['NAOTA_CLAUDE_BIN'] = str(claude_stub)
check('NAOTA_CLAUDE_BIN chỉ thẳng được đường dẫn lạ', cc.find_claude_cli() == str(claude_stub))
del os.environ['NAOTA_CLAUDE_BIN']
claude_src = read(SERVER, 'claude_cli.py')
overrides = {
    'NAOTA_CLAUDE_BIN': claude_src,
    'NAOTA_CODEX_BIN': claude_src,
    'NAOTA_AGY_BIN': read(SERVER, 'antigravity_cli.py'),
    'NAOTA_GROK_BIN': read(SERVER, 'grok_cli.py'),
}
check(
    'cả bốn CLI đều có cửa thoát bằng biến môi trường',
    all(var in text for var, text in overrides.items()),
)

# ---- 4. the missing-CLI message has to say ALL three things ----
message = cc.cau_thieu_cli('claude', 'Claude')
check('câu báo có lệnh cài cụ thể', 'npm install -g @anthropic-ai/claude-code' in message)
check(
    'câu báo nhắc KHỞI ĐỘNG LẠI NAOTA (tiến trình giữ PATH cũ)',
    'KHỞI ĐỘNG LẠI NAOTA' in message,
)
check(
    'câu báo giữ nguyên cụm cũ để người quen vẫn nhận ra',
    message.startswith('Claude CLI chưa cài'),
)
INSTALL_HINTS = {
    'codex': 'npm install -g @openai/codex',
    'agy': 'antigravity.google/cli/install',
    'grok': 'x.ai/cli/install',
}
for tool, hint in INSTALL_HINTS.items():
    check(f'câu báo của {tool} có lệnh cài', hint in cc.cau_thieu_cli(tool))
check(
    'the missing-CLI line names the packaged-app (Claude Desktop) trap on Windows',
    os.name != 'nt' or 'Claude Desktop' in message,
)

# npm launched from a terminal inside a packaged (MSIX) app such as Claude Desktop installs under
# %LOCALAPPDATA%\Packages\<app>\LocalCache\Roaming\npm, which a Naota started outside the app
# cannot see.
real_is_windows = cc._is_windows
real_localappdata = os.environ.get('LOCALAPPDATA')
try:
    cc._is_windows = lambda: True
    local = fresh_dir('naota-localappdata-')
    os.environ['LOCALAPPDATA'] = str(local)
    check('no packaged copy: nothing found', cc.packaged_app_claude() is None)
    package_npm = local.joinpath('Packages', 'Claude_test', 'LocalCache', 'Roaming', 'npm')
    exe_dir = package_npm.joinpath('node_modules', '@anthropic-ai', 'claude-code', 'bin')
    exe_dir.mkdir(parents=True)
    exe = exe_dir / 'claude.exe'
    exe.write_bytes(b'x' * 100)
    check(
        "npm's tiny placeholder exe in a packaged app is not taken",
        cc.packaged_app_claude() is None,
    )
    with open(exe, 'r+b') as handle:
        handle.truncate(cc._NATIVE_EXE_MIN_BYTES)
    check(
        "a real Claude Code in a packaged app's private AppData is found",
        cc.packaged_app_claude() == str(exe),
    )
    check(
        'the lookup falls back to it last, after PATH and the remembered path',
        "_binary_da_nho('claude') or packaged_app_claude()" in claude_src,
    )
    cc._is_windows = lambda: False
    check('never looked for outside Windows', cc.packaged_app_claude() is None)
finally:
    cc._is_windows = real_is_windows
    if real_localappdata is not None:
        os.environ['LOCALAPPDATA'] = real_localappdata
    else:
        os.environ.pop('LOCALAPPDATA', None)
bare_phrases = [('"Claude CLI chưa cài"', claude_src), ("'Claude CLI chưa cài'", claude_src)]
bare_phrases.append(('"Claude CLI chưa cài"', read(SERVER, 'main.py')))
check(
    "không còn chỗ nào trả câu trần 'Claude CLI chưa cài'",
    not any(phrase in text for phrase, text in bare_phrases),
)

# ---- 5. each of the three installers sets up all FOUR CLIs in one go ----
ps1 = read(ROOT, 'install.ps1')
bat = read(ROOT, 'setup.bat')
sh = read(ROOT, 'install.sh')


def has_all(text, *needles):
    return all(n in text for n in needles)


check('có install.ps1 (đường một lệnh cho Windows)', ps1.strip() != '')
for package in (
    '@anthropic-ai/claude-code',
    '@openai/codex',
    'antigravity.google/cli/install.ps1',
    'x.ai/cli/install.ps1',
):
    check(f'install.ps1 cài {package}', package in ps1)
check(
    "install.ps1 KIỂM mã lỗi của pip (gốc lỗi 'thiếu claude-agent-sdk')",
    has_all(ps1, 'pip install -r requirements.txt', '$LASTEXITCODE -ne 0'),
)
check(
    'install.ps1 đọc lại PATH từ registry sau khi cài (kẻo tổng kết báo sai)',
    has_all(ps1, 'Refresh-Path', 'GetEnvironmentVariable'),
)
check(
    'install.ps1 không hỏi gì giữa đường (agent chạy được không cần người bấm)',
    'Read-Host' not in ps1 and 'pause' not in ps1.lower(),
)
check(
    'install.ps1 viết bằng ASCII (PowerShell đọc file không BOM bằng ANSI codepage)',
    ps1.isascii(),
)

check(
    'setup.bat kiểm mã lỗi pip rồi dừng hẳn',
    has_all(bat, 'pip install -r requirements.txt -q', 'thieu claude-agent-sdk'),
)
check(
    'setup.bat cài thêm agy và grok',
    has_all(bat, ':cai_script', 'antigravity.google/cli/install.ps1', 'x.ai/cli/install.ps1'),
)
check('setup.bat trỏ sang install.ps1 cho đường một lệnh', 'install.ps1' in bat)
check('setup.bat vẫn chỉ dùng ASCII', bat.isascii())

check(
    'install.sh cài agy và grok',
    has_all(sh, 'antigravity.google/cli/install.sh', 'x.ai/cli/install.sh', 'cai_cli_script'),
)

# The default STATE_DIR IS the server/ folder, so .gitignore has to cover the memory file.
# Otherwise every app run dirties the tree by one file and `git add -A` commits someone else's
# machine paths (test_ignore_files.py watches for that kind of litter).
import subprocess  # noqa: E402

ignored = subprocess.run(
    ['git', 'check-ignore', 'server/bin_paths.json'], cwd=ROOT, capture_output=True, text=True
)
check('bản nhớ bị .gitignore che (STATE_DIR mặc định là server/)', ignored.returncode == 0)

readme_vi = read(ROOT, 'docs', 'i18n', 'vi', 'README.md')
readme_en = read(ROOT, 'README.en.md')
check('README nói một lệnh cài hết cho Windows', 'install.ps1' in readme_vi)
check(
    'README nhắc phải khởi động lại Naota khi cài thêm CLI',
    'khởi động lại naota' in readme_vi.lower(),
)
check('README không còn mời Gemini CLI (đã gỡ)', 'Gemini CLI' not in readme_vi)
# The root README is English, so the same three points must hold there too.
check('README (en) nói một lệnh cài hết cho Windows', 'install.ps1' in readme_en)
check(
    'README (en) nhắc phải khởi động lại Naota khi cài thêm CLI',
    'restart naota' in readme_en.lower(),
)
check('README (en) không mời Gemini CLI', 'Gemini CLI' not in readme_en)

if failed:
    print(f'\nFAIL {len(failed)} muc: ' + ', '.join(failed))
    sys.exit(1)
print('\nOK - test_cai_windows: tat ca pass')
