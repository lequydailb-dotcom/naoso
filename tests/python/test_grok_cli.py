"""Engine thứ 11: Grok Build CLI (chạy trên gói SuperGrok / X Premium+).

    python tests/run.py grok_cli        (KHÔNG ra mạng, KHÔNG cần máy có grok)

Bốn chỗ driver CLI nào cũng dễ gãy, thêm hai chỗ chỉ engine này có:

1. **Đọc sự kiện.** `--output-format streaming-json` in NDJSON theo kiểu riêng (thought/tool_call/
   tool_call_update/text/usage/end). Hiểu sai một kiểu là rơi câu trả lời, đứt mạch hội thoại,
   hoặc lượt nào cũng báo đỏ chỉ vì một dòng log lặt vặt.
2. **Quyền.** Ba nấc quyền của Naota phải ra đúng cờ chặn. Nấc `suggest` mà không chặn được ghi
   file thì "chỉ đọc" chỉ còn là lời hứa viết trong prompt.
3. **Chưa đăng nhập.** Phải ra một câu người dùng làm theo được, không phải câu tiếng Anh gốc
   của xAI.
4. **Mỗi brain một chỗ.** MCP hub ghi vào `<brain>/.grok/config.toml`, để yên `~/.grok` của người
   dùng, và KHÔNG làm mất phần cấu hình họ đã viết trong file đó.
5. **Hỏi cờ trước khi truyền** (`co_co`): CLI này còn non và đổi cờ liên tục; truyền cờ nó chưa
   có là CLI thoát ngay với "unknown flag", hỏng cả lượt chat chỉ vì một tuỳ chọn phụ.
6. **Ghi TOML không làm hỏng file.** `tomllib` chỉ biết đọc, phần ghi là serializer tự viết, nên
   phải chứng minh nó đọc-ghi vòng tròn đúng, VÀ không ghi lên file nó đọc không nổi.

Test tự dựng một `grok` GIẢ bằng script Python, nên CI không có binary thật vẫn chạy được.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import glob
import json
import os
import re
import stat
import sys
import tempfile
import time
import tomllib
from collections import deque
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-groktest-')

import grok_cli  # noqa: E402
import main  # noqa: E402

failed = []


def expect(label, passed, detail=''):
    tail = '  [' + str(detail) + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failed.append(label)


HELP_TEXT = """Usage: grok [OPTIONS] [COMMAND]
  -p, --single <PROMPT>          Direct prompt
      --prompt-file <PATH>       Read prompt from file
  -m, --model <MODEL>            Model
  -r, --resume <ID>              Resume session
      --output-format <FORMAT>   plain | json | streaming-json
      --permission-mode <MODE>   bypassPermissions | defaultMode
      --allow <RULE>
      --deny <RULE>
      --max-turns <N>
      --no-auto-update
      --device-auth
"""
EXEC_BITS = stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH


def pretend_installed(text=HELP_TEXT, path='/fake/grok'):
    """Làm như máy CÓ `grok`, với `--help` đã nằm sẵn trong cache.

    Phải thay luôn `find_grok_cli`: `_help_text()` không thấy binary là trả về ngay, TRƯỚC khi
    xem cache, nên chỉ nhét cache thì `co_co()` vẫn ra False.
    """
    grok_cli.find_grok_cli = lambda: path
    grok_cli._HELP_CACHE.update(path=path, text=text, ts=float('inf'))


def forget_help():
    grok_cli._HELP_CACHE.update(path=None, text='', ts=0.0)


def make_executable(path: Path):
    path.chmod(path.stat().st_mode | EXEC_BITS)
    return str(path)


def scripted_cli(body: str, prefix='naota-grokq-'):
    """Một `grok` giả mà thân script do test viết."""
    path = Path(tempfile.mkdtemp(prefix=prefix)) / 'grok'
    path.write_text('#!/usr/bin/env python3\nimport sys, json\n' + body, encoding='utf-8')
    return make_executable(path)


def printing_cli(lines, code=0, stderr=''):
    """Một `grok` giả in đúng các dòng cho trước, ghi stderr rồi thoát với mã cho trước."""
    return scripted_cli(
        f'for l in {json.dumps(lines)}:\n'
        '    print(l, flush=True)\n'
        f'sys.stderr.write({stderr!r})\n'
        f'sys.exit({code})\n',
        prefix='naota-fakegrok-',
    )


def collect(cli_path, prompt, fresh_loop=False, timeout=None):
    engine = grok_cli.GrokCLI(cwd='/tmp')
    engine.cli_path = cli_path
    if timeout is not None:
        engine.timeout = timeout

    async def gather():
        return [ev async for ev in engine.query(prompt)]

    events = (
        asyncio.new_event_loop().run_until_complete(gather())
        if fresh_loop
        else asyncio.run(gather())
    )
    return events, engine


def of_type(events, kind):
    return [ev for ev in events if ev['type'] == kind]


def first_of(events, kind):
    return next((ev for ev in events if ev['type'] == kind), None)


def swap_env(name, value):
    """Đặt (hoặc gỡ khi value là None) một biến môi trường; trả về giá trị cũ."""
    old = os.environ.get(name)
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value
    return old


# ---------- 1. Hỏi cờ: không đọc được --help thì coi như không có ----------
forget_help()
real_find = grok_cli.find_grok_cli
grok_cli.find_grok_cli = lambda: None
expect(
    "CANARY: --help đọc không được thì co_co() ra False (thiếu cờ còn hơn dính 'unknown flag')",
    grok_cli.co_co('--output-format') is False,
)
pretend_installed()
expect('--help đọc được thì cờ có thật được nhận', grok_cli.co_co('--output-format') is True)
expect('còn cờ bịa ra thì KHÔNG', grok_cli.co_co('--khong-he-co') is False)


# ---------- 2. Ba nấc quyền của Naota thành cờ chặn của CLI ----------
def denied(mode):
    args = grok_cli.permission_cho_mode(mode)
    return {args[i + 1] for i, flag in enumerate(args) if flag == '--deny'}


expect(
    'suggest CHẶN ghi file (CLI tự cưỡng chế chỉ đọc, không dựa vào lời trong prompt)',
    {'Write(*)', 'Edit(*)'} <= denied('suggest'),
)
expect('suggest CHẶN chạy lệnh máy', 'Bash(*)' in denied('suggest'))
expect('auto được ghi file nhưng vẫn CHẶN lệnh máy', denied('auto') == {'Bash(*)'})
expect('full không bị chặn gì ở tầng CLI', denied('full') == set())
for odd in ('', None, 'FULL_QUYEN', 'bậy bạ', 'yolo'):
    expect(
        f'CANARY: nấc lạ ({odd!r}) rơi xuống mức CHẶT NHẤT chứ không thành toàn quyền',
        {'Write(*)', 'Edit(*)', 'Bash(*)'} <= denied(odd),
    )
expect('viết hoa vẫn hiểu', denied('Full') == set())
expect(
    'lúc nào cũng ghi rõ --permission-mode (chạy headless mà dừng chờ duyệt là treo tới hết giờ)',
    '--permission-mode' in grok_cli.permission_cho_mode('full'),
)

# ---------- 3. argv dựng ra phải khớp hợp đồng của CLI ----------
builder = grok_cli.GrokCLI(cwd='/tmp', model='grok-4.6')
builder.cli_path = '/fake/grok'
argv = builder._build_args(prompt_file='/tmp/p.txt', prompt_argv='dài' * 20000)


def value_after(args, flag):
    return args[args.index(flag) + 1] if flag in args else None


expect(
    'có --output-format streaming-json (thiếu nó thì không đọc nổi sự kiện nào)',
    value_after(argv, '--output-format') == 'streaming-json',
)
expect('model được truyền qua --model', value_after(argv, '--model') == 'grok-4.6')
expect(
    'CANARY: prompt đi bằng FILE, KHÔNG nhét vào argv (Windows cắt dòng lệnh ở 32767 ký tự)',
    '--prompt-file' in argv and not any(len(x) > 30000 for x in argv),
)
expect(
    'lượt đầu không tự đặt id mạch (Grok tự sinh UUIDv7, Naota chỉ có uuid4)',
    '--session-id' not in argv and '--resume' not in argv,
)
# Tắt tự cập nhật: Naota chạy `grok` headless trên VPS/container; nó tự tải bản mới giữa lượt là
# in thêm chữ vào stdout (làm hỏng dòng NDJSON đang đọc) hoặc ghi vào chỗ chỉ đọc.
expect(
    'có --no-auto-update (tự cập nhật chen giữa lượt là hỏng dòng NDJSON)',
    '--no-auto-update' in argv,
)
env = grok_cli._grok_env()
expect(
    'đồng thời đặt GROK_DISABLE_AUTOUPDATER - hai lớp đỡ cho nhau',
    env.get('GROK_DISABLE_AUTOUPDATER') == '1',
)
expect(
    'CANARY: môi trường vẫn THỪA HƯỞNG từ server (mất PATH là không tìm được binary nào)',
    bool(env.get('PATH')),
)
kept = swap_env('GROK_DISABLE_AUTOUPDATER', '0')
expect(
    'người dùng đã tự đặt giá trị khác thì GIỮ, không đè (setdefault chứ không gán)',
    grok_cli._grok_env().get('GROK_DISABLE_AUTOUPDATER') == '0',
)
swap_env('GROK_DISABLE_AUTOUPDATER', kept)

builder.session_id = '0195abcd-1111-7222-8333-444455556666'
resumed = builder._build_args(prompt_file='/tmp/p.txt')
expect('có mạch cũ thì --resume đúng id đó', value_after(resumed, '--resume') == builder.session_id)

# CLI đời cũ không có --prompt-file thì phải lùi về argv, không được gãy.
pretend_installed('Usage: grok\n  -p, --single <PROMPT>\n')
legacy = builder._build_args(prompt_file='/tmp/p.txt', prompt_argv='chào')
expect(
    'CLI không có --prompt-file thì lùi về -p, không truyền cờ nó không biết',
    '--prompt-file' not in legacy and legacy[-2:] == ['-p', 'chào'],
)
expect('cũng không truyền --output-format khi bản đó không có', '--output-format' not in legacy)
expect(
    'CANARY: bản cũ cũng KHÔNG nhận --no-auto-update (biến môi trường vẫn che được ca này, cờ thì không)',
    '--no-auto-update' not in legacy,
)
pretend_installed()

# ---------- 4. streaming-json dịch sang hợp đồng của Naota ----------
STREAM = [
    json.dumps({'type': 'thought', 'text': 'để tôi nghĩ đã'}),
    json.dumps(
        {'type': 'tool_call', 'id': 't1', 'name': 'naota_read_file', 'input': {'path': 'MEMORY.md'}}
    ),
    json.dumps({'type': 'tool_call_update', 'id': 't1', 'status': 'running'}),
    json.dumps(
        {'type': 'tool_call_update', 'id': 't1', 'status': 'completed', 'output': 'nội dung file'}
    ),
    json.dumps({'type': 'text', 'text': 'Chào '}),
    json.dumps({'type': 'text', 'text': 'bạn.'}),
    json.dumps({'type': 'usage', 'input': 1200, 'output': 45, 'cache_read': 900}),
    json.dumps({'type': 'end', 'stopReason': 'end_turn', 'metadata': {'sessionId': 'sess-42'}}),
]


def run_printing(lines, code=0, stderr='', prompt='xin chào'):
    return collect(printing_cli(lines, code, stderr), prompt, fresh_loop=True)


events, engine = run_printing(STREAM)
final = first_of(events, 'final')
expect(
    'các mảnh chữ được NỐI thành một câu trả lời',
    final is not None and final['content'] == 'Chào bạn.',
    final,
)
expect(
    'CANARY: `thought` KHÔNG chui vào câu trả lời (đó là lập luận nội bộ)',
    final is not None and 'nghĩ' not in final['content'],
    final,
)
expect(
    'tool_call thành tool_call có kèm tên công cụ',
    any(ev['type'] == 'tool_call' and ev.get('name') == 'naota_read_file' for ev in events),
)
expect(
    'CANARY: tool_call_update còn đang chạy KHÔNG thành tool_result (kẻo mỗi tool báo kết quả hai lần)',
    len(of_type(events, 'tool_result')) == 1,
    [ev['type'] for ev in events],
)
expect(
    'tool_call_update đã xong thành tool_result',
    any(ev['type'] == 'tool_result' and 'nội dung file' in ev.get('content', '') for ev in events),
)
expect(
    'usage thành số token vào/ra',
    any(ev['type'] == 'usage' and ev.get('input_tokens') == 1200 for ev in events),
)
expect('id mạch lấy từ `end` được giữ cho lượt sau resume', engine.session_id == 'sess-42')

# stderr có chữ mà thoát 0: đó là LOG, không phải lỗi.
events, _ = run_printing(STREAM, code=0, stderr='INFO thinking...\nDEBUG ok\n')
expect(
    'CANARY: thoát 0 kèm log ở stderr KHÔNG bị tính là lỗi (ai bật RUST_LOG là lượt nào cũng đỏ)',
    not of_type(events, 'error'),
    [ev['type'] for ev in events],
)
expect(
    'câu trả lời vẫn về đầy đủ',
    any(ev['type'] == 'final' and ev['content'] == 'Chào bạn.' for ev in events),
)

# Chưa đăng nhập: mã thoát khác 0 và không có dòng JSON nào.
events, _ = run_printing([], code=1, stderr='Error: not authenticated')
err = first_of(events, 'error')
expect(
    'chưa đăng nhập thì ra câu tiếng Việt làm theo được, không phải câu tiếng Anh gốc',
    err is not None and 'đăng nhập' in err['content'] and 'grok login' in err['content'],
    err,
)
expect('và KHÔNG tự bịa thêm câu trả lời rỗng', not of_type(events, 'final'))

# Chạy xong mà không ra gì thì phải nói ra, không im.
events, _ = run_printing([], code=0)
expect('chạy xong mà trống trơn thì nói thẳng, không im lặng', bool(of_type(events, 'error')))

# Dòng không phải JSON thì GIỮ làm chữ, không bỏ đi lặng lẽ.
events, _ = run_printing(['đây không phải json'], code=0)
expect(
    'CANARY: dòng không phải JSON được giữ làm chữ, không bị nuốt',
    any(ev['type'] == 'final' and 'không phải json' in ev['content'] for ev in events),
)

events, _ = run_printing(
    [json.dumps({'type': 'end', 'stopReason': 'error', 'message': 'model bận'})]
)
expect(
    'end có stopReason=error thành sự kiện error',
    any(ev['type'] == 'error' and 'model bận' in ev.get('content', '') for ev in events),
)

# CLI treo im (headless mà dừng hỏi duyệt) thì watchdog phải cắt, không treo mãi. Đây KHÔNG phải
# lo xa: `permission_cho_mode()` đóng chặt khi nghi ngờ, nên trên bản CLI không có
# `--permission-mode` nó không truyền cờ nào, và lúc ấy chỉ còn watchdog gỡ được.
hang_cli = Path(tempfile.mkdtemp(prefix='naota-grokhang-')) / 'grok'
hang_cli.write_text(
    '#!/usr/bin/env python3\nimport sys, time\n'
    "if '--help' in sys.argv:\n    print('  -p, --single')\n"
    'else:\n    time.sleep(60)\n',
    encoding='utf-8',
)
began = time.time()
events, _ = collect(make_executable(hang_cli), 'hi', fresh_loop=True, timeout=2)
took = time.time() - began
expect(
    'CANARY: CLI treo im bị watchdog cắt (thiếu nó lượt chat treo mãi)', took < 20, f'{took:.1f}s'
)
expect(
    'và nói rõ bị cắt do quá giờ, không im lặng',
    any('quá 2s' in str(ev.get('content', '')) for ev in events),
    events,
)
# File prompt tạm phải được dọn, kể cả khi lượt bị cắt ngang.
expect(
    'CANARY: file prompt tạm đã được dọn, thư mục tạm không đầy rác',
    glob.glob(os.path.join(tempfile.gettempdir(), 'naota-grok-*.txt')) == [],
)

# ---------- 4b. Trạng thái đăng nhập đọc từ file, không chạy tiến trình nào ----------
os.environ['GROK_HOME'] = tempfile.mkdtemp(prefix='naota-grokhome-')
os.environ.pop('XAI_API_KEY', None)
state = grok_cli.auth_status()
expect(
    'chưa đăng nhập thì nói rõ cần làm gì',
    state['connected'] is False and 'Đăng nhập' in state['error'],
    state,
)
os.environ['XAI_API_KEY'] = 'xai-abc'
expect(
    'có XAI_API_KEY thì tính là đã cấu hình (lối lùi cho CI)',
    grok_cli.auth_status()['method'] == 'xai-api-key',
)
os.environ.pop('XAI_API_KEY', None)
session_file = {'access_token': 'xai-oat-' + 't' * 32, 'email': 'ai@x.ai', 'plan': 'SuperGrok'}
Path(os.environ['GROK_HOME'], 'auth.json').write_text(json.dumps(session_file), encoding='utf-8')
state = grok_cli.auth_status()
expect(
    'có auth.json thì đọc được cả tài khoản lẫn gói',
    state['connected'] and state['account'] == 'ai@x.ai' and state['plan'] == 'SuperGrok',
    state,
)

# ---------- 5. MCP: mỗi brain một chỗ, cấu hình có sẵn KHÔNG bị phá ----------
brain = Path(tempfile.mkdtemp(prefix='naota-grokbrain-'))
hub = grok_cli.hub_entry(
    'http://127.0.0.1:8790/mcp',
    {'Authorization': 'Bearer tok', 'X-Naota-Mode': 'full', 'X-Naota-Vault': str(brain)},
)
expect(
    'CANARY: entry MCP dùng khoá `url`, KHÔNG phải `httpUrl` (Gemini) hay `serverUrl` (agy)',
    'url' in hub and 'httpUrl' not in hub and 'serverUrl' not in hub,
    hub,
)
config_path = grok_cli.ghi_mcp_settings(brain, hub)
expect(
    'file ghi nằm TRONG brain, không chạm ~/.grok của người dùng',
    config_path is not None
    and str(brain) in config_path
    and config_path.endswith('.grok/config.toml'),
    config_path,
)
mcp = grok_cli.trang_thai_mcp(brain)
expect(
    'đọc LẠI đúng file vừa ghi thì có entry naota',
    mcp['co_naota'] and mcp['url'] == 'http://127.0.0.1:8790/mcp' and mcp['so_header'] == 3,
    mcp,
)
try:
    expect(
        'file có hub token nên phải là chmod 600',
        (os.stat(config_path).st_mode & 0o077) == 0 or os.name == 'nt',
    )
except Exception:
    pass


def load_toml():
    with open(config_path, 'rb') as fh:
        return tomllib.load(fh)


# Người dùng đã tự thêm cấu hình riêng vào file: phải giữ nguyên.
user_part = '\n[models]\ndefault = "grok-4.6"\n\n[tools]\nbash_timeout = 60\nflag = true\ndomains = ["a.com", "b.com"]\n'
Path(config_path).write_text(
    Path(config_path).read_text(encoding='utf-8') + user_part, encoding='utf-8'
)
grok_cli.ghi_mcp_settings(brain, hub)
parsed = load_toml()
tools = parsed.get('tools', {})
expect(
    'CANARY: ghi lại hub KHÔNG làm mất cấu hình người dùng đã có',
    parsed.get('models', {}).get('default') == 'grok-4.6'
    and tools.get('bash_timeout') == 60
    and tools.get('flag') is True
    and tools.get('domains') == ['a.com', 'b.com'],
    parsed,
)
expect('và entry naota vẫn nằm đó', 'naota' in parsed.get('mcp_servers', {}))

grok_cli.ghi_mcp_settings(brain, None)  # tắt hub
parsed = load_toml()
expect(
    'tắt hub thì GỠ entry naota mà vẫn giữ phần còn lại',
    'naota' not in parsed.get('mcp_servers', {})
    and parsed.get('models', {}).get('default') == 'grok-4.6',
    parsed,
)

broken = '[mcp_servers.naota]\nurl = "quên đóng nháy\n'
Path(config_path).write_text(broken, encoding='utf-8')
wrote = grok_cli.ghi_mcp_settings(brain, hub)
expect(
    'CANARY: config.toml HỎNG thì KHÔNG ghi đè (thiếu tool còn hơn mất cấu hình)',
    wrote is None and Path(config_path).read_text(encoding='utf-8') == broken,
)
expect(
    'và trạng thái nói thật là chưa nối được, không xanh giả',
    grok_cli.trang_thai_mcp(brain)['co_naota'] is False,
)

# ---------- 6. Đăng nhập device code: lấy link và mã từ chữ CLI in ra ----------
grok_cli._LOGIN.update(url='', code='')
grok_cli._bat_url_code('Open https://x.ai/device and enter code ABCD-EFGH')
expect('lấy được link đăng nhập', grok_cli._LOGIN['url'] == 'https://x.ai/device')
expect('lấy được mã device code', grok_cli._LOGIN['code'] == 'ABCD-EFGH')
grok_cli._LOGIN.update(url='', code='')
grok_cli._bat_url_code('Visit https://accounts.x.ai/activate')
grok_cli._bat_url_code('Your code: WXYZ-1234')
expect(
    'link và mã nằm ở hai dòng khác nhau vẫn lấy đủ',
    grok_cli._LOGIN['url'] == 'https://accounts.x.ai/activate'
    and grok_cli._LOGIN['code'] == 'WXYZ-1234',
)

# ---------- 7. Đăng ký provider: thêm engine phải chạm đủ mọi chỗ, sót một chỗ là lỗi câm ----------
main_src = Path(SERVER, 'main.py').read_text(encoding='utf-8')
expect('có trong PROVIDER_DEFS', any(d['id'] == 'grok-cli' for d in main.PROVIDER_DEFS))
entry = next(d for d in main.PROVIDER_DEFS if d['id'] == 'grok-cli')
expect('kind=cli (đủ tư cách engine gói thuê bao có tool thật)', entry['kind'] == 'cli')
expect(
    'CANARY: default_models để TRỐNG - tên model xAI đổi liên tục, bảng chép tay sẽ sai mà không ai hay',
    entry['default_models'] == [],
)
expect(
    'có nhánh trong _api_stream (thiếu là bot/tóm tắt/đặt tiêu đề rơi về anthropic key trống)',
    'prov == "grok-cli"' in main_src and '_grok_sub_stream(' in main_src,
)
expect('có nhánh chat của dashboard', 'if t.prov == "grok-cli":' in main_src)
expect('có hàm riêng để gắn MCP hub', 'def _apply_grok_hub(' in main_src)
same_name = main_src.split('_SAME_NAME_ENGINES = (', 1)[1].split(')', 1)[0]
expect('có nhánh trong _set_main_model', '"grok-cli"' in same_name)
expect('có nhánh trong _provider_models_live', 'grok_cli.list_models' in main_src)

import config as cfgmod  # noqa: E402

expect('config mặc định có ô catalog cho nó', 'grok-cli' in (cfgmod._DEFAULT['model']['catalog']))

import sessions  # noqa: E402

expect(
    'CANARY: có cột mạch RIÊNG (dùng chung cột là đưa id của engine này cho engine khác resume)',
    sessions.SessionStore._MACH_NATIVE.get('grok-cli') == 'grok_session_id',
)
expect(
    'và có hàm ghi/xoá cột ấy',
    hasattr(sessions.SessionStore, 'set_grok_session_id')
    and hasattr(sessions.SessionStore, 'clear_grok_session_id'),
)

import connect_health  # noqa: E402

expect("đèn 'mất đăng nhập' biết engine mới", 'grok-cli' in connect_health._PROVIDER_ENGINE)

import usage_index  # noqa: E402

expect('báo cáo token có cột riêng', 'grok-cli' in usage_index._EVENT_GROK_CLI)

console_js = Path(ROOT, 'dashboard', 'console.js').read_text(encoding='utf-8')
expect(
    'trang Models có thẻ riêng',
    'p.id === "grok-cli"' in console_js or "p.id === 'grok-cli'" in console_js,
)
expect(
    'CANARY: thẻ CÓ nút Đăng nhập - engine CLI duy nhất đăng nhập được ngay trên VPS',
    'data-groklogin' in console_js and '/grok/login-start' in console_js,
)
expect(
    'thẻ có nút Kiểm tra lại và nút Ngắt',
    'data-grokcheck' in console_js and 'data-grokdisc' in console_js,
)

# ---------- 7b. ĐỌC TRẠNG THÁI ĐĂNG NHẬP - chỗ từng hỏng thật ----------
# Đã gặp: bấm Đăng nhập trên thẻ, mở link, accounts.x.ai báo "Device Authorized", vậy mà thẻ cứ
# quay "đang chờ bạn xác nhận" không đổi.
# Gốc rễ: `auth_status` ĐOÁN cấu trúc `auth.json` (đòi `access_token` hoặc `refresh_token` ở tầng
# trên cùng) dù xAI không công bố trường nào. Kế hoạch đã dặn phải đo trước, bước đó bị bỏ vì máy
# chưa có `grok`. Đoán lệch một tầng là Naota báo "chưa đăng nhập" mãi dù đăng nhập đã xong.
# Vì vậy nhóm này kiểm HÌNH DẠNG chứ không kiểm một cấu trúc: token lồng ở đâu cũng phải thấy.
home_before = os.environ.get('GROK_HOME')
find_before = grok_cli.find_grok_cli
grok_cli.find_grok_cli = lambda: '/gia/grok'  # bỏ qua bước kiểm "đã cài chưa"


def use_auth(content, name='auth.json'):
    home = tempfile.mkdtemp(prefix='naota-grokhome-')
    if content is not None:
        Path(home, name).write_text(json.dumps(content, ensure_ascii=False), encoding='utf-8')
    os.environ['GROK_HOME'] = home
    return home


# Bốn hình dạng: phẳng (bản cũ đã đỡ), lồng một tầng, khoá kiểu camelCase, khoá tên trơn `token`.
# Ba cái sau là ba kiểu bản cũ hỏng mà không báo gì.
for shape_label, shape in (
    ('phẳng như bản cũ vẫn đỡ được', {'access_token': 'a' * 40, 'email': 'q@x.ai'}),
    ('token LỒNG một tầng', {'oauth': {'accessToken': 'b' * 40}, 'user': {'email': 'q@x.ai'}}),
    ('chỉ có refresh token, viết camelCase', {'refreshToken': 'c' * 40}),
    ('khoá tên trống trơn là `token`', {'session': {'token': 'd' * 40}}),
):
    use_auth(shape)
    expect(
        f'thấy là đã đăng nhập: {shape_label}',
        grok_cli.auth_status().get('connected') is True,
        grok_cli.auth_status(),
    )

use_auth({'accessToken': 'e' * 40}, name='credentials.json')
expect(
    'CLI đổi tên file phiên vẫn nhận ra',
    grok_cli.auth_status().get('connected') is True,
    grok_cli.auth_status(),
)
expect(
    'lấy được email để hiện trên thẻ',
    (
        use_auth({'oauth': {'access_token': 'f' * 40}, 'user': {'email': 'q@x.ai'}})
        and grok_cli.auth_status().get('account')
    )
    == 'q@x.ai',
)

# Chiều ngược lại cũng quan trọng không kém: không được gật bừa.
use_auth({'token_type': 'Bearer', 'expires_in': 3600})
state = grok_cli.auth_status()
expect(
    'CANARY: `token_type: Bearer` KHÔNG tính là đã đăng nhập (gật bừa thì thẻ xanh mà chat lượt nào cũng đỏ)',
    state.get('connected') is False,
    state,
)
expect(
    "CANARY: câu lỗi phải NÓI là có file nhưng không đọc ra token - gộp với 'chưa từng đăng nhập' chính "
    'là cái từng bắt người dùng bấm Đăng nhập lại vô ích',
    'không nhận ra token' in (state.get('error') or ''),
    state.get('error'),
)
use_auth({'token': 'x'})
expect(
    'CANARY: chuỗi rác quá ngắn không phải token', grok_cli.auth_status().get('connected') is False
)
# Ngưỡng độ dài phải ĐỦ THẤP để không loại nhầm token thật. Loại nhầm là người dùng đăng nhập xong
# vẫn không vào được, đúng lỗi đang chữa, nên đừng nâng ngưỡng.
expect(
    'CANARY: ngưỡng độ dài token để THẤP, chỉ lọc rác chứ không đoán token dài bao nhiêu',
    grok_cli._TOKEN_DAI_TOI_THIEU <= 8,
    grok_cli._TOKEN_DAI_TOI_THIEU,
)
use_auth(None)
state = grok_cli.auth_status()
expect(
    'thư mục trống: báo chưa đăng nhập và chỉ ra đúng nút cần bấm',
    state.get('connected') is False and 'Đăng nhập' in (state.get('error') or ''),
    state,
)

# Chẩn đoán phải đủ để lần ra lỗi, và TUYỆT ĐỐI không để lộ token.
secret = 'g' * 40
use_auth({'oauth': {'access_token': secret}, 'email': 'q@x.ai'})
report = grok_cli.chan_doan()
expect(
    'chẩn đoán kể ra thư mục và tên file',
    report['home_ton_tai'] and any(x['ten'] == 'auth.json' for x in report['files']),
    report,
)
expect('chẩn đoán nói rõ có thấy token hay không', report['co_token'] is True, report)
expect(
    'CANARY: chẩn đoán KHÔNG chứa giá trị token - nó hiện lên màn hình và đi theo báo cáo lỗi',
    secret not in json.dumps(report, ensure_ascii=False),
    'LỘ TOKEN',
)
swap_env('GROK_HOME', home_before)
grok_cli.find_grok_cli = find_before

# ---------- 8. Lấy link/mã và giữ nhật ký của `grok login` ----------
grok_cli._LOGIN.update(url='', code='', log=None)
grok_cli._bat_url_code('Open https://accounts.x.ai/oauth2/device?user_code=N3FJ-B2J7 to continue')
expect(
    'lấy đúng link đăng nhập',
    grok_cli._LOGIN['url'] == 'https://accounts.x.ai/oauth2/device?user_code=N3FJ-B2J7',
    grok_cli._LOGIN['url'],
)
expect(
    'CANARY: lấy được mã NẰM TRONG link - bản cũ cố tình bỏ ca này nên thẻ chỉ hiện link trơn, đúng như đã gặp',
    grok_cli._LOGIN['code'] == 'N3FJ-B2J7',
    grok_cli._LOGIN['code'],
)
expect(
    'link vẫn còn trong nhật ký (người dùng còn phải bấm)',
    'accounts.x.ai' in grok_cli._che_bi_mat('Open https://accounts.x.ai/oauth2/device?a=1'),
)
expect(
    'CANARY: chuỗi dài trông giống token thì được CHE trước khi lên màn hình',
    'h' * 45 not in grok_cli._che_bi_mat('saved token ' + 'h' * 45),
)
expect(
    'mã device code ngắn không bị che nhầm', 'N3FJ-B2J7' in grok_cli._che_bi_mat('code: N3FJ-B2J7')
)

grok_cli._LOGIN['log'] = deque(maxlen=grok_cli.NHAT_KY_TOI_DA)
for n in range(grok_cli.NHAT_KY_TOI_DA + 25):
    grok_cli._ghi_nhat_ky(f'dòng {n}')
expect(
    'nhật ký có giới hạn, không phình mãi trong RAM',
    len(grok_cli.nhat_ky_dang_nhap()) == grok_cli.NHAT_KY_TOI_DA,
    len(grok_cli.nhat_ky_dang_nhap()),
)
expect(
    "CANARY: màn hình hiện lại lời CLI trong lúc chờ - bản cũ chỉ có dòng 'đang chờ' quay mãi, "
    'không ai biết `grok login` kẹt ở đâu',
    'nhat_ky' in console_js and 'grokLog' in console_js,
)
# Trong vòng hỏi của grok, phép kiểm `connected` phải đứng trước câu báo hết giờ.
poll = console_js[console_js.find('/grok/login-poll') :]
hit_connected = re.search(r'\w+ && \w+\.connected', poll)
hit_timeout = re.search(r't\([\'"]models\.timeout_login[\'"]\)', poll)
expect(
    'vòng hỏi kiểm `connected` TRƯỚC khi báo hết giờ',
    '/grok/login-poll' in console_js
    and bool(hit_connected and hit_timeout)
    and hit_connected.start() < hit_timeout.start(),
)

# ---------- 9. CHẠY THẬT một vòng đăng nhập, đúng như người dùng gặp ----------
# Các mục trên kiểm từng mảnh; mục này nối lại. Một `grok login` GIẢ làm y như bản thật trong ca đã
# gặp: in link kèm mã bằng `\r` (spinner, KHÔNG xuống dòng), đứng chờ, rồi mới ghi file phiên với
# token LỒNG trong `oauth`. Bản cũ hỏng cả hai chỗ, và không mục nào ở trên tự chứng minh cả chuỗi.
login_home = tempfile.mkdtemp(prefix='naota-grokhome-live-')
login_cli = Path(tempfile.mkdtemp(prefix='naota-fakelogin-')) / 'grok'
login_cli.write_text(
    '#!/usr/bin/env python3\n'
    'import sys, json, time, os, pathlib\n'
    # spinner bằng \r: `readline` của bản cũ chờ \n nên dòng này mắc lại trong bộ đệm
    "sys.stdout.write('Waiting for browser...\\r')\n"
    "sys.stdout.write('Open https://accounts.x.ai/oauth2/device?user_code=N3FJ-B2J7\\r')\n"
    'sys.stdout.flush()\n'
    'time.sleep(1.2)\n'
    "h = pathlib.Path(os.environ['GROK_HOME']); h.mkdir(parents=True, exist_ok=True)\n"
    "(h/'auth.json').write_text(json.dumps({'oauth': {'accessToken': 'x'*40}},\n"
    '                                      ensure_ascii=False))\n'
    "print('Logged in as ai@x.ai')\n",
    encoding='utf-8',
)
make_executable(login_cli)
home_before = swap_env('GROK_HOME', login_home)
# Trỏ thẳng vào binary giả và nạp sẵn `--help` thay vì để `co_co()` tự chạy: script giả bỏ qua mọi
# tham số, gọi với `--help` là nó ghi luôn file phiên và lần đo sau mất nghĩa.
pretend_installed(path=str(login_cli))

opened = grok_cli.login_start(cho_giay=8.0)
expect('mở được vòng đăng nhập', opened.get('ok') is True, opened)
expect(
    'CANARY: bắt được link dù CLI in bằng `\\r` không xuống dòng - `readline` của bản cũ chờ `\\n` nên '
    'dòng này mắc lại tới lúc hết giờ',
    'accounts.x.ai' in (opened.get('url') or ''),
    opened,
)
expect('và hiện mã cho người dùng luôn', opened.get('code') == 'N3FJ-B2J7', opened.get('code'))

deadline = time.time() + 15
poll_state = {}
while time.time() < deadline:
    poll_state = grok_cli.login_trang_thai()
    if poll_state.get('connected'):
        break
    time.sleep(0.3)
expect(
    'CANARY: người dùng xác nhận xong thì thẻ TỰ sang đã đăng nhập - đúng điều đã không xảy ra dù '
    'accounts.x.ai báo Device Authorized',
    poll_state.get('connected') is True,
    poll_state,
)
expect(
    'và vòng hỏi mang theo lời CLI để màn hình có cái mà nói',
    any('Logged in' in x or 'accounts.x.ai' in x for x in poll_state.get('nhat_ky') or []),
    poll_state.get('nhat_ky'),
)
grok_cli.logout_huy_tien_trinh()
swap_env('GROK_HOME', home_before)
forget_help()


# ---------- 10. LƯỢT CHAT KHÔNG RA CHỮ - chỗ hỏng thứ hai người dùng gặp ----------
# Đăng nhập xong, gõ "chào grok", chỉ nhận lại một câu:
#     "Grok CLI chạy xong nhưng không trả về nội dung nào."
# Câu ấy không nói gì và không dẫn đi đâu. Sau nó là HAI ca khác hẳn mà bản cũ gộp làm một:
#   a) CLI in JSON nhưng toàn kiểu sự kiện Naota chưa biết. Cấu trúc `streaming-json` là ĐOÁN theo
#      tài liệu, chưa từng đo trên máy thật - cùng loại lỗi với `auth.json`.
#   b) CLI KHÔNG in gì cả rồi thoát 0. Nhiều CLI coi `-p` là cờ BẬT chế độ headless, còn
#      `--prompt-file` chỉ là nơi lấy nội dung.
# Hai ca hai cách chữa, nên kiểm tách riêng.
def ask(cli_path, prompt='chào grok'):
    pretend_installed(path=cli_path)
    return collect(cli_path, prompt)


def ask_again(cli_path, prompt):
    return collect(cli_path, prompt)


events, _ = ask(
    scripted_cli(
        "print(json.dumps({'type': 'assistant_message', 'message': {'content': 'Chào bạn!'}}))\n"
        "print(json.dumps({'type': 'result_v2', 'sessionId': 'abc-123'}))\n"
    )
)
finals = of_type(events, 'final')
expect(
    'CANARY: toàn kiểu sự kiện LẠ nhưng có chữ thì vẫn vớt được câu trả lời, không trả ô trống',
    finals and 'Chào bạn!' in finals[0]['content'],
    events,
)

events, _ = ask(
    scripted_cli("print(json.dumps({'type': 'ping'}))\nprint(json.dumps({'type': 'heartbeat'}))\n")
)
errors = of_type(events, 'error')
expect('không vớt được chữ thì báo lỗi', bool(errors), events)
expect(
    'CANARY: câu lỗi KỂ TÊN các kiểu sự kiện đã thấy - chỉ có nó cho biết cấu trúc đổi ở đâu',
    errors and 'ping' in errors[0]['content'] and 'heartbeat' in errors[0]['content'],
    errors and errors[0]['content'],
)
expect(
    'và nói CLI in mấy dòng, kèm dòng đầu',
    errors and '2 dòng' in errors[0]['content'],
    errors and errors[0]['content'],
)

# Ca (b), đúng ca đã gặp: `--prompt-file` thì im, `-p` thì trả lời (CLI coi `-p` là cờ headless).
events, _ = ask(
    scripted_cli(
        'a = sys.argv[1:]\n'
        "if '-p' in a:\n"
        "    print(json.dumps({'type': 'text', 'text': 'chào anh'}))\n"
        'sys.exit(0)\n'
    )
)
finals = of_type(events, 'final')
expect(
    'CANARY: `--prompt-file` ra trống thì THỬ LẠI bằng `-p` trên dòng lệnh, lượt chat vẫn có câu trả lời',
    finals and 'chào anh' in finals[0]['content'],
    events,
)

# Im ở CẢ HAI đường: câu lỗi phải dùng được.
silent = scripted_cli('sys.exit(0)\n')
events, _ = ask(silent)
errors = of_type(events, 'error')
expect('im ở cả hai đường thì báo lỗi', bool(errors), events)
message = errors[0]['content'] if errors else ''
expect(
    'CANARY: câu lỗi nói rõ CLI KHÔNG in gì và mã thoát bao nhiêu',
    'KHÔNG in ra gì' in message and 'mã thoát 0' in message,
    message,
)
expect('và đưa lệnh chạy tay để người dùng tự xem', 'grok -p' in message, message)
expect('kể luôn các cờ đã truyền', '--output-format' in message, message)

# Prompt TUYỆT ĐỐI không được lọt vào câu lỗi: trong đó có system prompt và ngữ cảnh brain.
events, _ = ask_again(silent, 'BÍ MẬT CỦA NGƯỜI DÙNG cần giữ kín')
joined = ''.join(ev.get('content') or '' for ev in events)
expect(
    'CANARY: câu lỗi KHÔNG chứa nội dung prompt (system prompt và ngữ cảnh brain nằm trong đó, mà câu '
    'lỗi thì lên màn hình rồi vào báo cáo lỗi)',
    'BÍ MẬT CỦA NGƯỜI DÙNG' not in joined,
    joined[:200],
)

# Lượt bình thường KHÔNG đi qua đường vớt: vớt hai lần là chữ bị nhân đôi.
events, _ = ask(
    scripted_cli(
        "print(json.dumps({'type': 'text', 'text': 'một hai '}))\n"
        "print(json.dumps({'type': 'text', 'text': 'ba'}))\n"
        "print(json.dumps({'type': 'end', 'stopReason': 'stop'}))\n"
    )
)
finals = of_type(events, 'final')
expect(
    'CANARY: lượt bình thường trả chữ ĐÚNG một lần, không nhân đôi vì đường vớt',
    finals and finals[0]['content'] == 'một hai ba',
    finals,
)

# ---------- 11. LUỒNG THẬT của Grok, đo trên máy người dùng ----------
# Phần chẩn đoán đã làm đúng việc và trả về nguyên văn:
#   "Grok CLI in ra 40 dòng nhưng Naota không nhận ra loại sự kiện nào là câu trả lời
#    (thấy: available_commands, thought). Dòng đầu CLI in ra:
#    {"type":"available_commands","tools":["run_terminal_command","read_file",...]}"
# Rút ra hai điều, cả hai là lỗi của chính phần chẩn đoán:
#   1. Cấu trúc sự kiện thật KHÁC bảng Naota đoán: `available_commands` và `thought` không có trong
#      tài liệu Naota dựa vào.
#   2. Trần 40 dòng chỉ giữ phần ĐẦU, mà câu trả lời luôn ở CUỐI, sau bảng khai tool và một tràng
#      `thought`. Trần 30 sự kiện cho danh sách KIỂU cũng thế: 40 dòng `thought` chiếm hết chỗ.
TOOLS_LINE = json.dumps(
    {
        'type': 'available_commands',
        'tools': ['run_terminal_command', 'read_file', 'grep', 'todo_write'],
    }
)
THOUGHT_LINE = json.dumps({'type': 'thought', 'text': 'đang nghĩ'})


def real_shaped(last_line, thoughts=40):
    """`grok` giả theo đúng khuôn luồng thật: khai tool, một tràng thought, rồi dòng kết."""
    return scripted_cli(
        f'print({TOOLS_LINE!r})\nfor _ in range({thoughts}):\n    print({THOUGHT_LINE!r})\nprint({last_line!r})\n'
    )


tail_answer = json.dumps(
    {'type': 'assistant_turn_complete', 'message': {'content': 'Chào anh, em nghe đây.'}}
)
events, _ = ask(real_shaped(tail_answer), 'hello em')
finals = of_type(events, 'final')
expect(
    'CANARY: câu trả lời ở CUỐI luồng vẫn lấy được - trần cũ giữ 40 dòng ĐẦU nên cắt đúng chỗ này (đã gặp thật)',
    finals and 'Chào anh, em nghe đây.' in finals[0]['content'],
    events[-3:],
)
expect(
    'CANARY: bảng khai tool KHÔNG bị vớt nhầm làm câu trả lời',
    finals and 'run_terminal_command' not in finals[0]['content'],
    finals,
)
expect(
    'CANARY: `thought` cũng vậy - đó là lập luận nội bộ, không phải câu trả lời',
    finals and 'đang nghĩ' not in finals[0]['content'],
    finals,
)

events, _ = ask(real_shaped(json.dumps({'type': 'stream_closed', 'reason': 'done'})), 'hello em')
errors = of_type(events, 'error')
message = errors[0]['content'] if errors else ''
expect('không có câu trả lời thì vẫn báo lỗi', bool(errors), events)
expect(
    'CANARY: câu lỗi kể được DÒNG CUỐI (bản cũ chỉ in dòng đầu, mà dòng đầu luôn là bảng khai tool nên chỉ sai hướng)',
    'stream_closed' in message,
    message,
)
expect(
    'CANARY: danh sách kiểu không bị `thought` chiếm hết - kiểu là một TẬP, không phải 30 sự kiện đầu',
    'available_commands' in message and 'stream_closed' in message and 'thought' in message,
    message,
)
expect('có nói số dòng, và là số THẬT chứ không phải trần', f'{2 + 40} dòng' in message, message)

# streaming-json hụt thì lượt hai đổi sang `--output-format json`. Bản cũ chỉ thử lại khi stdout
# TRỐNG, nên ca thật ở trên (40 dòng, không chữ) chưa bao giờ đi tới đây. Điều kiện đúng là "chưa ra
# chữ", không phải "chưa in gì".
events, _ = ask(
    scripted_cli(
        'a = sys.argv[1:]\n'
        "if 'json' in a:\n"
        "    print(json.dumps({'text': 'Chào anh (đường json).'}))\n"
        'else:\n'
        f'    print({TOOLS_LINE!r})\n'
        f'    print({THOUGHT_LINE!r})\n'
        'sys.exit(0)\n'
    ),
    'hello em',
)
finals = of_type(events, 'final')
expect(
    'CANARY: streaming-json có dòng mà không có chữ thì thử lại bằng `--output-format json`, lượt chat có câu trả lời',
    finals and 'đường json' in finals[0]['content'],
    events,
)

# Bộ đệm phải có trần, kẻo một câu trả lời dài nằm hết trong RAM.
expect(
    'bộ đệm chẩn đoán có trần ở cả hai đầu',
    grok_cli._CHAN_DAU_TOI_DA > 0 and grok_cli._CHAN_DUOI_TOI_DA > 0,
)
buffer = grok_cli._chan_moi()
buffer['so_dong'] = 500
for n in range(grok_cli._CHAN_DAU_TOI_DA):
    buffer['raw'].append(f'đầu {n}')
for n in range(300):
    buffer['duoi'].append(f'đuôi {n}')
kept_lines = grok_cli._chan_dong(buffer)
expect(
    'giữ cả đầu lẫn đuôi, có dấu lược ở giữa',
    kept_lines[0] == 'đầu 0'
    and kept_lines[-1] == 'đuôi 299'
    and any('lược' in x for x in kept_lines),
    kept_lines[:3],
)
expect(
    'và KHÔNG phình mãi',
    len(kept_lines) <= grok_cli._CHAN_DAU_TOI_DA + grok_cli._CHAN_DUOI_TOI_DA + 1,
    len(kept_lines),
)

# ---------- 12. MẪU VÀNG: luồng streaming-json THẬT, chép nguyên từ máy người dùng ----------
# Thứ lẽ ra phải có ngay từ đầu kế hoạch; thiếu nó sinh ra bốn bản vá đi vòng. Người dùng chạy:
#     $ grok -p "chào" --output-format streaming-json | tail -5
# Ba chỗ lệch so với bảng Naota ĐOÁN, chỗ đầu là gốc của cả chuỗi lỗi:
#   1. Chữ nằm ở khoá `data`, KHÔNG phải `text`. Naota dò `text`/`content`/`delta` nên mọi sự kiện
#      text ra chuỗi rỗng: chạy đúng, model trả lời đúng, người dùng thấy ô trống. Bản cũ vẫn hỏng vì
#      `text` là kiểu ĐÃ BIẾT nên không qua đường vớt.
#   2. Sự kiện `usage` BỌC số liệu trong khoá `usage`; đọc tầng ngoài là lượt nào cũng 0 token.
#   3. Tên khoá token là `input_tokens` / `cache_read_input_tokens`.
GOLDEN = [
    '{"type":"text","data":"Chào"}',
    '{"type":"text","data":" anh,"}',
    '{"type":"text","data":" khỏe không"}',
    '{"type":"text","data":" nay"}',
    '{"type":"text","data":"?"}',
    '{"type":"available_commands","tools":["run_terminal_command","read_file","search_replace","list_dir","grep","web_search","image_gen","write"],"commands":["compact","context","review"]}',
    '{"type":"usage","usage":{"input_tokens":9028,"output_tokens":54,"cache_read_input_tokens":4352,"cache_creation_input_tokens":0,"reasoning_tokens":32},"signature":"3+dBOy9tPOFi4"}',
    '{"type":"end","stopReason":"end_turn","sessionId":"01a04b69-8bcc-71c3-8cab-4c2320bd28c2","requestId":"8ffd587e","usage":{"input_tokens":9028,"cache_read_input_tokens":4352,"cache_creation_input_tokens":0,"output_tokens":54,"reasoning_tokens":32,"total_tokens":13434},"num_turns":1,"total_cost_usd":0.020556}',
]

events, engine = ask(scripted_cli(f'for l in {GOLDEN!r}:\n    print(l)\n'), 'chào')
finals = of_type(events, 'final')
expect(
    'CANARY: luồng THẬT ra đúng câu trả lời - khoá chữ là `data`, bốn bản trước dò `text`/`content`/`delta` '
    'nên lượt nào cũng ô trống',
    finals and finals[0]['content'] == 'Chào anh, khỏe không nay?',
    finals,
)
expect(
    'CANARY: bảng `available_commands` ở CUỐI luồng không chui vào câu trả lời',
    finals and 'run_terminal_command' not in finals[0]['content'],
    finals,
)
usage = of_type(events, 'usage')
expect('có sự kiện Mức dùng', bool(usage), events)
expect(
    'CANARY: đọc đúng token dù số liệu BỌC trong khoá `usage` (đọc tầng ngoài là lượt Grok nào cũng 0 token)',
    usage and usage[0]['input_tokens'] == 9028 and usage[0]['output_tokens'] == 54,
    usage[:1],
)
expect(
    'đọc đúng token lấy từ cache (`cache_read_input_tokens`)',
    usage and any(ev.get('cached') == 4352 for ev in usage),
    usage,
)
expect(
    'tổng token lấy từ `total_tokens` của sự kiện end',
    any(ev.get('total_tokens') == 13434 for ev in usage),
    usage,
)
expect(
    'CANARY: lấy được sessionId từ `end` để lượt sau `--resume` đúng mạch',
    engine.session_id == '01a04b69-8bcc-71c3-8cab-4c2320bd28c2',
    engine.session_id,
)
# Và KHÔNG chạy lần hai: lượt đã ra chữ, chạy thêm là tốn thêm một lượt model.
expect('CANARY: đã ra chữ thì KHÔNG chạy lại lần hai', len(finals) == 1, events)
# Grok Build (như Antigravity) cho chữ xem trước ra từng mẩu ngay khi CLI in, đúng thứ tự, TRƯỚC
# `final`; bảng `available_commands` không chui vào; `final` vẫn là nguyên câu.
pieces = [ev['content'] for ev in events if ev['type'] == 'delta']
expect(
    'chữ xem trước ra từng mẩu đúng như luồng thật',
    pieces == ['Chào', ' anh,', ' khỏe không', ' nay', '?'],
    pieces,
)
expect(
    'các mẩu chữ đến TRƯỚC câu trả lời cuối',
    finals
    and max(i for i, ev in enumerate(events) if ev['type'] == 'delta') < events.index(finals[0]),
    events,
)
expect('nối các mẩu lại đúng bằng câu trả lời cuối', ''.join(pieces) == finals[0]['content'])

forget_help()
grok_cli.find_grok_cli = real_find

claude_md = Path(ROOT, 'CLAUDE.md').read_text(encoding='utf-8')
expect(
    'CANARY: CLAUDE.md đã nêu tên engine mới (câu này vào system prompt MỖI LƯỢT, sai là Naota nói sai với mọi người)',
    'Grok Build' in claude_md and 'Eleven brains' in claude_md,
)
expect('và đã đếm lại số engine CLI', 'three CLI engines' in claude_md)
expect(
    'CANARY: Gemini CLI đã bỏ khỏi system prompt (đường đó đã chết)',
    'Gemini CLI was removed' in claude_md,
)

# ---------- Luật chặn phải dùng tên tool CỦA GROK ----------
# Đã gặp: thẻ Grok trên trang Models đỏ với
#   Error: --deny "NotebookEdit(*)": unsupported tool prefix: NotebookEdit
# trong khi chat vẫn chạy. Nguyên do: danh sách chặn chép từ Claude Code, có NotebookEdit mà Grok
# không có. Grok không bỏ qua tên lạ mà TỪ CHỐI cả lượt. Chat thật chạy full (không --deny) nên
# không dính; chỉ lượt thử của thẻ Models chạy suggest, tức lượt DUY NHẤT dùng danh sách này.
GROK_TOOLS = {'Write', 'Edit', 'Bash', 'Read', 'Glob', 'Grep', 'WebFetch', 'WebSearch', 'Task'}
rule_names = {rule.split('(')[0] for rules in grok_cli._LUAT_CHAN.values() for rule in rules}
expect(
    'CANARY: luật chặn chỉ dùng tên tool GROK thật sự có (tên lạ làm Grok từ chối cả lượt, không bỏ qua)',
    rule_names <= GROK_TOOLS,
    sorted(rule_names - GROK_TOOLS),
)
expect(
    'NotebookEdit (tool của Claude Code) đã ra khỏi luật chặn của Grok',
    'NotebookEdit' not in str(grok_cli._LUAT_CHAN),
)
# Bỏ NotebookEdit không được làm lỏng nấc suggest: vẫn phải chặn ghi file và chạy lệnh.
expect(
    'nấc suggest vẫn chặn đủ ghi file và chạy lệnh',
    {'Write', 'Edit', 'Bash'} <= {rule.split('(')[0] for rule in grok_cli._LUAT_CHAN['suggest']},
)
expect('nấc full vẫn không chặn gì', grok_cli._LUAT_CHAN['full'] == ())

# By default a turn has no cap. Only a CLI build without `--permission-mode` (it could stop to ask
# and hang without a word) keeps the 900 s net; NAOTA_GROK_TIMEOUT still sets one.
real_co_co = grok_cli.co_co
saved_timeout = os.environ.pop('NAOTA_GROK_TIMEOUT', None)
try:
    capped = grok_cli.GrokCLI(cwd='/tmp')
    grok_cli.co_co = lambda *names: '--permission-mode' in names
    expect(
        'a CLI that auto-approves (--permission-mode) has no cap by default', capped.turn_cap() == 0
    )
    grok_cli.co_co = lambda *names: False
    expect(
        'without --permission-mode the 900 s net stays',
        capped.turn_cap() == grok_cli.NO_PERMISSION_FLAG_CAP == 900.0,
    )
    for raw, want in (('1800', 1800.0), ('0', 0.0), ('abc', 0.0), ('-3', 0.0)):
        os.environ['NAOTA_GROK_TIMEOUT'] = raw
        expect(f'NAOTA_GROK_TIMEOUT={raw!r} gives {want}', grok_cli.turn_cap_seconds() == want)
finally:
    grok_cli.co_co = real_co_co
    swap_env('NAOTA_GROK_TIMEOUT', saved_timeout)

print()
if failed:
    print(f'ĐỎ {len(failed)} mục: ' + '; '.join(failed))
else:
    print('XANH: tất cả đều đạt')
sys.exit(1 if failed else 0)
