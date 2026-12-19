"""Brain number 10: the Antigravity CLI (`agy`), Google's named successor to Gemini CLI.

Run with `python tests/run.py antigravity_cli`. No network and no installed agy are needed.

The engine module was written without the binary at hand (the build machine had no network),
so it was designed to measure the CLI at run time instead of assuming. That design is exactly
what these checks protect, because it is where things could break without a sound:

1. Never pass a flag the binary lacks. Older agy has no `--output-format` and exits with
   "unknown flag", killing the whole chat turn, so every flag is checked against `--help` first.
2. Ask the CLI for its model list instead of hard-coding one. Google renames models often, and a
   copied list goes stale silently. Several JSON shapes are parsed since the real keys were unknown.
3. Never answer with silence. Version 1.0.0 swallowed stdout when run through a pipe, and an empty
   bubble is the very symptom that cost users a whole evening on Gemini CLI.
4. Permission level fails closed: an unknown value maps to the strictest level, not the loosest.

Every case runs against a FAKE `agy` written as a Python script, so CI needs nothing installed.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import stat
import sys
import tempfile
import types
from contextlib import contextmanager
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-agytest-')

import antigravity_cli  # noqa: E402

failures = []


def check(label, passed, detail=''):
    shown = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + shown)
    if not passed:
        failures.append(label)


def run_sync(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


EXEC_BITS = stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH
DRAIN_STDIN = 'try:\n    sys.stdin.read()\nexcept Exception:\n    pass\n'
COUNTER_FILE = 'dem.txt'


def install_fake(build_script, prefix='naota-fakeagy-'):
    """Write an executable fake `agy` into a fresh temp folder; the script may embed that folder."""
    folder = Path(tempfile.mkdtemp(prefix=prefix))
    binary = folder / 'agy'
    binary.write_text(build_script(folder), encoding='utf-8')
    binary.chmod(binary.stat().st_mode | EXEC_BITS)
    return str(binary), folder


def script_head(help_text, *extra_modules):
    """Shebang, imports, and an answer to `--help` that every fake shares."""
    imports = ''.join(f'import {name}\n' for name in ('sys', *extra_modules))
    return (
        '#!/usr/bin/env python3\n'
        + imports
        + 'args = sys.argv[1:]\n'
        + f"if '--help' in args:\n    sys.stdout.write({help_text!r})\n    sys.exit(0)\n"
    )


def print_lines(lines):
    return f'for line in {json.dumps(lines)}:\n    print(line, flush=True)\n'


def fake_agy(lines, exit_code=0, stderr='', help_text='', models_out='', echo_stdin=False):
    """A fake agy that answers `--help` and `models`, records argv and stdin, then prints `lines`."""

    def build(folder):
        return (
            script_head(help_text)
            + f"if args and args[0] == 'models':\n    sys.stdout.write({models_out!r})\n"
            + '    sys.exit(0)\n'
            + "try:\n    piped = sys.stdin.read()\nexcept Exception:\n    piped = ''\n"
            + f"open({str(folder / 'stdin.txt')!r}, 'w').write(piped or '')\n"
            + f"open({str(folder / 'argv.txt')!r}, 'w').write('\\x00'.join(args))\n"
            + ('print(piped, flush=True)\n' if echo_stdin else '')
            + print_lines(lines)
            + f'sys.stderr.write({stderr!r})\n'
            + f'sys.exit({exit_code})\n'
        )

    return install_fake(build)


def reset_caches():
    antigravity_cli._HELP_CACHE.update(path=None, text='', ts=0.0)
    antigravity_cli._AUTH_CACHE.update(ts=0.0, val=None)


def point_at(cli):
    """Forget probed state and make the module find `cli` as the installed agy."""
    reset_caches()
    antigravity_cli.find_antigravity_cli = lambda: cli


def engine_for(cli, cwd, model=None, **attributes):
    point_at(cli)
    options = {'cwd': cwd}
    if model:
        options['model'] = model
    engine = antigravity_cli.AntigravityCLI(**options)
    engine.cli_path = cli
    for name, value in attributes.items():
        setattr(engine, name, value)
    return engine


async def _all_events(engine, prompt):
    return [event async for event in engine.query(prompt)]


def ask(engine, prompt='hỏi gì đó'):
    return run_sync(_all_events(engine, prompt))


def read_or_empty(folder, name):
    try:
        return (folder / name).read_text(encoding='utf-8')
    except Exception:
        return ''


def run_fake_turn(lines, exit_code=0, stderr='', help_text='', prompt='xin chào', mode='full'):
    """One chat turn against a fresh fake; returns (events, engine, argv the fake received)."""
    cli, folder = fake_agy(lines, exit_code, stderr, help_text)
    engine = engine_for(cli, '/tmp', mode=mode)
    events = ask(engine, prompt)
    return events, engine, read_or_empty(folder, 'argv.txt').split('\x00')


def has_final(events, content):
    return any(e['type'] == 'final' and e['content'] == content for e in events)


def any_of_type(events, kind):
    return any(e['type'] == kind for e in events)


def final_mentions(events, text):
    return any(e['type'] == 'final' and text in str(e.get('content') or '') for e in events)


def final_text(events):
    return ''.join(e.get('content', '') for e in events if e.get('type') == 'final')


def error_text(events):
    return ' '.join(str(e.get('content') or '') for e in events if e['type'] == 'error')


def warns_about_context_file(events):
    return any(
        'file ngữ cảnh' in str(e.get('content') or '') for e in events if e.get('type') == 'final'
    )


def flag_value(argv, flag):
    return argv[argv.index(flag) + 1]


def as_lines(*events):
    return [json.dumps(event) for event in events]


@contextmanager
def env_vars(**values):
    os.environ.update(values)
    try:
        yield
    finally:
        for name in values:
            os.environ.pop(name, None)


@contextmanager
def pretend_windows():
    real_name = os.name
    try:
        os.name = 'nt'
        yield
    finally:
        os.name = real_name


real_find_cli = antigravity_cli.find_antigravity_cli

# Help text of a recent build (1.1.8 and later: print mode has --output-format).
HELP_NEW = (
    'Usage: agy [options]\n'
    '  -p, --print, --prompt   Run once and exit. Appended to input on stdin\n'
    '  --output-format <fmt>   text | json | stream-json\n'
    '  --model <slug>          Model to use\n'
    '  --conversation <uuid>   Resume a conversation\n'
    '  --dangerously-skip-permissions  Auto-approve tool calls\n'
    '  --sandbox               Restrict terminal access\n'
    '  --add-dir <path>        Add directory to context\n'
)
# Help text of an OLD build: neither --output-format nor --sandbox exists.
HELP_OLD = (
    'Usage: agy [options]\n'
    '  -p, --print   Run once and exit\n'
    '  --model <slug>   Model to use\n'
)


# Part 1: only pass flags the binary really has.
FLAT_TURN = as_lines(
    {'type': 'init', 'conversation_id': 'abc-123'},
    {'type': 'tool_use', 'tool_name': 'read_file', 'tool_id': 't1', 'parameters': {'path': 'a.md'}},
    {'type': 'tool_result', 'tool_id': 't1', 'status': 'success', 'output': 'nội dung'},
    {'role': 'assistant', 'content': 'Chào '},
    {'role': 'assistant', 'content': 'anh.'},
    {
        'type': 'result',
        'status': 'success',
        'stats': {'input_tokens': 250, 'output_tokens': 50, 'total_tokens': 300},
    },
)

flat_events, flat_engine, flat_argv = run_fake_turn(FLAT_TURN, help_text=HELP_NEW)
check(
    'bản mới: truyền --output-format stream-json',
    '--output-format' in flat_argv and flag_value(flat_argv, '--output-format') == 'stream-json',
    flat_argv,
)
check('gom được câu trả lời từ các mảnh chữ', has_final(flat_events, 'Chào anh.'), flat_events)
check(
    'dịch được tool_call',
    any(e['type'] == 'tool_call' and e['name'] == 'read_file' for e in flat_events),
)
check('dịch được tool_result', any_of_type(flat_events, 'tool_result'))
check(
    'đọc được token vào/ra',
    any(e['type'] == 'usage' and e['input_tokens'] == 250 for e in flat_events),
)
check('nhặt được id hội thoại để lượt sau nối lại', flat_engine.session_id == 'abc-123')

old_help_events, _, old_help_argv = run_fake_turn(FLAT_TURN, help_text=HELP_OLD)
check(
    'CANARY: bản CŨ không có --output-format thì TUYỆT ĐỐI không truyền '
    "(truyền là CLI thoát 'unknown flag', hỏng cả lượt)",
    '--output-format' not in old_help_argv,
    old_help_argv,
)
check('và vẫn lấy được câu trả lời', has_final(old_help_events, 'Chào anh.'), old_help_events)
check('bản cũ không có --sandbox thì cũng không truyền', '--sandbox' not in old_help_argv)

_, _, suggest_argv = run_fake_turn(FLAT_TURN, help_text=HELP_NEW, mode='suggest')
check('mức suggest: bật --sandbox', '--sandbox' in suggest_argv, suggest_argv)
check(
    'CANARY: mức suggest KHÔNG tự duyệt mọi tool',
    '--dangerously-skip-permissions' not in suggest_argv,
    suggest_argv,
)

_, _, full_argv = run_fake_turn(FLAT_TURN, help_text=HELP_NEW, mode='full')
check(
    'mức full: tự duyệt tool để headless không treo',
    '--dangerously-skip-permissions' in full_argv,
    full_argv,
)


# Part 2: an unknown permission level lands on the STRICTEST setting.
modern_cli, _ = fake_agy([], help_text=HELP_NEW)
point_at(modern_cli)
flags_for = antigravity_cli.co_quyen_cho_mode
check('mode rỗng -> siết như suggest', flags_for('') == ['--sandbox'])
check(
    'CANARY: mode gõ sai KHÔNG được thành toàn quyền',
    '--dangerously-skip-permissions' not in flags_for('FULLL'),
)
check(
    'mode auto: tự duyệt (headless dừng hỏi là treo)',
    flags_for('auto') == ['--dangerously-skip-permissions'],
)
# Measured on agy 1.2.7: `--sandbox` together with `--dangerously-skip-permissions` runs the shell
# tool as background work, which agy cancels five seconds after -p exits, so no result ever comes
# back. Every auto-level Kanban or Loop job that needed a shell or a file write died silently.
check(
    'CANARY: mode auto KHÔNG được kèm --sandbox (tổ hợp hai cờ làm tool shell chết câm)',
    '--sandbox' not in flags_for('auto'),
)
check('mode suggest vẫn sandbox, không tự duyệt', flags_for('suggest') == ['--sandbox'])

# The file-path reminder must quote the NEWEST question, not the head of the history bundle.
import compaction  # noqa: E402

LATEST_QUESTION = 'kiểm tra penlum xem đã tạo được sitemap.xml động chưa'
bundle = compaction.bootstrap_prompt(
    [
        {'role': 'user', 'content': 'gửi ảnh favicon cho tôi'},
        {'role': 'assistant', 'content': 'Bạn chỉ cần gửi trực tiếp file ảnh favicon.'},
    ],
    LATEST_QUESTION,
)
check(
    'cau_hoi_moi_nhat bóc đúng câu hỏi hiện tại khỏi gói lịch sử',
    antigravity_cli.cau_hoi_moi_nhat(bundle) == LATEST_QUESTION,
)
check(
    'cau_hoi_moi_nhat: không có lịch sử thì trả nguyên prompt',
    antigravity_cli.cau_hoi_moi_nhat('  xin chào ') == 'xin chào',
)
reminder = antigravity_cli._loi_nhac_file('/tmp/ngu-canh.md', bundle)
check(
    "CANARY: lời nhắc đường file KHÔNG dán câu hỏi CŨ dưới nhãn 'tin nhắn mới nhất' "
    '(bản trước cắt 1500 ký tự ĐẦU của gói -> model trả lời câu cũ khi chat dài)',
    'favicon' not in reminder and 'sitemap.xml động' in reminder,
    reminder,
)
check('lời nhắc dặn không trả lời lại câu cũ', 'không trả lời lại' in reminder)
# A LONG question (a pasted article with the actual request at the end) must keep both its opening
# and its closing line, and must no longer be cut at 1500 characters.
pasted_article = (
    'Viết lại đoạn sau cho gọn:\n' + ('Nội dung bài viết dài. ' * 400) + '\nGiữ nguyên các con số.'
)
long_reminder = antigravity_cli._loi_nhac_file('/tmp/ngu-canh.md', pasted_article)
check('câu hỏi dài: giữ câu MỞ ĐẦU', 'Viết lại đoạn sau cho gọn' in long_reminder)
check(
    'CANARY: câu hỏi dài: giữ câu CHỐT ở cuối (bản trước cắt 1500 ký tự đầu là mất)',
    'Giữ nguyên các con số.' in long_reminder,
)
check('câu hỏi dài: có báo đã lược đoạn giữa', 'đoạn giữa đã lược' in long_reminder)
check(
    'câu hỏi dài: chép hơn 1500 ký tự (trần mới 6000)',
    1500 + 800 < len(long_reminder) < antigravity_cli._TRAN_NHAC_CAU_HOI + 1200,
)
check(
    'câu hỏi dưới trần thì chép nguyên, không lược',
    'đoạn giữa đã lược' not in antigravity_cli._loi_nhac_file('/tmp/n.md', 'x' * 5000),
)


# Part 3: the model list comes from the CLI, never from a hand-written table.
MODEL_SHAPES = [
    (
        'list JSON phẳng',
        '["Gemini 3.6 Flash (High)", "Claude Opus 4.6 (Thinking)"]',
        ['Gemini 3.6 Flash (High)', 'Claude Opus 4.6 (Thinking)'],
    ),
    (
        'bọc trong khoá models',
        '{"models": [{"slug": "gemini-3.6-flash", "name": "bỏ qua"}]}',
        ['gemini-3.6-flash'],
    ),
    ('list dict dùng khoá id', '[{"id": "claude-opus-4.6"}]', ['claude-opus-4.6']),
]
for shape_name, printed, expected in MODEL_SHAPES:
    point_at(fake_agy([], help_text=HELP_NEW, models_out=printed)[0])
    check(
        f'bóc được model từ {shape_name}',
        antigravity_cli.list_models() == expected,
        antigravity_cli.list_models(),
    )

plain_listing = 'gemini-3-pro  Gemini 3 Pro\nclaude-opus-4-6  Claude Opus 4.6\n'
point_at(fake_agy([], help_text=HELP_OLD, models_out=plain_listing)[0])
check(
    'bản cũ in chữ thuần cũng bóc được',
    antigravity_cli.list_models() == ['gemini-3-pro', 'claude-opus-4-6'],
    antigravity_cli.list_models(),
)

# The REAL output of `agy models` 1.1.12, checked with `cat -A`. This exact case once made the
# Antigravity provider unusable everywhere: columns are split by a TAB, `\s{2,}` does not match a
# single tab, so the whole line "gemini-3.6-flash-high\tGemini 3.6 Flash (High)" became the model id,
# went into `--model`, and agy exited with code 1 on EVERY chat turn.
TAB_LISTING = (
    'Fetching available models...\n'
    'gemini-3.6-flash-high\tGemini 3.6 Flash (High)\n'
    'gemini-3.5-flash-high\tGemini 3.5 Flash (High)\n'
    'claude-sonnet-4-6\tClaude Sonnet 4.6 (Thinking)\n'
)
point_at(fake_agy([], help_text=HELP_OLD, models_out=TAB_LISTING)[0])
tab_models = antigravity_cli.list_models()
check(
    'CANARY: cột phân tách bằng TAB -> lấy ĐÚNG mã model, không dính tên hiển thị',
    tab_models == ['gemini-3.6-flash-high', 'gemini-3.5-flash-high', 'claude-sonnet-4-6'],
    tab_models,
)
check(
    "CANARY: dòng thông báo 'Fetching available models...' KHÔNG lọt vào trình chọn",
    not any('Fetching' in model for model in (tab_models or [])),
    tab_models,
)
check(
    'và không mã nào dính khoảng trắng (mã model là slug, câu thông báo thì luôn có)',
    all(' ' not in model for model in (tab_models or [])),
    tab_models,
)

# Only CODE is scanned, comments are dropped: what must not exist is a copied model TABLE used as
# data, while quoting a model name inside a comment is fine. The first version scanned the whole
# file, so pasting one real `agy models` line into a comment turned the test red for no reason.
engine_source = (ROOT / 'server' / 'antigravity_cli.py').read_text(encoding='utf-8')
code_lines = [line for line in engine_source.splitlines() if not line.strip().startswith('#')]
code_only = '\n'.join(code_lines).split('"""', 2)[-1]  # the module docstring goes too
check(
    'CANARY: KHÔNG có bảng model chép tay trong module (Google đổi tên là sai lặng lẽ)',
    'gemini-3' not in code_only,
)

antigravity_cli.find_antigravity_cli = lambda: None
reset_caches()
check(
    'chưa cài CLI -> list_models trả None để phía trên biết mà nói lý do',
    antigravity_cli.list_models() is None,
)
check(
    'và auth_status nói cách cài',
    'install.sh' in antigravity_cli.auth_status()['error']
    or 'install.ps1' in antigravity_cli.auth_status()['error'],
)


# Part 3b: the REAL event shapes of agy 1.1.12.
# agy nests each payload under the event's own name and puts answer text under `text_delta`. The
# first reader only looked at the top level, so agy succeeded and the reply bubble stayed EMPTY.
NESTED_TURN = as_lines(
    {
        'event': 'init',
        'conversation_id': 'hoi-thoai-1',
        'init': {'model': 'gemini-3.6-flash-high', 'cwd': '/app'},
    },
    {
        'event': 'step_update',
        'step_update': {
            'step_type': 'agent_response',
            'text_delta': 'Xin ',
            'usage': {'input_tokens': 10, 'output_tokens': 2},
        },
    },
    {'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'text_delta': 'chào!'}},
    {
        'event': 'result',
        'result': {
            'status': 'SUCCESS',
            'response': 'Xin chào!',
            'usage': {'input_tokens': 120, 'output_tokens': 8},
        },
    },
)
nested_events, nested_engine, _ = run_fake_turn(NESTED_TURN, help_text=HELP_NEW)
final_events = [e for e in nested_events if e['type'] == 'final']
check(
    'CANARY: sự kiện LỒNG + khoá text_delta -> vẫn ra câu trả lời (bản đầu trả bong bóng rỗng)',
    len(final_events) == 1 and final_events[0]['content'] == 'Xin chào!',
    nested_events,
)
check(
    'CANARY: câu trả lời KHÔNG bị gom hai lần (một lần từ text_delta, một lần từ result.response)',
    len(final_events) == 1 and final_events[0]['content'].count('Xin chào') == 1,
    final_events,
)
check(
    'id hội thoại lấy ở TẦNG NGOÀI, không bị payload lồng đè mất',
    nested_engine.session_id == 'hoi-thoai-1',
    nested_engine.session_id,
)
check(
    'đọc được token từ usage lồng bên trong result',
    any(e['type'] == 'usage' and e['input_tokens'] == 120 for e in nested_events),
    nested_events,
)
# Preview text streams piece by piece (text_delta) BEFORE `final`, and the full text repeated in
# `result.response` is not shown a second time.
preview_pieces = [e['content'] for e in nested_events if e['type'] == 'delta']
check(
    'chữ xem trước ra từng mẩu, toàn văn của result không hiện lặp',
    preview_pieces == ['Xin ', 'chào!'],
    preview_pieces,
)
check(
    'mẩu chữ ra TRƯỚC câu trả lời cuối',
    final_events
    and preview_pieces
    and max(i for i, e in enumerate(nested_events) if e['type'] == 'delta')
    < nested_events.index(final_events[0]),
)

# The OPPOSITE case, the gap left by the user's patch: a short reply may come as a lone `result`
# with no text_delta at all. Returning unconditionally on the result branch erased the answer, so
# the result text is skipped only when some text was ALREADY gathered.
RESULT_ONLY_TURN = as_lines(
    {'event': 'init', 'conversation_id': 'x'},
    {'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'Chỉ mỗi result.'}},
)
result_only_events, _, _ = run_fake_turn(RESULT_ONLY_TURN, help_text=HELP_NEW)
check(
    'CANARY: chỉ có `result`, không có text_delta -> VẪN lấy được câu trả lời',
    has_final(result_only_events, 'Chỉ mỗi result.'),
    result_only_events,
)

# The dashboard turns Grok and Antigravity `delta` events into a stream frame (never spoken
# mid-way), and `final` is still the answer that gets saved.
main_py = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
for lane, lane_header in (
    ('grok-cli', 'async def _turn_lane_grok(t):'),
    ('antigravity-cli', 'async def _turn_lane_antigravity(t):'),
):
    lane_start = main_py.find(lane_header)
    lane_body = main_py[lane_start : main_py.find('\nasync def ', lane_start + len(lane_header))]
    check(
        f'dashboard {lane}: delta thành khung stream, final vẫn là câu trả lời',
        'elif kind == "delta":' in lane_body
        and '"type": "stream", "content": ev["content"], "tts": False' in lane_body
        and lane_body.find('elif kind == "delta":') < lane_body.find('elif kind == "final":'),
    )


# Part 4: never go silent.
silent_events, _, _ = run_fake_turn([], help_text=HELP_NEW)
check(
    'CANARY: chạy xong mà không in gì -> BÁO LỖI, không trả bong bóng rỗng',
    any_of_type(silent_events, 'error') and not any_of_type(silent_events, 'final'),
    silent_events,
)
check(
    'và mách nước nâng cấp (bản cũ có lỗi nuốt stdout khi chạy nền)',
    any(
        'nâng cấp' in e.get('content', '') or 'install' in e.get('content', '')
        for e in silent_events
    ),
)

plain_text_events, _, _ = run_fake_turn(['một dòng chữ không phải JSON'], help_text=HELP_NEW)
check(
    'dòng không phải JSON vẫn được nhận làm câu trả lời',
    any(e['type'] == 'final' and 'không phải JSON' in e['content'] for e in plain_text_events),
    plain_text_events,
)

signed_out_events, _, _ = run_fake_turn(
    [], exit_code=1, stderr='Error: not signed in', help_text=HELP_NEW
)
check(
    'chưa đăng nhập -> câu làm theo được, không phải nguyên văn tiếng Anh',
    any(e['type'] == 'error' and 'agy' in e.get('content', '') for e in signed_out_events),
    signed_out_events,
)

odd_error_events, _, _ = run_fake_turn(
    [], exit_code=3, stderr='một lỗi lạ nào đó', help_text=HELP_NEW
)
check(
    'lỗi lạ thì giữ nguyên văn để còn tra được',
    any('một lỗi lạ nào đó' in e.get('content', '') for e in odd_error_events),
)

antigravity_cli.find_antigravity_cli = lambda: None
uninstalled = antigravity_cli.AntigravityCLI()
uninstalled.cli_path = None
uninstalled_events = ask(uninstalled)
check(
    'chưa cài CLI -> báo cách cài, không nổ',
    len(uninstalled_events) == 1
    and uninstalled_events[0]['type'] == 'error'
    and (
        'install.sh' in uninstalled_events[0]['content']
        or 'install.ps1' in uninstalled_events[0]['content']
    ),
    uninstalled_events,
)
check('is_available() nói đúng sự thật', uninstalled.is_available() is False)


# Part 5: the MCP hub entry goes to the RIGHT place under the RIGHT key.
# This went wrong THREE times in a row, each time silently: agy ran and answered fluently but had
# none of Naota's tools (no Kanban, no MCP, no skills) and no error anywhere to trace. Two mistakes
# stacked on each other:
#
#   key:   Naota wrote `httpUrl` (the Gemini CLI schema) while agy reads `serverUrl`. The Gemini to
#          Antigravity migration notes say `url` was RENAMED to `serverUrl`, and issue #71 of
#          google-antigravity/antigravity-cli shows a working config.
#   place: Naota wrote into the brain (`.antigravity/*`, `.agents/mcp_config.json`) while agy loads
#          MCP from the HOME level `~/.gemini/config/mcp_config.json`; it was seen FINDING the
#          project config and ignoring its `mcpServers`.
#
# So both are checked, and so is the reverse (no `httpUrl` at all).
fake_home = Path(tempfile.mkdtemp(prefix='naota-agyhome-'))
os.environ['HOME'] = str(fake_home)
for stale_var in ('USERPROFILE', 'NAOTA_AGY_MCP_CONFIG', 'NAOTA_AGY_MCP_HOME'):
    os.environ.pop(stale_var, None)

brain = Path(tempfile.mkdtemp(prefix='naota-agybrain-'))
HUB_URL = 'http://127.0.0.1:7777/hub/mcp'
hub = antigravity_cli.hub_entry(HUB_URL, {'Authorization': 'Bearer x', 'X-Naota-Vault': str(brain)})

check('CANARY: entry dùng khoá `serverUrl` của agy', hub.get('serverUrl') == HUB_URL, hub)
check('CANARY: KHÔNG còn `httpUrl` (khoá của Gemini CLI - thủ phạm cũ)', 'httpUrl' not in hub, hub)
check('giữ header hub', (hub.get('headers') or {}).get('Authorization') == 'Bearer x', hub)
# This could not be measured (the build machine had no network to fetch agy), so there is a
# switch: the config file is rewritten every chat turn, so a hand edit would not survive.
with env_vars(NAOTA_AGY_MCP_KEY='serverUrl'):
    check(
        'NAOTA_AGY_MCP_KEY=serverUrl -> chỉ ghi đúng một khoá',
        antigravity_cli.hub_entry('http://x').get('url') is None,
        antigravity_cli.hub_entry('http://x'),
    )
    os.environ['NAOTA_AGY_MCP_KEY'] = 'url'
    check(
        'NAOTA_AGY_MCP_KEY=url -> ngược lại',
        antigravity_cli.hub_entry('http://x').get('serverUrl') is None,
    )

antigravity_cli.ghi_mcp_settings(brain, hub)

home_config = fake_home / '.gemini' / 'config' / 'mcp_config.json'
legacy_home_config = fake_home / '.gemini' / 'antigravity-cli' / 'mcp_config.json'
workspace_config = brain / '.agents' / 'mcp_config.json'
check(
    'CANARY: ghi vào cấu hình HOME `~/.gemini/config/mcp_config.json` (chỗ agy THẬT SỰ nạp)',
    home_config.is_file(),
    home_config,
)
check(
    'và cả đường HOME cũ `~/.gemini/antigravity-cli/mcp_config.json`',
    legacy_home_config.is_file(),
    legacy_home_config,
)
check(
    'và cả workspace `.agents/mcp_config.json` (cho bản vá xong)',
    workspace_config.is_file(),
    workspace_config,
)


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def servers_of(config):
    return config.get('mcpServers') or {}


for where, config_path in (
    ('HOME', home_config),
    ('HOME cũ', legacy_home_config),
    ('workspace', workspace_config),
):
    written = read_json(config_path)
    check(f"entry hub tên 'naota' ở {where}", servers_of(written).get('naota') == hub, written)
check(
    'CANARY: có neo `.antigravitycli/` để agy nhận đúng brain làm gốc project',
    (brain / '.antigravitycli').is_dir(),
)
check(
    'CANARY: KHÔNG tạo `.antigravitycli/mcp_config.json` (đường project-local bị agy bỏ qua,'
    ' và file rỗng làm bộ đọc 1.x nổ - issue #60/#252)',
    not (brain / '.antigravitycli' / 'mcp_config.json').exists(),
)

# The HOME config belongs to the USER and is shared with the Antigravity IDE. Whatever they added
# stays; Naota only adds or removes its own `naota` entry.
user_config = read_json(home_config)
user_config['mcpServers']['cua-toi'] = {'serverUrl': 'http://x'}
user_config['theme'] = 'dark'
home_config.write_text(json.dumps(user_config), encoding='utf-8')
antigravity_cli.ghi_mcp_settings(brain, hub)
rewritten = read_json(home_config)
check('CANARY: không xoá MCP người dùng tự thêm', 'cua-toi' in servers_of(rewritten), rewritten)
check('và không xoá cấu hình khác của họ', rewritten.get('theme') == 'dark')

check('trang_thai_mcp() thấy hub đã đấu', antigravity_cli.trang_thai_mcp(brain).get('ok') is True)
# The status probe has to accept BOTH key names, or setting NAOTA_AGY_MCP_KEY=url would make the
# Models card say "not connected" for a perfectly valid config.
with env_vars(NAOTA_AGY_MCP_KEY='url'):
    antigravity_cli.ghi_mcp_settings(brain, antigravity_cli.hub_entry(HUB_URL))
    check(
        'CANARY: entry chỉ có khoá `url` vẫn được tính là đã đấu',
        antigravity_cli.trang_thai_mcp(brain).get('ok') is True,
        antigravity_cli.trang_thai_mcp(brain),
    )
antigravity_cli.ghi_mcp_settings(brain, hub)

antigravity_cli.ghi_mcp_settings(brain, None)
after_disable = read_json(home_config)
check(
    'tắt hub -> gỡ đúng entry naota, giữ phần còn lại',
    'naota' not in servers_of(after_disable) and 'cua-toi' in servers_of(after_disable),
    after_disable,
)
check('và KHÔNG xoá file HOME của người dùng', home_config.is_file())
check(
    'trang_thai_mcp() nói thật khi chưa đấu',
    antigravity_cli.trang_thai_mcp(brain).get('ok') is False,
)

if os.name != 'nt':
    check(
        'file chứa hub token bị siết quyền',
        (home_config.stat().st_mode & 0o077) == 0,
        oct(home_config.stat().st_mode),
    )

# The two GUESSED paths of the old version sit INSIDE the brain and hold the hub token, and the
# brain has a git backup that pushes to the user's remote. Upgrading must REMOVE them, not merely
# stop writing them.
guessed_mcp = brain / '.antigravity' / 'mcp.json'
guessed_mcp.parent.mkdir(parents=True, exist_ok=True)
old_entry = {'httpUrl': 'http://cu', 'headers': {'Authorization': 'Bearer bí-mật'}}
guessed_mcp.write_text(json.dumps({'mcpServers': {'naota': old_entry}}), encoding='utf-8')
guessed_settings = brain / '.antigravity' / 'settings.json'
guessed_settings.write_text(
    json.dumps({'mcpServers': {'naota': {'httpUrl': 'http://cu'}}, 'theme': 'dark'}),
    encoding='utf-8',
)
antigravity_cli.ghi_mcp_settings(brain, hub)
check('CANARY: dọn file đoán cũ chứa hub token khỏi brain', not guessed_mcp.exists(), guessed_mcp)
check(
    'nhưng file đoán cũ còn cấu hình khác thì chỉ gỡ entry naota, không xoá',
    guessed_settings.is_file()
    and 'naota' not in servers_of(read_json(guessed_settings))
    and read_json(guessed_settings).get('theme') == 'dark',
)

# An escape hatch for anyone who does not want Naota touching HOME.
with env_vars(NAOTA_AGY_MCP_HOME='0'):
    check(
        'NAOTA_AGY_MCP_HOME=0 -> chỉ còn đường workspace',
        [str(path) for path in antigravity_cli.duong_mcp(brain)] == [str(workspace_config)],
        antigravity_cli.duong_mcp(brain),
    )


# Part 6: the engine is actually wired into Naota, not a module lying unused.
antigravity_cli.find_antigravity_cli = real_find_cli
check('có trong danh sách provider của trang Models', '_provider_card("antigravity-cli"' in main_py)
check(
    'CANARY: thẻ Gemini CLI đã gỡ hẳn (Google ngắt tài khoản cá nhân)',
    '_provider_card("gemini-cli"' not in main_py,
)
check('có nhánh chat riêng', 'elif t.prov == "antigravity-cli":' in main_py)
check('Telegram cũng có nhánh đó', 'if prov == "antigravity-cli":' in main_py)
check(
    'đường chat-thuần (_api_stream) có nhánh, không rơi xuống anthropic key rỗng',
    '_antigravity_sub_stream' in main_py,
)
check('có gắn MCP hub', '_apply_antigravity_hub' in main_py)
# Guard against a relapse: `_apply_antigravity_hub` once copied the entry shape of
# `_apply_gemini_hub` (key `httpUrl`), which is why this brain ran for a while with no tools. The
# entry shape must come from the engine module, never be written by hand in main.py.
hub_start = main_py.index('def _apply_antigravity_hub(')
hub_function = main_py[hub_start : main_py.index('\ndef ', hub_start)]
check(
    'CANARY: entry hub dựng bằng antigravity_cli.hub_entry, không viết tay',
    'antigravity_cli.hub_entry(' in hub_function,
    hub_function[:400],
)
check(
    'CANARY: main.py KHÔNG còn ghi `httpUrl` cho agy (khoá của Gemini CLI)',
    '"httpUrl"' not in hub_function,
    hub_function[:400],
)
hub_source = (ROOT / 'server' / 'mcp_hub.py').read_text(encoding='utf-8')
check(
    'hub trả danh sách rỗng cho resources/prompts thay vì -32601 (client khó tính vẫn'
    ' giữ kết nối - issue #71)',
    all(
        any(quote + method + quote in hub_source for quote in ('"', "'"))
        for method in ('resources/list', 'prompts/list')
    ),
)
check('trang Models hỏi được danh sách model', 'antigravity_cli.list_models' in main_py)
check('có endpoint kiểm tra', '/antigravity/check' in main_py)

console_js = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
check(
    'thẻ Models có card riêng',
    'p.id === "antigravity-cli"' in console_js or "p.id === 'antigravity-cli'" in console_js,
)
check('card chỉ đúng lệnh cài', 'data-agycheck' in console_js)

# This guard has flipped twice, so both reasons are written down before anyone flips it a third
# time without new data. At first: "no sign-in button on the dashboard" (true then, but it judged
# the capability wrongly: not being able to write credentials for the user does not rule out a
# sign-in on the page). Then the CLI's own sign-in flow was driven through a pseudo-terminal, and
# it worked on Linux. It was later removed for the EXPERIENCE, not because it was impossible: the
# page showed a terminal box that ignored clicks, so users still had to open a terminal, and
# Windows has no PTY, so it never worked there. agy users live in a terminal anyway, and one `agy`
# command beats a half-done UI flow. A rebuild has to be a truly interactive terminal.
check('thẻ Models KHÔNG dựng nút đăng nhập trên trang', 'data-agylogin' not in console_js)
check(
    'và không còn gọi endpoint đăng nhập đã gỡ',
    '/antigravity/login-start' not in console_js and '/antigravity/login-start' not in main_py,
)
check('thay vào đó đưa đúng lệnh cần gõ trong terminal', 'p.dang_nhap' in console_js)
check('server cấp hướng dẫn đó cho trang Models', 'antigravity_cli.login_huong_dan()' in main_py)


# Part 8: a prompt longer than the command line limit must take ANOTHER ROUTE, not give up.
# This was misread once, and the Antigravity brain was dead on Windows through 0.31.x-0.32.x
# without anyone noticing.
#
# What users saw: every Antigravity turn on Windows answered "Hội thoại này đã quá dài", even "hi em"
# in a brand new chat. Measuring explained it: Naota's system prompt on an EMPTY brain was already
# 36,045 characters (CLAUDE.md 27,172 + agentic layer + capability index + 5,838 channel block),
# while Windows CreateProcess caps the whole command line at 32767. The overflow is the FIXED part,
# not the chat, so the old advice "start a new chat" never helped, and each user who followed it
# only grew surer the mistake was theirs.
#
# Now there are three routes, chosen by measurement: argv (when it fits), stdin (when the CLI takes
# it), and a context file (when nothing else works). The checks come in two halves for a concrete
# reason: faking `os.name = "nt"` on Linux makes `pathlib.Path()` build a WindowsPath and raise
# NotImplementedError. So the DECISION half (which route) fakes Windows while avoiding pathlib, and
# the MECHANISM half (how the context file works) forces the route through an env var and runs for
# real on Linux.
real_no_window = antigravity_cli._no_window
antigravity_cli._no_window = lambda: 0  # a faked os.name would make _no_window() blow up on Linux


# Half 1: on Windows a long prompt goes through STDIN and must arrive whole.
# stdin is the right route, and the proof is first-hand, from two lines of agy's CHANGELOG:
#   1.1.1 "Fixed `agy -p` hanging when run inside a shell script or subprocess by no longer
#          reading stdin when a prompt is provided via a flag."
#   1.1.2 "... when stdin is consumed by a piped prompt."
# So agy DOES read stdin, on one condition: the prompt is not given through a flag. `--print ""`
# (an empty value) plus a piped stdin is the recipe, and `_build_args()` did that from the start.
#
# Why the old version never took this route: `nhan_prompt_qua_stdin()` looked for the word "stdin"
# in `agy --help`, and NO help text contains it. It returned False forever, every turn fell back
# to argv and ran into the 32767 wall on Windows.
win_cli, win_folder = fake_agy(
    as_lines({'role': 'assistant', 'content': 'Chào anh.'}),
    help_text=HELP_OLD,  # like the real help, it never mentions stdin...
    echo_stdin=True,  # ...yet the fake DOES read stdin, so the probe can see it
)
win_engine = engine_for(win_cli, str(win_folder), instructions='x' * 40000)
with pretend_windows():
    win_events = ask(win_engine)

win_argv = read_or_empty(win_folder, 'argv.txt')
win_stdin = read_or_empty(win_folder, 'stdin.txt')

check(
    'CANARY: Windows + prompt dài hơn trần -> VẪN CHẠY, không bỏ cuộc',
    any_of_type(win_events, 'final')
    and not any('quá dài' in str(e.get('content') or '') for e in win_events),
    win_events,
)
check(
    'CANARY: dòng lệnh gửi đi nằm dưới trần 32767 của Windows',
    len(win_argv) < 32767 and 'x' * 1000 not in win_argv,
    len(win_argv),
)
check(
    'CANARY: prompt tới nơi NGUYÊN VẸN qua stdin (không cắt, không tóm tắt)',
    'x' * 40000 in win_stdin and 'hỏi gì đó' in win_stdin,
    len(win_stdin),
)
check(
    'CANARY: công thức stdin là thứ ĐO được trên máy, không phải hằng số chép tay',
    antigravity_cli.duong_prompt_dai(win_cli).startswith('stdin'),
    antigravity_cli.duong_prompt_dai(win_cli),
)
check(
    'CANARY: không dựng file ngữ cảnh khi stdin đã đủ (đường trung thực hơn thì ưu tiên)',
    not (win_folder / '.naota-agy').exists(),
)

# `-p` MUST be the LAST flag. agy ignores every flag after it, so inserting anything below it drops
# `--output-format stream-json`, the CLI prints plain text, the stream reader cannot parse it, and
# the user gets an empty bubble with no error to trace. The costliest kind of bug, so it is guarded.
argv_engine = engine_for(modern_cli, '/tmp', session_id='abc', include_dirs=['/tmp'])
built = argv_engine._build_args('câu hỏi')
check(
    'CANARY: khi prompt đi qua dòng lệnh thì `-p` nằm CUỐI (cờ sau nó bị agy bỏ qua)',
    built[-2] == '-p' and built[-1] == 'câu hỏi',
    built[-5:],
)

check(
    'CANARY: Linux vẫn đi argv như cũ (trần 128KB cho một tham số, chưa chạm)',
    antigravity_cli._tran_argv() == 120000,
)
with pretend_windows():
    check('và Windows lấy đúng trần chặt hơn', antigravity_cli._tran_argv() == 30000)


HELP_NEW_NO_STDIN = HELP_NEW.replace('. Appended to input on stdin', '')
PROMPT_FLAG_VALUE = "value = args[args.index('-p') + 1] if '-p' in args and args.index('-p') + 1 < len(args) else ''\n"
GREETING_LINE = "print(json.dumps({'role': 'assistant', 'content': 'Chào anh.'}), flush=True)\n"


# Half 1a: REPRODUCE the failure seen on the Windows machine.
# Their agy REFUSES the `--print ""` recipe:
#     Error: empty prompt. Usage: agy --print "your prompt here"
#     Antigravity CLI thoát với mã 1.
# Two red bubbles and then nothing, no answer. The old version went wrong twice:
#   1. It TRUSTED the docs (CHANGELOG 1.1.1 says agy reads stdin when no prompt flag is given) and
#      derived the `--print ""` syntax. The docs were right on PRINCIPLE and wrong on SYNTAX: this
#      build validates the flag value before it looks at stdin.
#   2. The failed turn exited WITH an error, so it took the error branch and never triggered the
#      fallback. The safety net covered only the "silent" case, half of the ways to fail.
def refuses_empty_prompt(folder):
    return (
        script_head(HELP_NEW_NO_STDIN, 'json')
        + DRAIN_STDIN
        + PROMPT_FLAG_VALUE
        # Like the real build: the flag value is validated first, stdin is never consulted.
        + "if not value or value == '-':\n"
        + '    sys.stderr.write(\'Error: empty prompt. Usage: agy --print "your prompt here"\')\n'
        + '    sys.exit(1)\n'
        + GREETING_LINE
    )


refusing_cli, refusing_folder = install_fake(refuses_empty_prompt, 'naota-fakeagy-choi-')
refusing_events = ask(engine_for(refusing_cli, str(refusing_folder), instructions='x' * 40000))
check(
    'CANARY: CLI chối mọi công thức stdin -> VẪN có câu trả lời (đi đường file)',
    final_mentions(refusing_events, 'Chào anh.'),
    refusing_events,
)
check(
    "CANARY: không ném câu 'empty prompt' của CLI vào mặt người dùng khi đã tự xử xong",
    not any('empty prompt' in str(e.get('content') or '') for e in refusing_events),
    refusing_events,
)
check(
    'và nhớ lại để lượt sau khỏi đâm đầu vào công thức đã biết là hỏng',
    antigravity_cli.duong_prompt_dai(refusing_cli) == 'file',
)


# Half 1b: a CLI build that ignores stdin switches to the file route within the same turn.
# An old enough agy (before 1.1.1), or a future rule change by Google, makes stdin a dead end. The
# sign is a run that ends without an error and without a single word. Leaving the user staring at
# an empty bubble is exactly the failure this engine exists to avoid.
def ignores_stdin(folder):
    return (
        script_head(HELP_NEW_NO_STDIN, 'json')
        + DRAIN_STDIN
        + PROMPT_FLAG_VALUE
        # stdin is IGNORED: an empty prompt flag means silence, like the old agy.
        + 'if not value:\n    sys.exit(0)\n'
        + GREETING_LINE
    )


ignoring_cli, ignoring_folder = install_fake(ignores_stdin, 'naota-fakeagy-boqua-')
ignoring_engine = engine_for(ignoring_cli, str(ignoring_folder), instructions='x' * 40000)
with env_vars(NAOTA_AGY_PROMPT_DAI='stdin'):
    ignoring_events = ask(ignoring_engine)
check(
    'CANARY: CLI bỏ qua stdin -> tự thử lại bằng file ngữ cảnh, người dùng vẫn có câu trả lời',
    final_mentions(ignoring_events, 'Chào anh.'),
    ignoring_events,
)
check(
    'và chỉ trả về MỘT câu trả lời, không phải hai (lượt hỏng không được phát final)',
    len([e for e in ignoring_events if e['type'] == 'final']) == 1,
    ignoring_events,
)
check(
    'CANARY: và lượt đi đường file đó nói rõ là model chưa đọc file ngữ cảnh',
    warns_about_context_file(ignoring_events),
    ignoring_events,
)


# The memory of "which route works" must be LOPSIDED. "stdin works" is solid proof and is kept
# forever. "stdin came back empty" may be one quiet model turn or a network blip, and keeping that
# forever would nail the machine to the less faithful route over one unlucky turn; the binary
# signature only changes when agy is upgraded, so nothing would ever clear it.
remembering_cli, _ = fake_agy([], help_text=HELP_OLD, echo_stdin=True)
point_at(remembering_cli)
antigravity_cli.nho_duong(remembering_cli, 'file', 'stdin trả về rỗng')
check(
    'nhớ được là bản này phải đi đường file',
    antigravity_cli.duong_prompt_dai(remembering_cli) == 'file',
)
negative_memo = antigravity_cli._doc_nho_duong()
negative_memo['ts'] = negative_memo['ts'] - antigravity_cli._HAN_NHO_AM - 10
antigravity_cli._ghi_nho_duong(negative_memo)
check(
    'CANARY: kết quả ÂM TÍNH hết hạn sau 24h -> đo lại, không đóng đinh vĩnh viễn',
    antigravity_cli.duong_prompt_dai(remembering_cli).startswith('stdin'),
)
antigravity_cli.nho_duong(remembering_cli, 'stdin:trong', 'đã chạy được')
positive_memo = antigravity_cli._doc_nho_duong()
positive_memo['ts'] = 0.0
antigravity_cli._ghi_nho_duong(positive_memo)
check(
    'còn kết quả DƯƠNG TÍNH thì nhớ mãi (bằng chứng chắc chắn, không cần đo lại)',
    antigravity_cli.duong_prompt_dai(remembering_cli) == 'stdin:trong',
)


# Half 1c: Vietnamese diacritics must survive the trip.
# Seen in the wild: Antigravity replies came out garbled like "gm", "hn", every 3-byte Vietnamese
# character turned into exactly three replacement marks (U+FFFD). That is the signature of a reader
# calling `buffer.toString("utf8")` on EACH pipe chunk instead of using an incremental decoder.
#
# The FIRST job was to measure whether Naota is the broken side, not to patch blindly. Measured: it
# is NOT. This case cuts the bytes in the middle of a 3-byte character and the text still comes back
# whole, because `io.TextIOWrapper` uses a proper incremental decoder. The guard stays so that a
# future "optimisation" to raw reads decoded chunk by chunk turns red at once.
def splits_a_character(folder):
    return (
        script_head(HELP_NEW, 'time', 'json')
        + DRAIN_STDIN
        + "line = json.dumps({'role': 'assistant', 'content': 'gồm hạn từng đồng bộ'},"
        + " ensure_ascii=False) + '\\n'\n"
        + "raw = line.encode('utf-8')\n"
        + 'cut = next(i for i in range(1, len(raw)) if raw[i] & 0xC0 == 0x80)\n'
        + 'sys.stdout.buffer.write(raw[:cut])\n'
        + 'sys.stdout.buffer.flush()\n'
        + 'time.sleep(0.2)\n'
        + 'sys.stdout.buffer.write(raw[cut:])\n'
        + 'sys.stdout.buffer.flush()\n'
    )


splitting_cli, splitting_folder = install_fake(splits_a_character, 'naota-fakeagy-cat-')
split_answer = final_text(ask(engine_for(splitting_cli, str(splitting_folder))))
check(
    'CANARY: byte bị cắt GIỮA ký tự tiếng Việt -> Naota vẫn ghép lại nguyên vẹn',
    'gồm hạn từng đồng bộ' in split_answer and '\ufffd' not in split_answer,
    repr(split_answer[:80]),
)


# Naota's own WRITES to stdin must not split a character either: if agy's reader is careless, at
# least the chunk boundaries are ours to place. Every chunk has to end on a character boundary.
class RecordingPipe:
    def __init__(self):
        self.chunks = []

    def write(self, chunk):
        self.chunks.append(chunk)

    def flush(self):
        pass


fake_process = types.SimpleNamespace(stdin=types.SimpleNamespace(buffer=RecordingPipe(), mode='w'))
long_prompt = 'Naota nhắc anh: báo cáo gồm doanh thu, hạn chót từng kênh, đồng bộ lịch. ' * 400
antigravity_cli._ghi_stdin(fake_process, long_prompt)
written_chunks = fake_process.stdin.buffer.chunks


def decodes_alone(chunk):
    """Whether this chunk is valid UTF-8 by itself, as a careless reader would decode it."""
    try:
        chunk.decode('utf-8')
    except UnicodeDecodeError:
        return False
    return True


check(
    'CANARY: mọi mẩu stdin TỰ NÓ là UTF-8 hợp lệ (bên đọc cắt ẩu cũng không hỏng được)',
    all(decodes_alone(chunk) for chunk in written_chunks),
    len(written_chunks),
)
check(
    'và ghép lại thì đúng nguyên văn prompt (không mất, không thừa)',
    b''.join(written_chunks).decode('utf-8') == long_prompt,
)
check(
    'chia thành nhiều mẩu thật (prompt dài hơn một mẩu)',
    len(written_chunks) > 1,
    len(written_chunks),
)


# A reply that arrives with broken characters: switch route and retry, and if it is still broken,
# SAY so.
def answers_garbled(folder):
    return (
        script_head(HELP_NEW_NO_STDIN, 'json')
        + DRAIN_STDIN
        + "print(json.dumps({'role': 'assistant', 'content': 'b\\ufffd\\ufffdo c\\ufffd\\ufffdo'},"
        + ' ensure_ascii=False), flush=True)\n'
    )


garbled_cli, garbled_folder = install_fake(answers_garbled, 'naota-fakeagy-hong-')
garbled_answer = final_text(
    ask(engine_for(garbled_cli, str(garbled_folder), instructions='x' * 40000))
)
check(
    'CANARY: chữ về hỏng dấu -> tự đổi sang đường file rồi thử lại',
    antigravity_cli.duong_prompt_dai(garbled_cli) == 'file',
    antigravity_cli.duong_prompt_dai(garbled_cli),
)
check(
    'CANARY: đổi đường vẫn hỏng -> NÓI THẲNG là lỗi nằm trong CLI, không im lặng',
    'hỏng dấu tiếng Việt' in garbled_answer,
    repr(garbled_answer[:120]),
)


# Half 2: the context file mechanism, run for real with the route forced by an env var.
STATE_DIR = Path(os.environ['NAOTA_STATE_DIR'])


def context_files():
    folder = STATE_DIR / '.naota-agy'
    return sorted(folder.glob('ngu-canh-*.md')) if folder.is_dir() else []


def clear_context_files():
    for leftover in context_files():
        leftover.unlink()


def run_forced_file_route(lines, keep_file=False, help_text=HELP_NEW):
    cli, folder = fake_agy(lines, help_text=help_text)
    engine = engine_for(cli, str(folder), instructions='x' * 40000)
    route_env = {'NAOTA_AGY_PROMPT_DAI': 'file'}
    if keep_file:
        route_env['NAOTA_AGY_GIU_NGU_CANH'] = '1'
    with env_vars(**route_env):
        events = ask(engine)
    return events, folder, read_or_empty(folder, 'argv.txt').split('\x00')


OK_REPLY = as_lines({'role': 'assistant', 'content': 'ok'})

clear_context_files()
_, kept_folder, kept_argv = run_forced_file_route(OK_REPLY, keep_file=True)
kept = context_files()
# A hole that nearly shipped: the context file is a COPY of the system prompt + MEMORY.md + the whole
# chat history. The first version wrote it inside the brain, whose git backup
# (`git_brain._backup_skip`) only blocks a fixed list and lets every other .md through. One sync
# landing while agy ran would commit and push that bundle to the user's remote, and git keeps blobs
# forever. Right next to it, `Memory/conversations/` is kept out of backups ON PURPOSE because it
# "may contain secrets".
check(
    'CANARY: file ngữ cảnh nằm NGOÀI brain (không lọt vào git backup của người dùng)',
    len(kept) == 1 and not str(kept[0]).startswith(str(kept_folder)),
    kept,
)
check(
    'và chứa nguyên vẹn system prompt',
    bool(kept) and 'x' * 40000 in kept[0].read_text(encoding='utf-8'),
)
check(
    'CANARY: mở quyền đọc thư mục đó bằng --add-dir (file không còn nằm trong cwd)',
    '--add-dir' in kept_argv and str(kept[0].parent) in kept_argv,
    kept_argv[:8],
)
# Two more layers against the same risk, in case the file is ever moved back inside the brain.
git_brain_source = (ROOT / 'server' / 'git_brain.py').read_text(encoding='utf-8')
check('CANARY: git backup chặn thư mục .naota-agy', '/.naota-agy/' in git_brain_source)
check('và .gitignore của brain cũng chặn', '\n.naota-agy/\n' in git_brain_source)

# Same class of risk elsewhere: the MCP config Naota writes into the brain holds `Bearer <hub
# token>` and ends in .json, and block 2 of the .gitignore re-allows EVERY .json file. Without a
# block the token goes straight to the user's backup remote, where git keeps it forever.
import git_brain as _gbm  # noqa: E402

for secret_path in (
    '.agents/mcp_config.json',
    '.antigravity/mcp.json',
    '.antigravity/settings.json',
    '.gemini/settings.json',
):
    check(
        f'CANARY: git backup chặn {secret_path} (chứa hub token)',
        _gbm._backup_skip(secret_path) is True,
    )
    top_folder = secret_path.split('/')[0] + '/'
    check(
        f'và .gitignore của brain cũng chặn {secret_path}',
        any(pattern in _gbm._GITIGNORE for pattern in (secret_path, top_folder)),
    )
check(
    'CANARY: nhưng KHÔNG chặn cả `.agents/` - thư mục đó còn chứa skill của brain',
    _gbm._backup_skip('.agents/skills/viet-email/SKILL.md') is False,
)

clear_context_files()
run_forced_file_route(OK_REPLY)
check(
    'CANARY: dọn sạch file ngữ cảnh sau khi chạy (không để lại bản sao ký ức)',
    not context_files(),
    context_files(),
)

# ORPHANED files are cleaned up too: after a kill -9 or a power cut no `finally` runs, and what is
# left behind is a copy of the user's memory, not some harmless temp file.
orphan = STATE_DIR / '.naota-agy' / 'ngu-canh-mocoi000000.md'
orphan.parent.mkdir(parents=True, exist_ok=True)
orphan.write_text('rác cũ', encoding='utf-8')
os.utime(orphan, (0, 0))
antigravity_cli._don_ngu_canh_cu(orphan.parent)
check('CANARY: file ngữ cảnh mồ côi quá hạn bị dọn', not orphan.exists())


def run_file_route_with(lines_for_path, help_text=HELP_NEW):
    """Run the file route with a fake that knows the exact context file name this turn wrote."""
    cli, folder = fake_agy([], help_text=help_text)
    engine = engine_for(cli, str(folder), instructions='x' * 40000)
    real_writer = antigravity_cli._viet_file_ngu_canh

    def write_then_rebuild_fake(cwd, content):
        written_path, shown_path = real_writer(cwd, content)
        replies = ''.join(f'print({line!r}, flush=True)\n' for line in lines_for_path(shown_path))
        Path(cli).write_text(script_head(help_text) + DRAIN_STDIN + replies, encoding='utf-8')
        return written_path, shown_path

    antigravity_cli._viet_file_ngu_canh = write_then_rebuild_fake
    try:
        with env_vars(NAOTA_AGY_PROMPT_DAI='file'):
            return ask(engine)
    finally:
        antigravity_cli._viet_file_ngu_canh = real_writer


def read_attempt(path, status, output):
    """A flat-format read_file call on `path` and its result."""
    return as_lines(
        {
            'type': 'tool_use',
            'tool_name': 'read_file',
            'tool_id': 't1',
            'parameters': {'path': path},
        },
        {'type': 'tool_result', 'tool_id': 't1', 'status': status, 'output': output},
    )


GREETING = json.dumps({'role': 'assistant', 'content': 'Chào anh.'})

# Read SUCCEEDED: a tool result without an error naming the file means no warning, ever.
read_ok_events = run_file_route_with(
    lambda path: read_attempt(path, 'success', f'nội dung của {path}') + [GREETING]
)
check(
    'CANARY: model ĐỌC ĐƯỢC file thì KHÔNG dán cảnh báo oan',
    any_of_type(read_ok_events, 'final') and not warns_about_context_file(read_ok_events),
    read_ok_events,
)

# Read FAILED: the tool was called but its result reports an error (sandbox or permissions). The
# first version counted this as "read" because it only searched any event for the file name, so the
# safety net went blind exactly when it was needed.
read_failed_events = run_file_route_with(
    lambda path: read_attempt(path, 'error', 'permission denied') + [GREETING]
)
check(
    'CANARY: gọi tool nhưng đọc HỎNG (sandbox/quyền) -> phải nói ra, không tính là đã đọc',
    warns_about_context_file(read_failed_events),
    read_failed_events,
)

# The file was never touched: warn, with a different sentence (never tried vs tried and failed).
ignored_file_events = run_file_route_with(lambda path: [GREETING])
check(
    'CANARY: model lờ file ngữ cảnh -> cũng phải nói ra',
    warns_about_context_file(ignored_file_events),
    ignored_file_events,
)

# An old CLI without --output-format prints plain text, with no structured event to measure.
# Warning anyway while knowing nothing would tag every turn wrongly, which is also saying something
# false.
plain_cli_events = run_file_route_with(lambda path: ['Chào anh.'], help_text=HELP_OLD)
check(
    'CANARY: bản CLI không có stream-json -> KHÔNG đo được thì KHÔNG dán cảnh báo oan',
    any_of_type(plain_cli_events, 'final') and not warns_about_context_file(plain_cli_events),
    plain_cli_events,
)


# agy 1.x (measured on 1.4.12, 2026-11-04) emits `step_update` instead of `tool_result`. A successful
# file read looks like this; the previous version counted it as "tried and failed" and put a false
# warning on every turn.
def tool_step(path, state, output=None):
    tool_info = {'name': 'read_file', 'parameters': {'Path': path}}
    if output is not None:
        tool_info['output'] = output
    step = {
        'conversation_id': 'c1',
        'step_index': 2,
        'state': state,
        'step_type': 'tool',
        'tool_name': 'read_file',
        'tool_info': tool_info,
    }
    return json.dumps({'event': 'step_update', 'step_update': step})


RESULT_GREETING = json.dumps(
    {'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'Chào anh.'}}
)


def step_read(read_output):
    return lambda path: [
        tool_step(path, 'ACTIVE'),
        tool_step(path, 'DONE', read_output),
        RESULT_GREETING,
    ]


step_ok_events = run_file_route_with(step_read('120 lines, 40000 bytes'))
check(
    'CANARY: agy 1.x đọc ĐƯỢC file (step_update DONE) thì KHÔNG dán cảnh báo oan',
    any_of_type(step_ok_events, 'final') and not warns_about_context_file(step_ok_events),
    step_ok_events,
)

step_failed_events = run_file_route_with(step_read('Error: permission denied'))
check(
    'CANARY: agy 1.x đọc HỎNG (output báo lỗi) thì vẫn phải nói ra',
    warns_about_context_file(step_failed_events),
    step_failed_events,
)

missing_prompt = antigravity_cli._la_loi_thieu_prompt
check(
    "lỗi 'permission prompt required' KHÔNG bị đọc thành CLI chối stdin",
    not missing_prompt('Error: permission prompt required for run_command'),
)
check(
    "'Error: empty prompt' vẫn được nhận ra",
    missing_prompt('Error: empty prompt. Usage: agy --print "your prompt here"'),
)
check(
    "'-p took ... as its prompt' cũng được nhận ra",
    missing_prompt('Error: -p took "--input-format" as its prompt'),
)
with env_vars(NAOTA_AGY_PROMPT_DAI='stdin'):
    forced_route = antigravity_cli.duong_prompt_dai('/khong/co')
check(
    'ép stdin bằng env không còn ra công thức `-p ""` mà 1.4.12 chối',
    forced_route.startswith('stdin:') and forced_route != 'stdin:rong',
    forced_route,
)

# A CLI that takes stdin must use stdin and leave files alone: stdin keeps the prompt whole, while a
# file depends on the model choosing to open it.
stdin_cli, stdin_folder = fake_agy(OK_REPLY, help_text=HELP_NEW, echo_stdin=True)
stdin_engine = engine_for(stdin_cli, str(stdin_folder), instructions='y' * 40000)
with pretend_windows():
    stdin_events = ask(stdin_engine)
check(
    'CANARY: bản CLI nhận stdin thì đi stdin, không dựng file ngữ cảnh',
    not (stdin_folder / '.naota-agy').exists() and any_of_type(stdin_events, 'final'),
    stdin_events,
)

antigravity_cli._no_window = real_no_window


# Part 8b: a model that CARRIES its thinking level in its name dies on `--effort`.
# Seen mid-chat: two red bubbles and then "(không có nội dung trả về - thử lại hoặc đổi model)":
#
#     invalid model selection (--model "gemini-3.8-flash-medium" --effort "high"):
#     --model gemini-3.8-flash-medium conflicts with --effort=high
#     Antigravity CLI thoát với mã 1.
#
# `agy models` returns names with the thinking level already appended, so picking the model IS
# picking the level and agy forbids the flag on top. It is a hard failure: the CLI dies while
# parsing flags, before any model call, so EVERY turn on that model is lost until the user changes
# the model or lowers the depth.
HELP_WITH_EFFORT = HELP_NEW + '  --effort <level>   low, medium, high, xhigh\n'

effort_cli, _ = fake_agy([], help_text=HELP_WITH_EFFORT)
locked = engine_for(effort_cli, '/tmp', model='gemini-3.8-flash-medium', effort='high')
check(
    'CANARY: model đã khoá mức nghĩ thì dòng lệnh KHÔNG được có --effort',
    '--effort' not in locked._build_args('hỏi'),
    locked._build_args('hỏi'),
)
plain_model = antigravity_cli.AntigravityCLI(cwd='/tmp', model='claude-sonnet-4-6')
plain_model.cli_path = effort_cli
plain_model.effort = 'high'
check(
    'model thường thì vẫn truyền --effort như cũ (đừng vá quá tay)',
    '--effort' in plain_model._build_args('hỏi'),
    plain_model._build_args('hỏi'),
)


def fake_rejecting_effort(lines):
    """A fake that follows the real rule: refuse when `--effort` is present, answer otherwise.

    The argv of every run is APPENDED, so both the failed run and the retry can be inspected.
    """

    def build(folder):
        return (
            script_head(HELP_WITH_EFFORT)
            + f"open({str(folder / 'argv.txt')!r}, 'a').write('\\x00'.join(args) + '\\n')\n"
            + "if '--effort' in args:\n"
            + '    sys.stderr.write(\'invalid model selection (--model "m" --effort "high"): '
            + "--model m conflicts with --effort=high')\n"
            + '    sys.exit(1)\n'
            + print_lines(lines)
            + 'sys.exit(0)\n'
        )

    return install_fake(build, 'naota-fakeagy-eff-')


# A safety net for shapes NOT measured yet: a model without a level suffix that the CLI still
# refuses (a model that cannot think, or a later agy with new rules). The CLI's own error is the
# signal: drop the flag and rerun RIGHT AWAY in this turn, so the user still gets an answer.
conflict_cli, conflict_folder = fake_rejecting_effort([GREETING])
conflict_engine = engine_for(conflict_cli, str(conflict_folder), model='model-la', effort='high')
conflict_events = ask(conflict_engine)
recorded_lines = (conflict_folder / 'argv.txt').read_text(encoding='utf-8').strip().splitlines()
runs = [line.split('\x00') for line in recorded_lines]
check(
    'CANARY: CLI báo xung đột --effort -> chạy lại KHÔNG cờ, không để mất lượt chat',
    has_final(conflict_events, 'Chào anh.'),
    conflict_events,
)
check('lượt chạy lại đã bỏ hẳn --effort', len(runs) == 2 and '--effort' not in runs[1], runs)
check(
    'không bắn câu lỗi tiếng Anh của lượt hỏng ra cho người dùng',
    not any_of_type(conflict_events, 'error'),
    conflict_events,
)
check(
    'nhớ model đó trong phiên để lượt sau khỏi thử lại',
    antigravity_cli.model_khoa_effort('model-la'),
)

# An error that is NOT an effort conflict must still show, EXACTLY ONCE. The file route used to
# raise it twice (once on the spot, once in the final branch of `query`), so one incident showed
# two identical red bubbles, which is what users saw.
broken_cli, broken_folder = fake_agy([], exit_code=1, stderr='đứt cáp', help_text=HELP_NEW)
long_engine = engine_for(broken_cli, str(broken_folder), instructions='y' * 200000)  # file route
broken_events = ask(long_engine)
check(
    'CANARY: một sự cố chỉ hiện ĐÚNG MỘT bong bóng lỗi, không nhân đôi',
    len([e for e in broken_events if e['type'] == 'error']) == 1,
    broken_events,
)


# Part 8c: a TEMPORARY provider outage: wait a beat and ask again, do not kill the turn.
# Verbatim from agy before it exited with code 1:
#
#     failed to send message: ... Eligibility check failed: failed to get load code assist
#     response: UNAVAILABLE (code 503): The service is currently unavailable.
#
# A 503 means Google is having trouble, not a bad config. The API route (`engine.py`) has long
# waited and retried; the CLI route did not, so even a blink of 503 cost the whole turn.
ERROR_503 = (
    'failed to send message: send failed; already reported to the user: Eligibility '
    'check failed: failed to get load code assist response: UNAVAILABLE (code 503): '
    'The service is currently unavailable.'
)


def count_this_run(folder):
    """Script lines that bump a run counter kept in a file next to the fake."""
    return (
        f'counter = {str(folder / COUNTER_FILE)!r}\n'
        + 'runs = int(open(counter).read()) if os.path.exists(counter) else 0\n'
        + "open(counter, 'w').write(str(runs + 1))\n"
    )


def fake_failing_first(failures_before_success, lines, stderr=ERROR_503, help_text=None):
    """A fake that fails its first `failures_before_success` runs, then answers normally."""

    def build(folder):
        return (
            script_head(help_text or HELP_NEW, 'os')
            + count_this_run(folder)
            + f'if runs < {int(failures_before_success)}:\n'
            + f'    sys.stderr.write({stderr!r})\n'
            + '    sys.exit(1)\n'
            + print_lines(lines)
            + 'sys.exit(0)\n'
        )

    return install_fake(build, 'naota-fakeagy-503-')


def fake_tool_then_failure(tool_name, stderr):
    """A fake that reports one tool call (so the outside world was touched), then fails."""
    tool_line = json.dumps({'type': 'tool_use', 'tool_name': tool_name, 'tool_id': 't1'})

    def build(folder):
        return (
            script_head(HELP_NEW, 'os')
            + count_this_run(folder)
            + f'print({tool_line!r}, flush=True)\n'
            + f'sys.stderr.write({stderr!r})\n'
            + 'sys.exit(1)\n'
        )

    return install_fake(build, 'naota-fakeagy-503-')


def run_count(folder):
    return (folder / COUNTER_FILE).read_text()


real_retry_beats = antigravity_cli._NHIP_THU_LAI
antigravity_cli._NHIP_THU_LAI = (0.01, 0.01)  # the test should not sit through the real 8 s wait
try:
    # Fails ONCE and recovers: the user gets the answer and never sees the error.
    blip_cli, blip_folder = fake_failing_first(1, [GREETING])
    blip_events = ask(engine_for(blip_cli, str(blip_folder)))
    check(
        'CANARY: 503 chớp nhoáng -> tự hỏi lại, người dùng vẫn nhận câu trả lời',
        has_final(blip_events, 'Chào anh.'),
        blip_events,
    )
    check(
        'và KHÔNG bắn câu lỗi tiếng Anh của lượt gãy ra màn hình',
        not any_of_type(blip_events, 'error'),
        blip_events,
    )
    check(
        'đúng 2 lần chạy (1 gãy + 1 được), không thử lại thừa',
        run_count(blip_folder).strip() == '2',
        run_count(blip_folder),
    )

    # Fails FOREVER: once the beats run out, explain the AI side error plainly instead of dumping
    # six lines of English.
    down_cli, down_folder = fake_failing_first(99, [])
    down_message = error_text(ask(engine_for(down_cli, str(down_folder))))
    check(
        'gãy mãi thì thử đủ nhịp rồi mới thôi (1 + 2 lần)',
        run_count(down_folder).strip() == '3',
        run_count(down_folder),
    )
    check(
        'CANARY: câu báo nói rõ đây là lỗi PHÍA GOOGLE, không phải cấu hình của người dùng',
        'phía Google' in down_message and 'thử lại' in down_message,
        down_message[:200],
    )

    # Errors that waiting cannot fix are NEVER retried: three times slower and still broken.
    for reason, stderr_text in (
        ('chưa đăng nhập', 'Please run `agy` to login first'),
        ('hết hạn mức', 'RESOURCE_EXHAUSTED: quota exceeded'),
    ):
        lasting_cli, lasting_folder = fake_failing_first(99, [], stderr=stderr_text)
        ask(engine_for(lasting_cli, str(lasting_folder)))
        check(
            f'CANARY: {reason} thì KHÔNG thử lại (chạy đúng 1 lần)',
            run_count(lasting_folder).strip() == '1',
            run_count(lasting_folder),
        )

    # Once a tool has run, stop: a rerun would send the message, write the file or book the slot
    # TWICE.
    sender_cli, sender_folder = fake_tool_then_failure('zalo_send_message', ERROR_503)
    sender_engine = engine_for(sender_cli, str(sender_folder))
    ask(sender_engine)
    check(
        'CANARY: lượt đã chạy tool thì KHÔNG thử lại (không gửi tin hai lần)',
        run_count(sender_folder).strip() == '1',
        run_count(sender_folder),
    )
    sender_message = error_text(ask(sender_engine))
    check(
        'and its message does not claim retries that never ran',
        'đã tự thử lại' not in sender_message and 'không tự chạy lại' in sender_message,
        sender_message[:300],
    )

    # agy ending the turn at its own --print-timeout is not a Google outage (seen verbatim:
    # "[agy] print timeout after 15m0s with turn in progress; returning partial output").
    PRINT_TIMEOUT = (
        '[agy] print timeout after 15m0s with turn in progress; returning partial output'
    )
    check(
        "the print timeout is recognised as the turn's time cap",
        antigravity_cli._la_het_gio_luot(PRINT_TIMEOUT),
    )
    check(
        "CANARY: and is NOT treated as a temporary provider error (no retry, no 'Google' blame)",
        not antigravity_cli._la_loi_tam_thoi(PRINT_TIMEOUT),
    )
    check('a real 503 is still temporary', antigravity_cli._la_loi_tam_thoi(ERROR_503))
    capped_cli, capped_folder = fake_tool_then_failure('naota_write_file', PRINT_TIMEOUT)
    capped_message = error_text(ask(engine_for(capped_cli, str(capped_folder), timeout=900)))
    check(
        'the turn that hit the cap runs exactly once (running it again would redo its steps)',
        run_count(capped_folder).strip() == '1',
        run_count(capped_folder),
    )
    check(
        'CANARY: the message says the turn ran too long, names the cap and how to go on',
        '15 phút' in capped_message
        and 'làm tiếp' in capped_message
        and 'NAOTA_AGY_TIMEOUT' in capped_message,
        capped_message[:300],
    )
    check(
        'and does not blame Google or claim retries',
        'phía Google' not in capped_message and 'thử lại' not in capped_message,
        capped_message[:300],
    )
finally:
    antigravity_cli._NHIP_THU_LAI = real_retry_beats

antigravity_cli.find_antigravity_cli = real_find_cli


# Part 9: on an old kernel the SDK must run the machine's own `claude`, not the bundled Bun build.
# On a Synology DS916+ NAS (kernel 3.10.108) `_bundled/claude` is built with Bun, Bun needs the
# getrandom syscall (kernel 3.17 or later), and without it panics with `errno 38` and aborts. The
# SDK then raises "Command failed with exit code -6" while the Node `claude` in the same container
# works fine. Every kernel older than 3.17 is affected.
sdk_source = (ROOT / 'server' / 'claude_sdk_engine.py').read_text(encoding='utf-8')
check(
    'CANARY: đặt cli_path cho SDK (không thì SDK tự chọn bản Bun đóng gói)',
    "'cli_path' in fields" in sdk_source and "kw['cli_path']" in sdk_source,
)
check(
    'dùng tim_binary chứ không shutil.which (tiến trình nền trên macOS có PATH tối giản)',
    'tim_binary' in sdk_source.split("'cli_path' in fields")[1][:800],
)
check('CANARY: chặn PATH trỏ nhầm về chính binary đóng gói', "'_bundled' not in" in sdk_source)
check('có cửa thoát NAOTA_CLAUDE_CLI cho máy cài chỗ lạ', 'NAOTA_CLAUDE_CLI' in sdk_source)


print()
if failures:
    print(f'{len(failures)} test HỎNG: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả test antigravity_cli đã qua.')
