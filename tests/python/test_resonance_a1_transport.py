"""Resonance A1, kiểm tích hợp trên đường chạy thật tới engine và tool; không model, không mạng.

    python tests/run.py resonance_a1_transport -v

1. P1-1, prompt mà engine thật sự nhận: chạy nguyên `websocket_endpoint` (một lượt chat dashboard)
   với engine API. Chỉ HTTP của nhà cung cấp là giả (`engine.httpx.AsyncClient`), còn vòng tool
   (`engine._cc_tool_loop`, `mcp_client.call_route`, hub, plugin) là thật. Ghi lại system prompt
   và danh sách tool gửi đi cho ba trường hợp: phiên trợ lý bật, phiên trợ lý tắt, chat thường.
2. Tool trên engine API: model giả gọi naota_goal trong hai lượt của hai trợ lý chạy xen kẽ; mỗi
   mục tiêu phải thuộc đúng trợ lý, đúng phiên, đúng tin.
3. Tool trên Claude SDK: server MCP chạy trong tiến trình (`ClaudeSDK._plugins_server`) được gọi
   qua bộ điều phối `CallToolRequest` của chính nó, cũng trong hai lượt xen kẽ.
4. P1-2, file trợ lý biến mất khi không có lượt chat: nhịp nền (`resonance.tick` với deps thật của
   main) không gọi engine, không đăng, không chốt đạt; sổ ghi missing; đổi tên tay hay đặt file lại
   vẫn bị chặn tới khi chủ xác nhận; `/goal-requests` cũng bị chặn.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os

# Vòng tool mặc định gọi model kiểu stream. File này kiểm vòng tool ở đường non-stream (client.post
# giả trả JSON), vẫn là đường dự phòng. Đường stream có test riêng: test_api_stream_vong.py.
os.environ['NAOTA_API_STREAM_TOOLS'] = '0'
import sys
import tempfile
import time
from pathlib import Path

_STATE = tempfile.mkdtemp(prefix='naota-resonance-a1x-')
os.environ['NAOTA_STATE_DIR'] = _STATE

import main  # noqa: E402
import engine  # noqa: E402
import resonance as R  # noqa: E402
import resonance_store as RS  # noqa: E402
import turn_context  # noqa: E402
import _resonance_agent as RA  # noqa: E402

RA.preapprove()  # A4: chủ dự án duyệt phạm vi ngay khi lập (D1), xem _resonance_agent.preapprove
from chat_runtime import ChatRuntime  # noqa: E402
from fastapi import WebSocketDisconnect  # noqa: E402

failures = []


def check(name, cond, info=None):
    suffix = '' if cond or info is None else f'  ({info})'
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        failures.append(name)


BRAIN = main._brain_key(str(Path(tempfile.mkdtemp(prefix='brain-a1x-')).resolve()))
OWNER = RS.Principal('owner', 'owner', BRAIN)
goal_store = main._resonance_store()
writer_agent = RA.enable(goal_store, BRAIN, 'viet-bai')
checker_agent = RA.enable(goal_store, BRAIN, 'kiem-tra')
RA.enable(goal_store, BRAIN, 'tat-san')
RA.disable(goal_store, BRAIN, 'tat-san')
sessions = main.get_store()
USER_TEXT = 'Em lo giúp anh bản hướng dẫn nhận hàng Docs/hd.md, sửa tới khi anh thấy dùng được.'
GOAL_PROPOSAL = {
    'op': 'create',
    'understanding': 'Bản hướng dẫn nhận hàng',
    'relevant_quote': 'Em lo giúp anh bản hướng dẫn nhận hàng',
    'criteria': [
        {
            'description': 'Có mục Lỗi hay gặp',
            'evaluator': 'artifact_contract',
            'params': {'path': 'Docs/hd.md', 'must_contain': ['Lỗi hay gặp']},
        }
    ],
    'horizon': {'kind': 'review', 'at_iso': '2027-01-20T09:00:00+07:00'},
    'stage': 'delivery',
    'mode': 'achieve',
}
USAGE = {'prompt_tokens': 1, 'completion_tokens': 1}

# ---- Engine API: chỉ HTTP của nhà cung cấp là giả ----
requests_seen = []  # mỗi request: system prompt, tên tool, đã có kết quả tool chưa, tin cuối


class FakeResponse:
    def __init__(self, data):
        self.status_code = 200
        self._data = data
        self.text = json.dumps(data)
        self.headers = {}

    def json(self):
        return self._data


def tool_call_response(call_index, name, args):
    call = {
        'id': f'call_{call_index}',
        'type': 'function',
        'function': {'name': name, 'arguments': json.dumps(args)},
    }
    return FakeResponse(
        {'choices': [{'message': {'content': '', 'tool_calls': [call]}}], 'usage': USAGE}
    )


class FakeProviderClient:
    """Đứng thay httpx.AsyncClient trong engine, trả lời kiểu OpenRouter.

    Lượt đầu "model" gọi naota_goal (hoặc tìm rồi chạy nó khi tool nạp lười), lượt sau trả chữ.
    Mỗi request ngủ một chút để hai lượt chat thật sự chạy xen nhau.
    """

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None):
        body = json or {}
        messages = body.get('messages') or []
        tool_names = [(tool.get('function') or {}).get('name') for tool in body.get('tools') or []]
        tool_messages = [m for m in messages if m.get('role') == 'tool']
        system_text = next((m.get('content') for m in messages if m.get('role') == 'system'), '')
        requests_seen.append(
            {
                'system': system_text,
                'tools': tool_names,
                'has_result': bool(tool_messages),
                'user': messages[-1].get('content') if messages else '',
            }
        )
        await asyncio.sleep(0.02)
        result_count = len(tool_messages)
        goal_was_found = any('naota_goal' in str(m.get('content') or '') for m in tool_messages)

        # Làm như model nghe theo dòng gợi ý: engine API nạp lười chỉ có tool lõi nên phải TÌM
        # naota_goal rồi CHẠY qua naota_run_tool; nếu tool có sẵn trong danh sách thì gọi thẳng.
        if 'naota_goal' in tool_names and not tool_messages:
            return tool_call_response(result_count, 'naota_goal', GOAL_PROPOSAL)
        if 'naota_search_tools' in tool_names and result_count == 0:
            return tool_call_response(
                result_count, 'naota_search_tools', {'query': 'naota_goal mục tiêu'}
            )
        if 'naota_run_tool' in tool_names and result_count == 1 and goal_was_found:
            return tool_call_response(
                result_count, 'naota_run_tool', {'name': 'naota_goal', 'args': GOAL_PROPOSAL}
            )
        last_output = tool_messages[-1].get('content') if tool_messages else ''
        reply = {'message': {'content': 'xong. ' + str(last_output)[:200]}}
        return FakeResponse({'choices': [reply], 'usage': USAGE})


class FakeSocket:
    cookies = {}

    def __init__(self, payload):
        self._pending = json.dumps(payload)
        self.sent = []

    async def accept(self):
        pass

    async def close(self, code=None):
        pass

    async def send_text(self, value):
        self.sent.append(json.loads(value))

    async def receive_text(self):
        if self._pending is None:
            raise WebSocketDisconnect()
        frame, self._pending = self._pending, None
        return frame


async def return_none(*args, **kwargs):
    return None


async def return_false(*args, **kwargs):
    return False


RUNTIME = ChatRuntime()
main._CHAT_RUNTIME = RUNTIME
main.cfgmod.gate_active = lambda: False
main._chat_provider = lambda _cfg: ('openrouter', 'api', 'test-key', 'test-model')
main._reasoning_level = lambda _cfg: 'off'
main.log_conversation = lambda *a, **k: None
main.usage_store.record = lambda *a, **k: None
engine.httpx.AsyncClient = FakeProviderClient
main._schedule_cancel_action = return_none
main.compaction.maybe_compact = return_false
main.learn_feature.enqueue = return_none


async def chat_turn(session_id, text):
    await main.websocket_endpoint(
        FakeSocket({'message': text, 'brain': BRAIN, 'session_id': session_id})
    )
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if RUNTIME.get_job(session_id) is None:
            return
        await asyncio.sleep(0.01)


def run_turns(*pairs):
    async def together():
        await asyncio.gather(*[chat_turn(sid, text) for sid, text in pairs])

    asyncio.run(together())


def new_session(channel):
    return sessions.create_session(brain=BRAIN, engine='test', model='test', channel=channel)


def user_messages(session_id):
    return [m for m in sessions.get_messages(session_id) if m['role'] == 'user']


def session_mentions(session_id, needle):
    return any(needle in (m.get('content') or '') for m in sessions.get_messages(session_id))


writer_sid = new_session('agent:viet-bai')
checker_sid = new_session('agent:kiem-tra')
off_sid = new_session('agent:tat-san')
plain_sid = new_session('web')

run_turns((writer_sid, USER_TEXT), (checker_sid, USER_TEXT))
writer_goals = list(goal_store.list_open(OWNER, session_id=writer_sid))
checker_goals = list(goal_store.list_open(OWNER, session_id=checker_sid))
writer_users = user_messages(writer_sid)
checker_users = user_messages(checker_sid)
opening_requests = [r for r in requests_seen if not r['has_result']]


def has_agent_hint(system):
    return (
        'naota_goal op=create' in system
        and 'Ba lối đúng' in system
        and 'Chỉ hai lối đúng' not in system
    )


check(
    "1 phiên trợ lý bật: prompt engine nhận có dòng gợi ý naota_goal và câu BA lối, không còn 'chỉ hai lối'",
    len(opening_requests) >= 2 and all(has_agent_hint(r['system']) for r in opening_requests),
    [r['system'][:80] for r in opening_requests],
)
search_followups = [
    r for r in requests_seen if r['has_result'] and 'naota_goal' in r['user'] + str(r)
]
check(
    '1 phiên trợ lý bật: engine API nạp lười tìm ra naota_goal bằng naota_search_tools',
    all(
        'naota_search_tools' in r['tools'] and 'naota_run_tool' in r['tools']
        for r in opening_requests
    )
    and search_followups,
)
check(
    '2 engine API, hai lượt xen kẽ: mỗi phiên một mục tiêu, đúng trợ lý và đúng tin',
    len(writer_goals) == 1
    and len(checker_goals) == 1
    and writer_goals[0].agent_key == writer_agent['agent_key']
    and checker_goals[0].agent_key == checker_agent['agent_key']
    and writer_goals[0].request_ref == R.message_ref(writer_sid, writer_users[-1]['id'])
    and checker_goals[0].request_ref == R.message_ref(checker_sid, checker_users[-1]['id']),
    ([g.agent_key for g in writer_goals], [g.agent_key for g in checker_goals]),
)
if writer_goals and checker_goals:
    results_kept_apart = session_mentions(writer_sid, writer_goals[0].id) and not session_mentions(
        checker_sid, writer_goals[0].id
    )
else:
    results_kept_apart = False
check('2 kết quả tool về đúng lượt của nó, không lẫn sang phiên kia', results_kept_apart)

requests_seen.clear()
run_turns((off_sid, USER_TEXT))
first_off = requests_seen[0] if requests_seen else None
check(
    '1 phiên trợ lý TẮT: prompt như trước A1 (chỉ hai lối, không gợi ý), danh sách tool đầu không có naota_goal, không mục tiêu',
    requests_seen
    and 'Chỉ hai lối đúng' in first_off['system']
    and 'naota_goal op=create' not in first_off['system']
    and 'naota_goal' not in first_off['tools']
    and not goal_store.list_open(OWNER, session_id=off_sid),
    first_off['system'][:80] if requests_seen else None,
)
requests_seen.clear()
run_turns((plain_sid, USER_TEXT))
check(
    '1 chat thường: không dòng gợi ý, danh sách tool đầu không có naota_goal, không lập mục tiêu',
    requests_seen
    and 'naota_goal op=create' not in requests_seen[0]['system']
    and 'naota_goal' not in requests_seen[0]['tools']
    and not goal_store.list_open(OWNER, session_id=plain_sid),
)

off_replies = [
    m.get('content') or '' for m in sessions.get_messages(off_sid) if m['role'] == 'assistant'
]
goal_replies = [text for text in off_replies if 'naota_goal' in text or 'Cộng hưởng' in text]
check(
    '1 phiên trợ lý TẮT: nếu model vẫn tìm và gọi naota_goal (danh sách tool của hub chỉ là gợi ý) thì '
    'tool trả ERROR agent_off, không ghi gì',
    not goal_store.list_open(OWNER, session_id=off_sid)
    and all('ERROR' in text and 'agent_off' in text for text in goal_replies),
)

# Engine gói thuê bao (Claude Code, Codex) dựng prompt trong subscription_prompt. Phiên trợ
# lý ở đó phải quay về legacy_prompt, nơi nhánh trợ lý gọi _agent_chat_prompt (đã kiểm ở
# trên qua engine API).
import ast  # noqa: E402

main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
WANTED_FUNCTIONS = ('legacy_prompt', 'subscription_prompt')
function_source = {
    node.name: ast.get_source_segment(main_source, node)
    for node in ast.walk(ast.parse(main_source))
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in WANTED_FUNCTIONS
}
check(
    '1 mọi nhánh engine của phiên trợ lý đi qua _agent_chat_prompt (gói thuê bao qua _legacy_system_prompt)',
    '_agent_chat_prompt(self.brain, slug, conv_sid=self.sid, skill_served=skill_served)'
    in function_source.get('legacy_prompt', '')
    and 'if self.persona:\n            return self.legacy_prompt(), None'
    in function_source.get('subscription_prompt', ''),
)

# ---- Claude SDK: server MCP trong tiến trình, gọi qua bộ điều phối của chính nó ----
import claude_sdk_engine  # noqa: E402
from mcp.types import CallToolRequest, CallToolRequestParams, ListToolsRequest  # noqa: E402

sdk_results = {}


def plugin_server():
    sdk = claude_sdk_engine.ClaudeSDK(cwd=BRAIN)
    sdk.naota_vault = BRAIN
    return sdk._plugins_server()['instance']


async def sdk_goal_turn(agent, slug, session_id, message_id):
    with RA.turn(agent, session_id, message_id, USER_TEXT, BRAIN, slug=slug):
        server = plugin_server()
        await asyncio.sleep(0.01)
        params = CallToolRequestParams(name='naota_goal', arguments=GOAL_PROPOSAL)
        request = CallToolRequest(method='tools/call', params=params)
        sdk_results[slug] = await server.request_handlers[CallToolRequest](request)


async def sdk_two_turns():
    await asyncio.gather(
        sdk_goal_turn(writer_agent, 'viet-bai', 'kA', 7),
        sdk_goal_turn(checker_agent, 'kiem-tra', 'kB', 7),
    )


asyncio.run(sdk_two_turns())
sdk_writer_goal = goal_store.find_by_key(OWNER, R.message_ref('kA', 7))
sdk_checker_goal = goal_store.find_by_key(OWNER, R.message_ref('kB', 7))
check(
    '3 Claude SDK, hai lượt xen kẽ qua server plugin thật: mỗi mục tiêu đúng trợ lý, đúng phiên, đúng tin',
    sdk_writer_goal is not None
    and sdk_checker_goal is not None
    and sdk_writer_goal.agent_key == writer_agent['agent_key']
    and sdk_checker_goal.agent_key == checker_agent['agent_key'],
)


async def sdk_plain_tool_names():
    plain_turn = turn_context.make(
        'dashboard', chat_id='plain', la_chu=True, session_id='plain', message_id=3
    )
    binding = turn_context.bind(plain_turn)
    try:
        server = plugin_server()
        listing = await server.request_handlers[ListToolsRequest](
            ListToolsRequest(method='tools/list')
        )
        return [tool.name for tool in listing.root.tools]
    finally:
        turn_context.reset(binding)


check(
    '3 Claude SDK, lượt chat thường: server plugin không có naota_goal',
    'naota_goal' not in asyncio.run(sdk_plain_tool_names()),
)

# ---- P1-2: file trợ lý mất khi không có lượt chat ----
engine_runs = {'n': 0}


class CountingEngine:
    max_wall_s = None

    def is_available(self):
        return True

    async def query(self, prompt):
        engine_runs['n'] += 1
        yield {'type': 'final', 'content': '# Hướng dẫn\n\n## Lỗi hay gặp\n\n- Thiếu phiếu\n'}


main._resonance_engine = lambda s, t='resonance': (
    CountingEngine(),
    {'provider': 'fake', 'text_only': True},
)
deliverable = Path(BRAIN) / 'Docs' / 'hd.md'
deliverable.unlink(missing_ok=True)
watched_goal = checker_goals[0] if checker_goals else sdk_checker_goal
# Nhả lịch mà lượt chat đã giữ cho mục tiêu này.
goal_store.finish_handoff(
    OWNER, watched_goal.id, watched_goal.revision, watched_goal.request_ref, None
)
checker_file = Path(BRAIN) / 'agents' / 'kiem-tra.md'
checker_file.unlink()
renamed_file = checker_file.with_name('kiem-tra-moi.md')


def tick_only_watched_goal():
    """Đẩy lịch của mọi mục tiêu khác ra rất xa, cho mục tiêu đang xét tới hạn, rồi chạy một nhịp."""
    import sqlite3

    with sqlite3.connect(str(goal_store.path)) as conn:
        conn.execute('UPDATE wakeups SET due_at=? WHERE goal_id!=?', (9e18, watched_goal.id))
        conn.execute(
            'UPDATE wakeups SET due_at=? WHERE goal_id=?', (time.time() - 1, watched_goal.id)
        )
    asyncio.run(R.tick(goal_store, time.time(), main._resonance_deps, limit=20))


def checker_status():
    return goal_store.agent_by_key(BRAIN, checker_agent['agent_key'])['status']


tick_only_watched_goal()
check(
    '4 file trợ lý bị xoá tay, không có lượt chat: nhịp nền KHÔNG gọi engine, không đăng, không chốt đạt',
    engine_runs['n'] == 0
    and not deliverable.exists()
    and goal_store.get(OWNER, watched_goal.id).status == 'active',
)
check(
    '4 sổ ghi missing, mục tiêu bị chặn vì agent_missing',
    checker_status() == 'missing'
    and goal_store.run_state(OWNER, watched_goal.id)['block_reason'] == 'agent_missing',
)
renamed_file.write_text('---\nname: Kiểm tra\n---\nđổi tên tay\n', encoding='utf-8')
tick_only_watched_goal()
check('4 đổi tên tay (file mang tên khác): vẫn chặn, engine không chạy', engine_runs['n'] == 0)
renamed_file.rename(checker_file)
tick_only_watched_goal()
check(
    '4 đặt file về đúng tên: vẫn chặn cho tới khi chủ dự án xác nhận',
    engine_runs['n'] == 0 and checker_status() == 'missing',
)
request_message = sessions.append_message(checker_sid, 'user', USER_TEXT)
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app, base_url='http://127.0.0.1:8080')
response = client.post(
    '/goal-requests',
    params={'brain': BRAIN},
    json={'message_ref': R.message_ref(checker_sid, request_message)},
)
check(
    '4 /goal-requests trên phiên của trợ lý đang missing trả 403',
    response.status_code == 403,
    response.status_code,
)
goal_store.agent_confirm(OWNER, checker_agent['agent_key'], True)
goal_store.wake_agent_goals(BRAIN, checker_agent['agent_key'])
tick_only_watched_goal()
check(
    '4 chủ xác nhận đúng trợ lý cũ: mục tiêu chạy lại theo quyền hiện có',
    engine_runs['n'] == 1 and deliverable.exists(),
)

if failures:
    print(f'\n{len(failures)} FAIL:', failures)
    sys.exit(1)
print('\nOK')
