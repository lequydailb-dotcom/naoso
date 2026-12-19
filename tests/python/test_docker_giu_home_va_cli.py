"""Giữ đăng nhập agy qua mỗi lần cập nhật image, và thẻ Models báo thật khi máy thiếu binary CLI.

Chạy: python tests/run.py docker_giu_home_va_cli   (không dùng mạng)

Test này sinh ra từ hai báo cáo:

1. "Cập nhật lần nào cũng mất đăng nhập Antigravity". Người dùng tự cài agy vào ~/.local/bin,
   phần đăng nhập nằm ở ~/.antigravity và ~/.config, nhưng HOME của container không thuộc volume
   nào (volume chỉ có /data, /brains, ~/.claude, ~/.codex). Cập nhật nghĩa là container mới với
   HOME trắng trơn, nên cả binary lẫn đăng nhập đều mất, lần nào cũng thế. Cách sửa: entrypoint
   nối các thư mục đó sang /data/home, một volume vốn đã có, người dùng không phải sửa compose.
2. "Máy cài mới không có codex, kết nối được mà không dùng được". Có hai lỗ: có lần image phát
   hành với bước cài codex kiểu thử-được-thì-thôi (lỗi bị `|| echo` nuốt mất), và thẻ Codex hiện
   "Đã kết nối" chỉ dựa vào OAuth token (Naota tự lo phần đó, không cần binary), nên thiếu binary
   thẻ vẫn xanh, tới lúc chat mới vỡ. Cách sửa: thiếu codex thì build phải đỏ, còn thẻ Models
   trả thêm cli_found để cảnh báo ngay trên thẻ.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import contextlib
import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

failures = []


def check(name, cond):
    print(f"{'ok  ' if cond else 'FAIL'} {name}")
    if not cond:
        failures.append(name)


ENTRYPOINT = ROOT / 'docker' / 'entrypoint.sh'
check('có docker/entrypoint.sh', ENTRYPOINT.is_file())
check('entrypoint có quyền thực thi (git giữ bit +x)', os.access(ENTRYPOINT, os.X_OK))

GROK_AUTH = '{"oauth": {"accessToken": "xai-cu"}}'
CLAUDE_JSON = '{"mcpServers": {"x": {}}}'
NPX_PACKAGE = Path('.npm', '_npx', 'abc123', 'node_modules', 'some-mcp', 'package.json')
UV_WHEEL = Path('.cache', 'uv', 'archive-v0', 'wheel')


def run_entrypoint(home, persist, cmd=('sh', '-c', 'echo DA_CHAY'), node_major=None):
    # Phần tự cài agy/grok bị tắt ở đây: test này chỉ canh việc giữ HOME và không được ra mạng.
    # Việc tự cài có test riêng dùng curl giả, ở test_docker_tu_cai_cli.py.
    env = {
        **os.environ,
        'HOME': str(home),
        'NAOTA_HOME_PERSIST': str(persist),
        'NAOTA_AUTO_INSTALL_CLIS': '0',
    }
    if node_major is not None:
        # A stand-in `node` first on PATH, so the test decides which Node major the "image" has.
        fake_bin = Path(home).parent / f'node-gia-{node_major}'
        fake_bin.mkdir(exist_ok=True)
        node = fake_bin / 'node'
        node.write_text(f'#!/bin/sh\necho {node_major}\n')
        node.chmod(0o755)
        env['PATH'] = os.pathsep.join((str(fake_bin), env.get('PATH', '')))
    argv = ['sh', str(ENTRYPOINT), *cmd]
    return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30)


def put(root, rel, text):
    """Write `text` at root/rel, creating parent folders on the way."""
    target = Path(root, rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)


def linked_into(path, volume):
    return path.is_symlink() and str(path.resolve()).startswith(str(volume.resolve()))


def started(result):
    return result.returncode == 0 and 'DA_CHAY' in result.stdout


def logins_survive_updates(base):
    home, persist = base / 'home', base / 'data' / 'home'
    # Tình huống thật: người dùng đã cài agy trong container đang chạy, từ trước khi có bản này,
    # đã đăng nhập Grok Build, và có cấu hình Claude Code cùng phiên Google Workspace MCP.
    put(home, '.local/bin/agy', '#!/bin/sh\necho agy\n')
    put(home, '.antigravity/auth.db', 'token-cu')
    put(home, '.local/bin/grok', '#!/bin/sh\necho grok\n')
    put(home, '.grok/auth.json', GROK_AUTH)
    put(home, '.claude.json', CLAUDE_JSON)
    put(home, '.google_workspace_mcp/token.json', 'gws-cu')

    check('entrypoint exec lệnh chính (server vẫn lên)', started(run_entrypoint(home, persist)))
    # `.gemini` có trong danh sách vì `agy` cất cấu hình MCP (chỗ Naota nối hub vào) ở
    # ~/.gemini/config/mcp_config.json, kèm token OAuth của MCP. Thiếu nó thì mỗi lần cập nhật là
    # mất hết các kết nối MCP người dùng tự thêm.
    # `.grok` có trong danh sách vì lỗi đã gặp: lên bản mới là grok bị đăng xuất. Cùng loại lỗi
    # với `agy`, chỉ khó nhận ra hơn: binary `grok` ở ~/.local/bin vẫn còn sau cập nhật, thẻ Models
    # vẫn báo đã cài CLI, nên nhìn như lỗi đăng nhập chứ không giống lỗi mất ổ đĩa.
    for name in ('.local', '.antigravity', '.config', '.gemini', '.grok', '.google_workspace_mcp'):
        check(f'CANARY: ~/{name} thành symlink vào volume', linked_into(home / name, persist))
    check(
        'agy đã cài trước đó được DỌN SANG volume, không mất',
        all(p.is_file() for p in (persist / '.local/bin/agy', home / '.local/bin/agy')),
    )
    check(
        'đăng nhập cũ đi theo',
        (persist / '.antigravity' / 'auth.db').read_text() == 'token-cu',
    )
    check(
        'đăng nhập Grok cũng được dọn sang volume',
        (persist / '.grok' / 'auth.json').read_text() == GROK_AUTH,
    )

    # Lần cập nhật sau: container mới, HOME trống, volume vẫn nguyên.
    fresh = base / 'home2'
    fresh.mkdir()
    result = run_entrypoint(fresh, persist)
    check(
        "CANARY: sau 'update' (HOME mới) agy + đăng nhập VẪN CÒN",
        result.returncode == 0
        and (fresh / '.local' / 'bin' / 'agy').is_file()
        and (fresh / '.antigravity' / 'auth.db').read_text() == 'token-cu',
    )
    check(
        'CANARY: và Grok KHÔNG bị logout sau update - đúng lỗi đã gặp',
        (fresh / '.grok' / 'auth.json').read_text() == GROK_AUTH,
    )
    check(
        'binary grok cũng còn (nó vốn đã còn - đó là lý do lỗi này khó thấy)',
        (fresh / '.local' / 'bin' / 'grok').is_file(),
    )
    claude_json = fresh / '.claude.json'
    check(
        '~/.claude.json sống qua update (link sang volume)',
        claude_json.is_symlink() and claude_json.read_text() == CLAUDE_JSON,
    )
    check(
        'phiên Google Workspace MCP sống qua update',
        (fresh / '.google_workspace_mcp' / 'token.json').read_text() == 'gws-cu',
    )

    # Thứ nằm trên volume là thứ phải sống qua cập nhật: một HOME mới có sẵn nội dung không được
    # ghi đè lên nó.
    crowded = base / 'home3'
    put(crowded, '.antigravity/auth.db', 'rong-moi-tinh')
    run_entrypoint(crowded, persist)
    check(
        'nội dung volume THẮNG nội dung home mới (không mất đăng nhập)',
        (persist / '.antigravity' / 'auth.db').read_text() == 'token-cu',
    )


def package_caches_survive_updates(base):
    # Since 2026-11-13 the packages npx and uvx fetched for MCP sources survive an update as well.
    # When they died with the container, every such source reinstalled itself straight after each
    # update, all at the same moment, and the VPS froze.
    first, volume = base / 'home5', base / 'data5' / 'home'
    put(first, NPX_PACKAGE, '{}')
    put(first, '.npm/_cacache/tarball', 'tgz')
    put(first, UV_WHEEL, 'whl')
    run_entrypoint(first, volume, node_major=22)
    for name in ('.npm', '.cache'):
        check(f'CANARY: ~/{name} becomes a link into the volume', linked_into(first / name, volume))
    marker = volume / '.npm' / '.naota-node-major'

    same_node = base / 'home6'
    same_node.mkdir()
    result = run_entrypoint(same_node, volume, node_major=22)
    check(
        "CANARY: after an 'update' (new HOME) the packages npx installed are still there",
        result.returncode == 0 and (same_node / NPX_PACKAGE).is_file(),
    )
    check('CANARY: and so is what uvx downloaded', (same_node / UV_WHEEL).read_text() == 'whl')
    check(
        'the Node major the packages were installed under is recorded',
        marker.read_text().strip() == '22',
    )

    new_node = base / 'home7'
    new_node.mkdir()
    result = run_entrypoint(new_node, volume, node_major=24)
    check(
        'an update to another Node major drops the installed packages (built for the old one)',
        result.returncode == 0 and not (volume / '.npm' / '_npx').exists(),
    )
    check(
        'but keeps the download cache, so the reinstall needs little network',
        (volume / '.npm' / '_cacache' / 'tarball').read_text() == 'tgz',
    )
    check('and records the new major', marker.read_text().strip() == '24')


def broken_volume_still_starts(base):
    # /data hỏng (không tạo được thư mục con): bỏ qua việc nối, nhưng server VẪN phải chạy lên.
    blocker = base / 'chan.txt'
    blocker.write_text('file thường, không mkdir con được')
    home = base / 'home4'
    home.mkdir()
    check(
        'volume hỏng thì server vẫn lên (nhịn lỗi, không crash)',
        started(run_entrypoint(home, blocker / 'sub')),
    )


if os.name == 'nt':
    print('ok   (bỏ qua phần chạy entrypoint - script POSIX, image là Linux)')
else:
    with TemporaryDirectory() as scratch:
        for scenario in (
            logins_survive_updates,
            package_caches_survive_updates,
            broken_volume_still_starts,
        ):
            scenario(Path(scratch))

# Dockerfile: codex không còn được cài kiểu "thử thôi", và entrypoint đã được nối vào.
dockerfile = (ROOT / 'Dockerfile').read_text(encoding='utf-8')
df_lines = dockerfile.splitlines()
codex_install = next((row for row in df_lines if 'npm install -g @openai/codex' in row), '')
check(
    'CANARY: cài codex KHÔNG còn nuốt lỗi (thiếu codex là build đỏ, hết ship image què)',
    bool(codex_install) and '||' not in codex_install,
)
check('codex --version vẫn là cổng kiểm sau cài', 'codex --version' in dockerfile)
check('ENTRYPOINT chạy qua entrypoint.sh', '/app/docker/entrypoint.sh' in dockerfile)

# Máy build clone mã với umask 077 thì COPY giữ quyền chỉ root đọc được, `USER naota` không chạy
# nổi entrypoint.sh và container cứ khởi động lại mãi. Dòng chmod phải đứng SAU `COPY . .`, TRƯỚC
# compileall (để file .pyc cũng đọc được) và trước `USER naota`.
stripped = [row.strip() for row in df_lines]


def first_line(match):
    return next((n for n, row in enumerate(stripped) if match(row)), -1)


at_copy = first_line(lambda row: row == 'COPY . .')
at_chmod = first_line(lambda row: row.startswith('RUN chmod -R a+rX /app'))
at_compile = first_line(lambda row: row.startswith('RUN python -m compileall'))
at_user = first_line(lambda row: row == 'USER naota')
check(
    'CANARY: Dockerfile mở quyền đọc cho mã nguồn sau COPY (umask 077 không làm chết container)',
    at_chmod >= 0 and 'chmod 755 /app/docker/entrypoint.sh' in stripped[at_chmod],
)
check(
    'dòng chmod nằm sau COPY . ., trước compileall và trước USER naota',
    -1 < at_copy < at_chmod < at_compile < at_user,
)

# Các thư mục được giữ nằm trên đúng MỘT dòng `for` trong entrypoint, nên canh thẳng dòng đó.
# Thêm engine CLI mới mà quên dòng này là người dùng bị đăng xuất sau mỗi lần cập nhật, không
# một tiếng động, và vì trông y như lỗi đăng nhập nên người sửa đi sai hướng (đã xảy ra hai lần).
ep_lines = ENTRYPOINT.read_text(encoding='utf-8').splitlines()
for_line = next((row for row in ep_lines if row.startswith('for d in ')), '')
kept = for_line.replace(';', ' ').split()
for name in ('.local', '.antigravity', '.config', '.gemini', '.grok', '.npm', '.cache'):
    check(f'CANARY: entrypoint còn giữ {name} trong danh sách', name in kept)

# Trang Models phải nói thật khi máy thiếu binary.
main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'CANARY: thẻ Codex lộ cli_found (OAuth xanh không còn che được máy thiếu binary)',
    all(
        needle in main_src
        for needle in (
            '"cli_found": bool(binary_found)',
            'item.update(_install_hint(find_codex_cli(), ',
        )
    ),
)
check(
    'thẻ Claude Code cũng kiểm binary',
    'item.update(_install_hint(find_claude_cli(), ' in main_src,
)

console = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
WARN_PATTERNS = (r"""cliWarn\(['"]codex['"]\)""", r"""cliWarn\(['"]claude['"]\)""")
warns_for = [re.search(pattern, console) for pattern in WARN_PATTERNS]
check(
    'UI có cảnh báo thiếu CLI ngay trên thẻ provider',
    'cliWarn' in console and all(warns_for),
)
check(
    'cảnh báo chỉ nổ khi cli_found === false (thẻ không thuộc diện thì im)',
    'p.cli_found === false' in console,
)

if failures:
    print(f'\nFAIL {len(failures)} muc: ' + ', '.join(failures))
    raise SystemExit(1)
print('\nOK - test_docker_giu_home_va_cli: tat ca pass')
