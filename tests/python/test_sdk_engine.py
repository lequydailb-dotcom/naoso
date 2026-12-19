"""Kiểm engine Claude Agent SDK, phần chạy được mà không cần Claude CLI hay đăng nhập.

Chạy riêng: python tests/run.py sdk_engine

Nội dung:
- claude_engine luôn trả ClaudeSDK, dù NAOTA_CLAUDE_ENGINE đặt gì (nhánh CLI cũ đã gỡ).
- map_message đổi message của SDK thành đúng loại event mà phần còn lại của Naota đọc
  (text, tool_call, tool_result, final, kèm session_id, số token và chi phí).
- _permission_gate cho hoặc chặn từng lần gọi tool theo danh sách cho phép (có cả mẫu khớp),
  và ghi mỗi quyết định thành một dòng JSONL.
- Plugin chạy trong tiến trình, watchdog ba trần thời gian, luồng hội thoại bị mất, và system
  prompt dài đi qua file.
Chạy thật từ đầu tới cuối với CLI và tài khoản là việc kiểm tay, không nằm trong CI.
"""

from _paths import SERVER  # noqa: E402
import asyncio
import json
import os
import sys
from pathlib import Path
from tempfile import mkdtemp

os.environ.setdefault('NAOTA_STATE_DIR', mkdtemp(prefix='naota-sdktest-'))

failed = []


def check(label, passed):
    print(f'{"ok " if passed else "FAIL"} {label}')
    if not passed:
        failed.append(label)


# A) claude_engine chỉ còn dựng ClaudeSDK; lớp ClaudeCLI chạy bằng Popen đã bị xoá
os.environ.pop('NAOTA_CLAUDE_ENGINE', None)
import claude_cli  # noqa: E402
from claude_cli import claude_engine  # noqa: E402
import claude_sdk_engine  # noqa: E402
from claude_sdk_engine import ClaudeSDK, map_message  # noqa: E402

engine = claude_engine(system_prompt='x', cwd='.', tag='t', allowed_tools=['Read'], model='haiku')
check('factory: mặc định → ClaudeSDK', isinstance(engine, ClaudeSDK))
check(
    'factory: truyền đủ tham số',
    (engine.system_prompt, engine.allowed_tools, engine.model, engine.tag)
    == ('x', ['Read'], 'haiku', 't'),
)
os.environ['NAOTA_CLAUDE_ENGINE'] = 'cli'
check('factory: env=cli (đã gỡ) → vẫn ClaudeSDK', isinstance(claude_engine(), ClaudeSDK))
os.environ['NAOTA_CLAUDE_ENGINE'] = 'sdk-loops'
check(
    'factory: env=sdk-loops (đã gỡ) → vẫn ClaudeSDK',
    isinstance(claude_engine(tag='chat:abc12'), ClaudeSDK),
)
check('factory: class ClaudeCLI đã bị xoá hẳn', not hasattr(claude_cli, 'ClaudeCLI'))
os.environ.pop('NAOTA_CLAUDE_ENGINE', None)

# B) map_message: event ra phải giống hệt thứ engine CLI cũ từng phát
import claude_agent_sdk  # noqa: E402
from claude_agent_sdk import (  # noqa: E402
    AssistantMessage,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)


def result_msg(session, result, subtype='success', is_error=False, **extra):
    fields = dict(duration_ms=1, duration_api_ms=1, num_turns=1)
    fields.update(extra)
    return ResultMessage(
        subtype=subtype, is_error=is_error, session_id=session, result=result, **fields
    )


events, session = map_message(SystemMessage(subtype='init', data={'session_id': 'abc123'}))
check('map: init → bắt session_id, không event', events == [] and session == 'abc123')

assistant = AssistantMessage(
    content=[
        TextBlock(text='xin chào'),
        TextBlock(text='   '),
        ToolUseBlock(id='t1', name='Read', input={'file_path': 'a.md'}),
    ],
    model='claude',
)
events, session = map_message(assistant)
check(
    'map: assistant → text + tool_call, bỏ text rỗng',
    events
    == [
        {'type': 'text', 'content': 'xin chào'},
        {'type': 'tool_call', 'name': 'Read', 'input': {'file_path': 'a.md'}, 'id': 't1'},
    ],
)

tool_results = UserMessage(
    content=[
        ToolResultBlock(tool_use_id='t1', content=[{'type': 'text', 'text': 'nội dung file'}]),
        ToolResultBlock(tool_use_id='t2', content='chuỗi thẳng ' + 'x' * 600),
    ]
)
events, _ = map_message(tool_results)
first_result = {
    'type': 'tool_result',
    'content': 'nội dung file',
    'tool_use_id': 't1',
    'is_error': False,
}
check(
    'map: tool_result list + str, clip 500',
    events[0] == first_result
    and events[1]['content'].startswith('chuỗi thẳng')
    and len(events[1]['content']) == 500,
)

usage = {
    'input_tokens': 10,
    'cache_read_input_tokens': 90,
    'cache_creation_input_tokens': 5,
    'output_tokens': 7,
}
done = result_msg(
    'sess9',
    'KQ',
    duration_ms=1234,
    duration_api_ms=1000,
    num_turns=2,
    total_cost_usd=0.05,
    usage=usage,
)
events, session = map_message(done)
final = events[0]
check(
    'map: final đủ trường như ClaudeCLI',
    session == 'sess9'
    and {k: final.get(k) for k in ('type', 'content', 'session_id', 'cost_usd', 'duration_ms')}
    == {
        'type': 'final',
        'content': 'KQ',
        'session_id': 'sess9',
        'cost_usd': 0.05,
        'duration_ms': 1234,
    }
    and (final.get('tokens_in'), final.get('tokens_out')) == (105, 7),
)

events, _ = map_message(UserMessage(content='chuỗi thuần không block'))
check('map: user content str → không event', events == [])

events, _ = map_message(result_msg('s2', None, subtype='error_during_execution', is_error=True))
check(
    'map: result LỖI + rỗng → error nói rõ lý do trước final',
    [e['type'] for e in events] == ['error', 'final']
    and 'error_during_execution' in events[0]['content']
    and events[1]['content'] == '',
)

events, _ = map_message(result_msg('s3', ''))
check(
    'map: result rỗng nhưng KHÔNG lỗi → không thêm error',
    [e['type'] for e in events] == ['final'],
)


# C) _permission_gate: mỗi lần gọi tool được xét riêng và ghi vào nhật ký


async def gate(eng, tool, args=None):
    return await eng._permission_gate(tool, args or {}, None)


async def whitelist_cases():
    eng = ClaudeSDK(tag='loop-test', allowed_tools=['Read', 'Glob', 'mcp__naota__pos_*'])
    read = await gate(eng, 'Read')
    write = await gate(eng, 'Write', {'file_path': 'x'})
    pos = await gate(eng, 'mcp__naota__pos_order')
    bash = await gate(eng, 'Bash', {'command': 'rm -rf'})
    check('gate: tool trong whitelist → allow', read.behavior == 'allow')
    check(
        'gate: tool ngoài whitelist → deny kèm lý do',
        write.behavior == 'deny' and 'Write' in write.message,
    )
    check('gate: pattern mcp__naota__pos_* khớp', pos.behavior == 'allow')
    check('gate: Bash bị chặn', bash.behavior == 'deny')


asyncio.run(whitelist_cases())
audit_file = claude_sdk_engine._AUDIT_PATH
audit_rows = []
if audit_file.exists():
    audit_rows = [json.loads(row) for row in audit_file.read_text(encoding='utf-8').splitlines()]
check(
    'audit: ghi đủ 4 quyết định JSONL',
    len(audit_rows) == 4
    and audit_rows[0]['allowed'] is True
    and audit_rows[1]['allowed'] is False
    and audit_rows[1]['tool'] == 'Write'
    and audit_rows[0]['tag'] == 'loop-test',
)

# C2) Mẫu dạng tiền tố như cờ --allowedTools của Claude CLI: "mcp__<server>" là mọi tool của
# server đó. Lỗi từng gặp: việc nền (kanban mcp-read, loop) nhận mẫu "mcp__naota" từ
# mcp_hub.allow_patterns(), nhưng gate dùng fnmatch nên mẫu đó không khớp
# "mcp__naota__naota_search_tools". Mọi tool MCP chạy nền đều bị từ chối ("user cancelled MCP
# tool call") và việc đó báo connector hỏng trong khi connector vẫn chạy tốt.


async def prefix_cases():
    eng = ClaudeSDK(tag='loop-prefix', allowed_tools=['Read', 'mcp__naota'])
    search = await gate(eng, 'mcp__naota__naota_search_tools')
    stats = await gate(eng, 'mcp__naota__pos_statistics')
    other = await gate(eng, 'mcp__khac__tool_x')
    lookalike = await gate(eng, 'mcp__naotafake__tool_x')
    check('gate: prefix mcp__naota khớp tool hub naota_search_tools', search.behavior == 'allow')
    check('gate: prefix mcp__naota khớp tool hub pos_statistics', stats.behavior == 'allow')
    check('gate: prefix KHÔNG khớp server khác', other.behavior == 'deny')
    check('gate: prefix KHÔNG khớp server tên gần giống (naotafake)', lookalike.behavior == 'deny')
    check(
        'gate: deny tool MCP nói rõ connector KHÔNG hỏng (chống agent suy diễn OAuth chết)',
        other.behavior == 'deny'
        and 'KHÔNG hỏng' in other.message
        and 'rào quyền phiên nền' in other.message,
    )


asyncio.run(prefix_cases())

# D) Plugin chạy ngay trong tiến trình, còn hub được báo bỏ nhóm plugin của nó
import plugins_host  # noqa: E402


async def example_tool(args):
    return 'kq:' + str((args or {}).get('x', ''))


EXAMPLE_PLUGIN = (
    [
        {
            'fn': 'vd_tool',
            'server': 'naota',
            'name': 'vd_tool',
            'description': 'tool ví dụ',
            'schema': {'type': 'object', 'properties': {'x': {'type': 'string'}}},
        }
    ],
    {'vd_tool': {'call': example_tool}},
)
saved_plugin_api = (plugins_host.plugin_tools, plugins_host.has_tool_hooks)
# Hàm thật có thêm tham số chỉ-từ-khoá scope_vault; _plugins_server truyền scope_vault=False,
# nên bản giả phải nhận nó, không thì TypeError.
plugins_host.plugin_tools = lambda mode, vr, *, scope_vault=True: EXAMPLE_PLUGIN
plugins_host.has_tool_hooks = lambda vr: False
try:
    hub_config = Path(mkdtemp(prefix='sdk-mcp-')) / 'hub.json'
    hub_entry = {
        'type': 'http',
        'url': 'http://127.0.0.1:7777/hub/mcp',
        'headers': {'Authorization': 'Bearer t', 'X-Naota-Mode': 'full'},
    }
    hub_config.write_text(json.dumps({'mcpServers': {'naota': hub_entry}}), encoding='utf-8')

    chat = ClaudeSDK(tag='chat')
    chat.mcp_config = str(hub_config)
    chat.naota_mode = 'full'
    servers, _ = chat._mcp_servers()
    check(
        'phase3: có naota-plugins in-process',
        servers.get('naota-plugins', {}).get('type') == 'sdk',
    )
    check(
        'phase3: hub entry được gắn X-Naota-No-Plugins',
        servers['naota']['headers'].get('X-Naota-No-Plugins') == '1',
    )
    check(
        'phase3: file config gốc KHÔNG bị sửa',
        'X-Naota-No-Plugins' not in hub_config.read_text(encoding='utf-8'),
    )

    gated = ClaudeSDK(tag='loop', allowed_tools=['Read'])
    gated.mcp_config = str(hub_config)
    gated_servers, _ = gated._mcp_servers()
    check(
        'phase3: fork GATED không đấu plugin in-process (giữ cô lập)',
        'naota-plugins' not in (gated_servers or {}),
    )

    # Không có mcp_config (chưa nối gì) thì plugin trong tiến trình vẫn phải có.
    bare_servers, _ = ClaudeSDK(tag='chat')._mcp_servers()
    check(
        'phase3: không hub vẫn có plugin in-process',
        bare_servers and 'naota-plugins' in bare_servers,
    )

    check(
        'phase3: chat nạp settings máy (parity CLI)',
        getattr(chat._options(), 'setting_sources', None) == ['user', 'project', 'local'],
    )
    check(
        'phase3: fork gated KHÔNG nạp settings máy (allow-rule không che gate)',
        getattr(gated._options(), 'setting_sources', None) in (None, []),
    )
finally:
    plugins_host.plugin_tools, plugins_host.has_tool_hooks = saved_plugin_api

# E) Watchdog có ba trần. Chờ một tool chạy lâu không phải là treo, và chờ chữ đầu tiên cũng
# không phải là treo. Trần thứ ba đo khoảng lặng trước chữ đầu: hội thoại dài thì lượt đầu phải
# nạp lại cả ngữ cảnh nên lâu (người dùng từng báo "chat dài là dính 'Claude không phản hồi
# 180s'"). Còn đã có chữ rồi mà im thì vẫn cắt ở IDLE như trước, để chống treo vẫn có tác dụng.


def fake_client(stream=None, boom=None):
    class FakeClient:
        def __init__(self, options=None):
            pass

        async def connect(self):
            if boom is not None:
                raise boom

        async def query(self, prompt):
            pass

        async def interrupt(self):
            pass

        async def disconnect(self):
            pass

        def receive_response(self):
            if boom is not None:
                raise boom
            return stream()

    return FakeClient


def use_client(cls):
    claude_agent_sdk.ClaudeSDKClient = cls


async def collect(eng):
    return [event async for event in eng.query('x')]


def run_once():
    return asyncio.run(collect(ClaudeSDK(tag='wd-test')))


def kinds(events):
    return [e['type'] for e in events]


def errors_of(events):
    return [e for e in events if e['type'] == 'error']


async def slow_tool():
    yield AssistantMessage(content=[ToolUseBlock(id='t1', name='Bash', input={})], model='m')
    await asyncio.sleep(0.8)  # lâu hơn IDLE (0.3 giây) nhưng còn xa TOOL_IDLE (10 giây)
    yield UserMessage(content=[ToolResultBlock(tool_use_id='t1', content='xong')])
    yield result_msg('s1', 'OK')


async def silent_after_text():
    # Đã nói được một chữ rồi mới lặng: đó mới là treo thật, phải cắt ở IDLE.
    yield AssistantMessage(content=[TextBlock(text='đang nghĩ...')], model='m')
    await asyncio.sleep(0.8)
    yield result_msg('s-treo-giua', 'OK')


async def slow_first_word():
    # Lặng quá IDLE trước chữ đầu (đang nạp ngữ cảnh dài) nhưng chưa tới FIRST_IDLE: phải chạy
    # tới cuối bình thường. Đây chính là ca người dùng bị cắt oan.
    await asyncio.sleep(0.8)
    yield AssistantMessage(content=[TextBlock(text='xin lỗi để lâu')], model='m')
    yield result_msg('s-dau-lau', 'OK')


async def never_speaks():
    # Lặng quá cả FIRST_IDLE: vẫn phải cắt, không được treo mãi.
    await asyncio.sleep(3)
    yield result_msg('s-treo-dau', 'OK')


os.environ['NAOTA_CLAUDE_IDLE_TIMEOUT'] = '0.3'
os.environ['NAOTA_CLAUDE_TOOL_TIMEOUT'] = '10'
os.environ['NAOTA_CLAUDE_FIRST_TIMEOUT'] = '1.5'
real_client = claude_agent_sdk.ClaudeSDKClient
real_available = ClaudeSDK.is_available
ClaudeSDK.is_available = lambda self: True
try:
    use_client(fake_client(slow_tool))
    seen = kinds(run_once())
    check(
        'watchdog: tool chạy lâu hơn IDLE → KHÔNG bị chém oan, về đích final',
        'error' not in seen and 'final' in seen and 'tool_result' in seen,
    )

    use_client(fake_client(silent_after_text))
    errs = errors_of(run_once())
    check(
        'watchdog: ĐÃ có chữ rồi mới im → vẫn ngắt ở IDLE (giữ nguyên tác dụng chống treo)',
        len(errs) == 1 and 'rồi im' in errs[0]['content'],
    )

    use_client(fake_client(slow_first_word))
    seen = kinds(run_once())
    check(
        'watchdog: chờ chữ đầu lâu hơn IDLE nhưng dưới FIRST → KHÔNG chém oan (vụ chat dài)',
        'error' not in seen and 'final' in seen,
    )

    use_client(fake_client(never_speaks))
    errs = errors_of(run_once())
    check(
        'watchdog: im quá cả FIRST → vẫn ngắt, không để treo vô hạn',
        len(errs) == 1 and 'chưa trả lời gì' in errs[0]['content'],
    )
    check(
        'watchdog: thông báo chờ-chữ-đầu mách người dùng mở hội thoại mới',
        errs and 'Mở hội thoại mới' in errs[0]['content'],
    )

    # Giá trị 0 là tắt hẳn trần, và đó là mặc định của hai trần đo sự im lặng của model. Ca
    # thật: nhờ Naota viết một file .md dài, Naota soạn cả nội dung để đưa vào tool Write, suốt
    # lúc đó SDK không phát message nào, và lượt bị cắt ở giây thứ 180.
    os.environ['NAOTA_CLAUDE_IDLE_TIMEOUT'] = '0'
    os.environ['NAOTA_CLAUDE_FIRST_TIMEOUT'] = '0'
    use_client(fake_client(silent_after_text))
    seen = kinds(run_once())
    check(
        'watchdog: IDLE=0 thì im bao lâu cũng KHÔNG bị chém (soạn file dài)',
        'error' not in seen and 'final' in seen,
    )
    use_client(fake_client(never_speaks))
    seen = kinds(run_once())
    check(
        'watchdog: FIRST=0 thì chờ chữ đầu bao lâu cũng không bị chém',
        'error' not in seen and 'final' in seen,
    )

    # Trần chờ tool vẫn hoạt động khi hai trần kia đã tắt, vì nó canh một tiến trình con đang
    # chạy thật chứ không canh sự im lặng của model.
    os.environ['NAOTA_CLAUDE_TOOL_TIMEOUT'] = '0.3'
    use_client(fake_client(slow_tool))
    errs = errors_of(run_once())
    check(
        'watchdog: trần chờ tool vẫn ngắt được dù IDLE/FIRST đã tắt',
        len(errs) == 1 and 'Tool chạy quá' in errs[0]['content'],
    )

    # Việc nền vẫn có trần thời gian tổng, không thì loop hay Kanban có thể treo mãi.
    os.environ.pop('NAOTA_CLAUDE_TOOL_TIMEOUT', None)
    background = ClaudeSDK(tag='wd-fork')
    background.max_wall_s = 0.3
    # Luồng giả lặng 3 giây; trần tổng 0.3 giây, sàn chờ của watchdog là 1 giây, nên bị cắt
    # quanh giây thứ nhất.
    use_client(fake_client(never_speaks))
    errs = errors_of(asyncio.run(collect(background)))
    check(
        'watchdog: việc nền vẫn có trần wall-clock dù mọi trần im lặng đã tắt',
        len(errs) == 1 and 'wall-clock' in errs[0]['content'],
    )
finally:
    claude_agent_sdk.ClaudeSDKClient = real_client
    ClaudeSDK.is_available = real_available
    for name in (
        'NAOTA_CLAUDE_IDLE_TIMEOUT',
        'NAOTA_CLAUDE_TOOL_TIMEOUT',
        'NAOTA_CLAUDE_FIRST_TIMEOUT',
    ):
        os.environ.pop(name, None)

# E2) Luồng hội thoại bị mất lộ ra dưới dạng ngoại lệ. Claude Code 2.1.31x in "No conversation
# found with session ID" rồi thoát mã 1, nên SDK ném lỗi trước khi có ResultMessage. Hay gặp khi
# một chat chuyển sang tài khoản Claude thứ hai, vì luồng cũ nằm trong thư mục của tài khoản
# đầu. claude_warm phải gắn cờ `resume_failed` (để bên gọi mở luồng mới) thay vì trả nguyên
# "ProcessError"; claude_sdk_engine.py thì giữ y nguyên bản nguồn đã kiểm.
import claude_warm  # noqa: E402

LOST_ID = '3f1c2a9e-0000-4000-8000-123456789abc'


async def resume_with(session_id, stderr_line=''):
    eng = ClaudeSDK(tag='resume-test')
    eng.session_id = session_id
    if stderr_line:
        build_options = eng._options

        def options_then_stderr():
            built = build_options()
            eng._on_stderr(stderr_line)
            return built

        eng._options = options_then_stderr
    return eng, [event async for event in claude_warm.cold_query(eng, 'x')]


def lost_flags(events, as_bool=False):
    return [
        bool(e.get('resume_failed')) if as_bool else e.get('resume_failed')
        for e in errors_of(events)
    ]


ClaudeSDK.is_available = lambda self: True
try:
    use_client(
        fake_client(
            boom=Exception(
                'Command failed with exit code 1 (exit code: 1)\n'
                'Error output: Check stderr output for details'
            )
        )
    )
    eng, events = asyncio.run(
        resume_with(LOST_ID, f'No conversation found with session ID: {LOST_ID}')
    )
    check(
        'lost thread via exit 1 + stderr -> resume_failed event, not a raw SDK error',
        lost_flags(events) == [True]
        and not any('SDK engine' in str(e.get('content')) for e in events),
    )
    check('lost thread via exit 1 -> the dead session id is dropped', eng.session_id is None)

    use_client(
        fake_client(
            boom=Exception(
                'Claude Code returned an error result: '
                'No conversation found with session ID: abc (exit code: 1)'
            )
        )
    )
    _, events = asyncio.run(resume_with('abc'))
    check(
        'lost thread named in the exception itself (SDK 0.2.17x ResultError) -> resume_failed',
        lost_flags(events) == [True],
    )

    use_client(fake_client(boom=Exception('Command failed with exit code 1')))
    eng, events = asyncio.run(resume_with('abc'))
    check(
        'any other exit 1 stays a plain error and keeps the session id',
        lost_flags(events, as_bool=True) == [False] and eng.session_id == 'abc',
    )

    _, events = asyncio.run(resume_with(None, 'No conversation found with session ID: x'))
    check(
        'no session to resume -> never flagged as a lost thread',
        not any(e.get('resume_failed') for e in events),
    )
finally:
    claude_agent_sdk.ClaudeSDKClient = real_client
    ClaudeSDK.is_available = real_available

# F) System prompt dài được ghi ra file thay vì đặt lên dòng lệnh. Lỗi gốc: SDK truyền
# --append-system-prompt <prompt> qua argv; quá 32767 ký tự thì CreateProcess của Windows hỏng,
# FileNotFoundError hiện ra thành "Claude Code not found at ...\\_bundled\\claude.exe".
long_prompt = 'Bạn là Naota.\n' + ('- một dòng hướng dẫn dài để độn kích thước prompt. ' * 900)
big = ClaudeSDK(system_prompt=long_prompt, tag='t6')
big_options = big._options()
prompt_file = (getattr(big_options, 'extra_args', None) or {}).get('append-system-prompt-file')
check('options: prompt dài → dùng --append-system-prompt-file (đọc từ file)', bool(prompt_file))
check(
    'options: system_prompt preset KHÔNG kèm append inline (không lên argv)',
    isinstance(big_options.system_prompt, dict) and 'append' not in big_options.system_prompt,
)
check(
    'options: file tạm chứa ĐÚNG nội dung system prompt',
    bool(prompt_file) and Path(prompt_file).read_text(encoding='utf-8') == long_prompt,
)
check(
    'options: prompt dài vượt trần dòng lệnh Windows (chứng minh vì sao phải qua file)',
    len(long_prompt) > 32767,
)
big._cleanup_tmp()
check('options: dọn file tạm sau khi xong', bool(prompt_file) and not Path(prompt_file).exists())

# Bản SDK cũ chưa có extra_args: quay về cách đặt thẳng vào prompt (chỉ ổn với prompt ngắn).
option_fields = getattr(claude_agent_sdk.ClaudeAgentOptions, '__dataclass_fields__', {})
if 'extra_args' not in option_fields:
    short_options = ClaudeSDK(system_prompt='ngắn', tag='t6b')._options()
    check(
        'options(SDK cũ): fallback append inline',
        short_options.system_prompt.get('append') == 'ngắn',
    )

if not failed:
    print('\nOK - test_sdk_engine: tất cả pass')
else:
    print(f'\nFAIL - {len(failed)} test: {failed}')
    sys.exit(1)
