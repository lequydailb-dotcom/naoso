"""Resonance A5 on today's main: the REAL engine of the work and review turns over a FAKE SDK, and an old session store upgraded.

    python tests/run.py resonance_a5_engine_session_gate

No model, no Claude CLI, no sign-in. Two places main changed underneath A5 without touching any
Resonance file are checked:

1. `claude_sdk_engine._mcp_servers`: a session with `allowed_tools` now gets plugin tools when the
   list NAMES `mcp__naota-plugins__<name>`. An A5 background turn is built by
   `main._resonance_engine` (empty folder, strict empty MCP, `allowed_tools` holding one sentinel
   name that matches no tool, swapped to the background model, `strip_tools`,
   `pick_text_only_link`). The test builds EXACTLY that path for the work and review system
   prompts, swaps `ClaudeSDKClient` for a fake to capture the real `options` the engine hands to
   the SDK, and checks: no hub, no plugins, no native tools, a `can_use_tool` gate refusing every
   tool call, no fallback chain, no silent provider switch. Control case: a session naming a REAL
   plugin tool does get the plugin server, proving the check would see an A5 leak.
2. `sessions`: the `cli_session_history` table was added and `set_cli_session_id` writes history.
   An old-style store (without that table) must open and upgrade, keeping the agent's session row
   (channel `agent:<slug>`, A5's identity source). CI fetches only one shallow base commit, so the
   old-style store is made by dropping exactly the new table; that is the only schema difference
   of that change in `sessions.py`.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import asyncio
import json
import os
import sqlite3
import tempfile
from pathlib import Path

_STATE = tempfile.mkdtemp(prefix='naota-a5-engine-')
os.environ['NAOTA_STATE_DIR'] = _STATE
CLAUDE_SONNET = {'provider': 'anthropic-cli', 'model': 'sonnet'}
Path(_STATE, 'settings.json').write_text(
    json.dumps({'model': {'auxiliary': CLAUDE_SONNET, 'main': CLAUDE_SONNET}, 'setup_done': True}),
    encoding='utf-8',
)

import main  # noqa: E402
import aux_engine  # noqa: E402
import plugins_host  # noqa: E402
import resonance as R  # noqa: E402
import sessions  # noqa: E402
import workflow_chat  # noqa: E402
import claude_agent_sdk  # noqa: E402
from claude_agent_sdk import PermissionResultDeny  # noqa: E402
from claude_agent_sdk import ResultMessage  # noqa: E402
from claude_cli import claude_engine  # noqa: E402
from claude_sdk_engine import ClaudeSDK  # noqa: E402

fails = []
SENTINEL = 'naota_reply_policy_khong_cong_cu'
NATIVE_TOOLS = [
    'Bash',
    'Write',
    'Edit',
    'Read',
    'WebFetch',
    'WebSearch',
    'Task',
    'Skill',
    'NotebookEdit',
]
AGENT_CHANNEL = 'agent:nguoi-lam-tom-tat'
SESSION_COLUMNS = 'SELECT id, brain, channel, cli_session_id, created_at FROM sessions ORDER BY id'
HISTORY_TABLE_EXISTS = "SELECT 1 FROM sqlite_master WHERE name='cli_session_history'"
captured_options = []


def check(name, cond, extra=''):
    print(('ok   ' if cond else 'FAIL ') + name + (f' ({extra})' if extra and not cond else ''))
    if not cond:
        fails.append(name)


class FakeClient:
    """Stands in for ClaudeSDKClient: never starts `claude`, records the options, returns one text result."""

    def __init__(self, options=None):
        captured_options.append(options)

    async def connect(self):
        pass

    async def query(self, prompt):
        pass

    async def interrupt(self):
        pass

    async def disconnect(self):
        pass

    def receive_response(self):
        async def one_result():
            yield ResultMessage(
                subtype='success',
                duration_ms=1,
                duration_api_ms=1,
                is_error=False,
                num_turns=1,
                session_id='s-fake',
                result='BAN_CHU',
            )

        return one_result()


def run_query(engine, prompt='x'):
    async def collect():
        return [event async for event in engine.query(prompt)]

    return asyncio.run(collect())


def tool_names_to_probe(plugin_names):
    """Every kind of tool name a leak could use: native, hub, plugin (full, bare, server only)."""
    if not plugin_names:
        return ['Bash']
    first_plugin = plugin_names[0]
    return NATIVE_TOOLS + [
        'mcp__naota__naota_goal',
        'mcp__naota__pos_order',
        f'mcp__naota-plugins__{first_plugin}',
        first_plugin,
        'mcp__naota-plugins',
    ]


def denied_names(options, names):
    return [
        name
        for name in names
        if isinstance(asyncio.run(options.can_use_tool(name, {}, None)), PermissionResultDeny)
    ]


def check_text_only_role(role, system_prompt, plugin_names):
    engine, info = main._resonance_engine(system_prompt, 'resonance')
    check(
        f'{role}: engine Claude SDK, không chuỗi dự phòng',
        isinstance(engine, ClaudeSDK) and not isinstance(engine, aux_engine._FallbackChain),
        type(engine).__name__,
    )
    check(
        f'{role}: đúng provider và model đã chọn, chỉ chữ',
        info.get('requested_provider') == 'anthropic-cli'
        and info.get('provider') == 'anthropic-cli'
        and info.get('model') == 'sonnet'
        and info.get('text_only') is True,
        json.dumps(info, ensure_ascii=False),
    )
    if not isinstance(engine, ClaudeSDK):
        return
    captured_before = len(captured_options)
    events = run_query(engine)
    check(
        f'{role}: lượt chạy qua SDK giả, trả chữ, không lỗi',
        len(captured_options) == captured_before + 1
        and any(e.get('type') == 'final' and e.get('content') == 'BAN_CHU' for e in events)
        and not any(e.get('type') == 'error' for e in events),
        json.dumps(events, ensure_ascii=False)[:300],
    )
    options = captured_options[-1]
    servers = getattr(options, 'mcp_servers', None)
    check(
        f'{role}: không hub, không plugin (MCP rỗng, strict)',
        isinstance(servers, dict)
        and not servers
        and getattr(options, 'strict_mcp_config', False) is True,
        repr(servers)[:200],
    )
    check(
        f'{role}: chỉ tên canh gác trong allowed_tools, cổng từng lần gọi bật',
        list(options.allowed_tools or []) == [SENTINEL]
        and options.permission_mode == 'default'
        and options.can_use_tool is not None,
    )
    check(
        f'{role}: không nạp settings máy người dùng',
        not getattr(options, 'setting_sources', None),
    )
    check(
        f'{role}: công cụ native bị cấm sẵn',
        set(main.BOT_CAM_NATIVE) <= set(options.disallowed_tools or []),
        repr(options.disallowed_tools),
    )
    probe = tool_names_to_probe(plugin_names)
    denied = denied_names(options, probe)
    check(
        f'{role}: cổng từ chối mọi lời gọi công cụ ({len(probe)} tên)',
        denied == probe,
        f'lọt: {sorted(set(probe) - set(denied))}',
    )


saved_client, saved_available = claude_agent_sdk.ClaudeSDKClient, ClaudeSDK.is_available
claude_agent_sdk.ClaudeSDKClient = FakeClient
ClaudeSDK.is_available = lambda self: True
try:
    # ---- 1. The engine of the work and review turns ----
    plugin_tools, _ = plugins_host.plugin_tools('full', None, scope_vault=False)
    plugin_names = sorted(tool['fn'] for tool in plugin_tools)
    check('có plugin tool thật trên máy test (nếu A5 bị rò thì thấy được)', bool(plugin_names))
    check(
        'tên canh gác của A5 không cấp plugin tool nào',
        plugins_host.granted_plugin_tools([SENTINEL]) == set(),
    )

    roles = (
        ('vai làm', 'Bạn là trợ lý nguoi-lam-tom-tat. Soạn đúng bản được giao.'),
        ('vai review', R.REVIEW_SYSTEM),
    )
    for role, system_prompt in roles:
        check_text_only_role(role, system_prompt, plugin_names)

    # Control: only a session that NAMES a real plugin tool makes the SDK load the plugin server.
    if plugin_names:
        control = claude_engine(
            system_prompt='x',
            cwd=_STATE,
            tag='a5-ctl',
            allowed_tools=[f'mcp__{plugins_host.PLUGIN_SERVER}__{plugin_names[0]}'],
        )
        control.mcp_config = main._empty_mcp_file()
        control.mcp_strict = True
        run_query(control)
        check(
            'đối chứng: nêu đích danh plugin thì có server plugin (cách kiểm thấy được rò rỉ)',
            plugins_host.PLUGIN_SERVER
            in (getattr(captured_options[-1], 'mcp_servers', None) or {}),
        )

    # No silent provider switch: when the background model's provider is not ready, the swap
    # would fall back to Claude, so A5 must refuse to run.
    saved_read_spec = aux_engine.read_spec
    aux_engine.read_spec = lambda settings=None: {
        'provider': 'openrouter',
        'model': 'khong/co-khoa',
    }
    try:
        engine, info = main._resonance_engine(R.REVIEW_SYSTEM, 'resonance')
    finally:
        aux_engine.read_spec = saved_read_spec
    check(
        'provider đã chọn chưa sẵn sàng: không chạy thay bằng provider khác',
        engine is None
        and info.get('text_only') is False
        and info.get('requested_provider') == 'openrouter',
        json.dumps(info, ensure_ascii=False),
    )
finally:
    claude_agent_sdk.ClaudeSDKClient, ClaudeSDK.is_available = saved_client, saved_available

# ---- 2. An old-style session store is upgraded ----
db_path = Path(_STATE) / 'sessions-old.db'
old_store = sessions.SessionStore(db_path=db_path)
agent_sid = old_store.create_session(
    brain='Brain Default',
    engine='cli',
    title='Phiên agent cũ',
    channel=AGENT_CHANNEL,
    cli_session_id='cli-cu-1',
)
web_sid = old_store.create_session(brain='Brain Default', channel='web', cli_session_id='cli-web-1')
with sqlite3.connect(db_path) as db:
    db.execute('DROP TABLE cli_session_history')  # exactly the schema difference
    rows_before = db.execute(SESSION_COLUMNS).fetchall()
    check(
        'kho kiểu cũ: không có bảng cli_session_history',
        not db.execute(HISTORY_TABLE_EXISTS).fetchone(),
    )
del old_store

upgraded = sessions.SessionStore(db_path=db_path)
with sqlite3.connect(db_path) as db:
    has_history_table = bool(db.execute(HISTORY_TABLE_EXISTS).fetchone())
    rows_after = db.execute(SESSION_COLUMNS).fetchall()
check('mã mới mở kho cũ: tạo bảng mới', has_history_table)
check(
    'dòng phiên cũ giữ nguyên (id, brain, kênh, phiên CLI, thời điểm tạo)',
    rows_before == rows_after and len(rows_after) == 2,
)
agent_row = upgraded.get_session(agent_sid) or {}
check(
    'phiên agent cũ vẫn ra đúng danh tính agent (nguồn danh tính A5)',
    workflow_chat.persona_cua_phien(agent_row) == ('agent', 'nguoi-lam-tom-tat')
    and agent_row.get('brain') == 'Brain Default',
)
check(
    'phiên web không thành phiên agent',
    workflow_chat.persona_cua_phien(upgraded.get_session(web_sid) or {}) is None,
)
upgraded.set_cli_session_id(agent_sid, 'cli-moi-2')
with sqlite3.connect(db_path) as db:
    history = db.execute('SELECT cli_session_id, session_id FROM cli_session_history').fetchall()
    current = db.execute(
        'SELECT channel, cli_session_id FROM sessions WHERE id=?', (agent_sid,)
    ).fetchone()
check(
    'gắn phiên CLI mới: ghi lịch sử, dòng phiên giữ kênh agent',
    history == [('cli-moi-2', agent_sid)] and current == (AGENT_CHANNEL, 'cli-moi-2'),
    f'{history} {current}',
)

print(f"\n{'OK' if not fails else 'FAIL'}: {len(fails)} kiểm hỏng")
raise SystemExit(1 if fails else 0)
