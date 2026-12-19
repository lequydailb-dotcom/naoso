"""Background jobs on the ChatGPT engine must be able to read and write files inside Docker.

    python tests/run.py codex_sandbox_docker      (no network, codex is never launched)

Seen on Telegram: the loop "[CK] Tin Tức Mỗi Sáng" ran on ChatGPT, every file read or write
came back as `bwrap: Failed to make / slave: Permission denied`, and the report that arrived
was a long piece of the model describing its own confusion.

The cause sits outside Naota. Codex wraps each of its file commands in bubblewrap, which has
to create a user namespace and change the propagation of `/`. The Naota container runs as a
normal user without CAP_SYS_ADMIN, and Ubuntu 24.04 also blocks unprivileged user namespaces
through AppArmor. So in Docker neither Codex sandbox level, `read-only` (mode suggest) nor
`workspace-write` (mode auto), can ever start. Loops made from chat default to suggest, so
every ChatGPT background job in Docker went quiet in exactly this way. The Claude engine is
fine, because Naota gates each tool through the SDK itself and needs no bubblewrap.

The chosen fix: the Docker image turns Codex's own sandbox off and lets the container be the
fence. Pinned here:
  1. the `NAOTA_CODEX_SANDBOX` flag changes the map from permission level to Codex sandbox;
  2. the Docker image really sets that flag, otherwise the fix exists only on paper;
  3. Naota spots the bwrap trace and puts an explanation into the report itself, so the owner
     does not have to read the model narrating its troubles;
  4. install.sh probes the sandbox on a native install and writes the flag only when needed.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from _paths import ROOT, SERVER  # noqa: E402,F401

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-codexsb-'))
# The test sets this flag itself; a value from the machine must not leak in.
os.environ.pop('NAOTA_CODEX_SANDBOX', None)

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import aux_engine  # noqa: E402
import claude_cli  # noqa: E402

bad = []
EM_DASH = '\u2014'
FLAG = 'NAOTA_CODEX_SANDBOX'
FENCED = {'suggest': 'read-only', 'auto': 'workspace-write', 'full': None}
OPEN = dict.fromkeys(FENCED)


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        bad.append(label)


def set_flag(value):
    if value is None:
        os.environ.pop(FLAG, None)
    else:
        os.environ[FLAG] = value


def sandbox_map():
    return {level: claude_cli.codex_sandbox_cho_mode(level) for level in FENCED}


# Part 1: permission level to Codex sandbox flag.
check('chưa đặt cờ thì rào vẫn theo mức quyền như cũ', sandbox_map() == FENCED)

for word in ('off', 'OFF', '0', 'false', 'none'):
    set_flag(word)
    check(f'{FLAG}={word!r} thì mức nào cũng không có rào', sandbox_map() == OPEN)

set_flag('auto')
check(f'{FLAG}=auto thì rào trở lại như trước', sandbox_map() == FENCED)
set_flag('linh tinh')
check(
    'giá trị không hiểu được thì giữ mặc định, không lỗi', sandbox_map()['suggest'] == 'read-only'
)
set_flag(None)

unknown_levels = [claude_cli.codex_sandbox_cho_mode(x) for x in ('mức-chưa-có', '')]
check('mức không có trong bản đồ thì không rào, không lỗi', unknown_levels == [None, None])


# Part 2: aux_engine must go through that function rather than a hard-coded dict.
class LoopTurn:
    cwd = None
    tag = 'loop'
    system_prompt = None
    naota_vault = None
    naota_mode = 'suggest'


def codex_for_suggest_loop():
    return aux_engine._build_codex({'model': 'gpt-5.5'}, LoopTurn(), 'suggest', 'loop')


set_flag('off')
unfenced = codex_for_suggest_loop()
check('loop suggest khi cờ off thì CodexCLI không có sandbox', unfenced.sandbox is None)
argv = unfenced._build_args()
check(
    'argv bỏ --sandbox và đi đường bypass',
    '--sandbox' not in argv and '--dangerously-bypass-approvals-and-sandbox' in argv,
)
set_flag('auto')
fenced = codex_for_suggest_loop()
check('cờ auto thì loop suggest vẫn read-only', fenced.sandbox == 'read-only')
argv = fenced._build_args()
check(
    'argv mang --sandbox read-only và không hỏi duyệt',
    all(part in argv for part in ('--sandbox', 'read-only', 'never')),
)
set_flag(None)


# Part 3: the image itself must switch the sandbox off.
dockerfile = (ROOT / 'Dockerfile').read_text(encoding='utf-8')
check('Dockerfile có ENV NAOTA_CODEX_SANDBOX=off', 'ENV NAOTA_CODEX_SANDBOX=off' in dockerfile)
check(
    'Dockerfile giải thích lý do (bubblewrap không chạy được trong container)',
    all(word in dockerfile for word in ('bubblewrap', 'CAP_SYS_ADMIN')),
)
check(
    'Dockerfile ghi rõ cái giá phải trả khi bỏ rào',
    all(word in dockerfile for word in ('suggest', 'MCP Hub')),
)
# A comment wedged between backslash-continued ENV lines works or not depending on the builder
# version, and a broken Dockerfile stops the VPS from updating, so the comment must sit outside.
env_block = dockerfile[
    dockerfile.index('ENV NAOTA_HOST') : dockerfile.index('ENV NAOTA_CODEX_SANDBOX')
]
continued = env_block[: env_block.rindex('\\') + 1] if '\\' in env_block else ''
comment_rows = [row for row in continued.split('\n') if row.strip().startswith('#')]
check('khối ENV nối dòng không bị chen chú thích', comment_rows == [])


# Part 4: recognise the bwrap trace and explain it in plain words.
trace = (
    '{"type":"item.completed","item":{"type":"command_execution","aggregated_output":'
    '"bwrap: Failed to make / slave: Permission denied\\n"}}'
)
healthy = '{"item":{"type":"command_execution","aggregated_output":"đã ghi xong báo cáo"}}'
spotter = claude_cli._SANDBOX_HONG
check('bắt được dấu bwrap trong dòng thô Codex in ra', spotter.search(trace) is not None)
check('lượt chạy bình thường không bị bắt nhầm', spotter.search(healthy) is None)

note_vi = claude_cli._NOTE_SANDBOX_HONG
note_en = claude_cli._NOTE_SANDBOX_HONG_EN
check(
    'lời giải thích chỉ ra đúng nguyên nhân, không đổ cho lượt chạy',
    'container' in note_vi and 'không phải lỗi của lượt chạy' in note_vi,
)
check(
    'lời giải thích chỉ đưa hai cách gỡ có thật',
    'NAOTA_CODEX_SANDBOX=off' in note_vi and 'Claude' in note_vi,
)
check('lời giải thích không có em dash (luật CLAUDE.md)', EM_DASH not in note_vi)

cli_source = (SERVER / 'claude_cli.py').read_text(encoding='utf-8')
after_completed = cli_source.split('turn.completed')[1][:600]
check('lời giải thích được gắn vào bản báo cáo cuối lượt', '_NOTE_SANDBOX_HONG' in after_completed)
aux_source = (SERVER / 'aux_engine.py').read_text(encoding='utf-8')
check(
    'aux_engine dùng hàm chung, không có dict cứng riêng', 'codex_sandbox_cho_mode(' in aux_source
)

check(
    'lời giải thích chỉ chỗ ghi cờ (.env) và nhắc khởi động lại',
    '.env' in note_vi and 'khởi động lại' in note_vi and '.env' in note_en and 'restart' in note_en,
)
check(
    'lời giải thích nhắc cả máy cài thẳng Ubuntu 24.04, không riêng container',
    all('Ubuntu 24.04' in note for note in (note_vi, note_en)),
)
check(
    'lời giải thích nói rõ cái giá khi bỏ rào',
    all('MCP Hub' in note for note in (note_vi, note_en)),
)
check('bản tiếng Anh không có em dash', EM_DASH not in note_en)


# Part 5: install.sh probes Codex's sandbox on a native install.
# A native Ubuntu 24.04 install hit the same bwrap failure as Docker while the docs still said
# "outside Docker, keep auto". install.sh now asks Codex and writes the flag only when the
# sandbox really fails. The real shell function runs against a fake `codex` below.
installer = (ROOT / 'install.sh').read_text(encoding='utf-8')
check(
    'install.sh định nghĩa bước dò rào Codex và có gọi nó',
    'codex_sandbox_probe() {' in installer and '\ncodex_sandbox_probe\n' in installer,
)
fn_start = installer.index('codex_sandbox_probe() {')
probe_fn = installer[fn_start : installer.index('\n}\n', fn_start) + 3]
# Naota's install.sh runs as the installing account (no as_user), so the probe calls codex directly.
check(
    'bước dò hỏi thẳng Codex, có giới hạn thời gian', 'timeout 60 codex sandbox -- true' in probe_fn
)
owner_marker = 'NAOTA_CODEX_SANDBOX[[:space:]]*='
owner_line = probe_fn.split(owner_marker)[1].split('\n')[0] if owner_marker in probe_fn else ''
check(
    'bước dò không đè giá trị chủ máy đã đặt', owner_marker in probe_fn and 'return 0' in owner_line
)
check(
    'bước dò chạy sau khi đã có .env',
    installer.index('cp env.example .env') < installer.index('\ncodex_sandbox_probe\n'),
)

PRELUDE = (
    'set -euo pipefail\nok(){ echo "OK $*"; }\nwarn(){ echo "WARN $*"; }\nas_user(){ "$@"; }\n'
)


def run_probe(fake_codex, env_text):
    """Run the probe with a stub `codex` on PATH; returns (exit code, output, .env after)."""
    with tempfile.TemporaryDirectory(prefix='naota-probe-') as tmp:
        home = Path(tmp)
        bin_dir = home / 'bin'
        bin_dir.mkdir()
        stub = bin_dir / 'codex'
        stub.write_text(f'#!/bin/sh\n{fake_codex}\n', encoding='utf-8')
        stub.chmod(0o755)
        dotenv = home / '.env'
        dotenv.write_text(env_text, encoding='utf-8')
        path = f'{bin_dir}:{os.environ.get("PATH", "")}'
        done = subprocess.run(
            ['bash', '-c', PRELUDE + probe_fn + 'codex_sandbox_probe\n'],
            cwd=home,
            env={**os.environ, 'PATH': path},
            capture_output=True,
            text=True,
            timeout=60,
        )
        return done.returncode, done.stdout + done.stderr, dotenv.read_text(encoding='utf-8')


can_run_shell = (
    sys.platform.startswith('linux') and shutil.which('bash') and shutil.which('timeout')
)
if can_run_shell:
    no_namespace = "echo 'bwrap: No permissions to create a new namespace' >&2; exit 1"
    host_line = 'NAOTA_HOST=127.0.0.1\n'

    code, output, dotenv = run_probe(no_namespace, host_line)
    check(
        'rào hỏng thì ghi NAOTA_CODEX_SANDBOX=off vào .env và báo cái giá',
        code == 0 and '\nNAOTA_CODEX_SANDBOX=off\n' in dotenv and 'Trade-off' in output,
    )
    check('rào hỏng vẫn giữ các dòng cũ của .env', dotenv.startswith(host_line))

    code, output, dotenv = run_probe('exit 0', host_line)
    check('rào chạy tốt thì .env không đổi', code == 0 and FLAG not in dotenv)

    code, output, dotenv = run_probe(no_namespace, 'NAOTA_CODEX_SANDBOX=auto\n')
    check(
        'chủ máy đã đặt giá trị thì giữ nguyên, dù rào hỏng',
        code == 0 and dotenv == 'NAOTA_CODEX_SANDBOX=auto\n',
    )

    code, output, dotenv = run_probe("echo 'network error' >&2; exit 1", '')
    check(
        'lỗi khác không phải bwrap thì không sửa .env, cài vẫn tiếp',
        code == 0 and FLAG not in dotenv,
    )
else:
    print('skip install.sh probe run (not Linux)')


if bad:
    raise SystemExit(f'\nFAIL - test_codex_sandbox_docker: {len(bad)} lỗi: {bad}')
print('\nOK - test_codex_sandbox_docker: tất cả pass')
