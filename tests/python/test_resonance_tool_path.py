"""Resonance: naota_goal must reach the brain by EXACTLY the route the prompt describes, on every engine.

    python tests/run.py resonance_tool_path

A real bug, found by checking the code after pilot 2: the hint in the system prompt said "if you
do not see the tool, look it up with naota_search_tools". On the Claude Code engine, plugins
travel through the in-process MCP "naota-plugins" and the hub is told to drop the plugin group
(X-Naota-No-Plugins), so naota_search_tools never returns naota_goal there. The hint was right for
every engine except the most used one.

This checks only the mechanics (registration, the list reaching the engine, the search route, the
user-message source). It does NOT prove the model will choose correctly; only a real pilot can
answer that. No model is called and real settings are never read.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-res-toolpath-')

import claude_agent_sdk  # noqa: E402
import claude_sdk_engine  # noqa: E402
import luot_dang_chay  # noqa: E402
import main  # noqa: E402
import mcp_hub  # noqa: E402
import plugins_host  # noqa: E402
import resonance_store as RS  # noqa: E402
import turn_context  # noqa: E402
import _resonance_agent as RA  # noqa: E402

_fails = []
IN_PROCESS_SERVER = 'naota-plugins'
FULL_GOAL_NAME = 'mcp__naota-plugins__naota_goal'
USER_WORDS = 'lời thật của người dùng'


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


def make_brain():
    folder = Path(tempfile.mkdtemp(prefix='brain-toolpath-')).resolve()
    (folder / 'Naota').mkdir()
    return str(folder)


# A1: "on" means the turn of an agent with Resonance enabled (turn context), no longer a brain switch.
BRAIN_ON = make_brain()
BRAIN_OFF = make_brain()
enabled_agent = RA.enable(RS.GoalStore(), BRAIN_ON)


def plugin_tool_names(vault):
    return {tool['fn'] for tool in plugins_host.plugin_tools('full', vault, scope_vault=False)[0]}


def in_agent_turn(action):
    with RA.turn(enabled_agent, 'sess-tp', 1, 'x', BRAIN_ON):
        return action()


def in_plain_turn(action):
    token = turn_context.bind(
        turn_context.make(
            'dashboard', chat_id='sess-plain', la_chu=True, session_id='sess-plain', message_id=1
        )
    )
    try:
        return action()
    finally:
        turn_context.reset(token)


# ---- 1. Registration follows the turn and the brain ----
check(
    'lượt của agent đã bật: plugin_tools có naota_goal',
    'naota_goal' in in_agent_turn(lambda: plugin_tool_names(BRAIN_ON)),
)
check(
    'lượt chat thường cùng brain: plugin_tools không có naota_goal',
    'naota_goal' not in in_plain_turn(lambda: plugin_tool_names(BRAIN_ON)),
)
check(
    'ngoài lượt (danh sách hub dùng chung), brain có agent bật: có naota_goal (chỉ gợi ý)',
    'naota_goal' in plugin_tool_names(BRAIN_ON),
)
check(
    'brain không có agent nào bật: không có naota_goal',
    'naota_goal' not in plugin_tool_names(BRAIN_OFF),
)
check('không biết brain: không có naota_goal', 'naota_goal' not in plugin_tool_names(None))

# ---- 2. The list reaching the Claude engine: in-process "naota-plugins", hub told to drop plugins ----
real_create_server = claude_agent_sdk.create_sdk_mcp_server
tool_descriptions_by_server = {}


def recording_create_server(name, tools=None, **kwargs):
    tool_descriptions_by_server[name] = {
        getattr(tool, 'name', None): getattr(tool, 'description', '') for tool in (tools or [])
    }
    return real_create_server(name, tools=tools, **kwargs)


mcp_config = Path(tempfile.mkdtemp(prefix='cfg-toolpath-')) / 'mcp.json'
hub_entry = {
    'type': 'http',
    'url': 'http://127.0.0.1:1/mcp/hub',
    'headers': {'X-Naota-Engine': 'claude'},
}
mcp_config.write_text(json.dumps({'mcpServers': {'naota': hub_entry}}), encoding='utf-8')


def claude_servers(vault):
    """Build the Claude engine's MCP servers; return (servers, naota-plugins tool descriptions)."""
    tool_descriptions_by_server.clear()
    claude = claude_sdk_engine.ClaudeSDK(cwd=vault or BRAIN_ON)
    claude.mcp_config = str(mcp_config)
    claude.naota_vault = vault
    servers = claude._mcp_servers()[0] or {}
    return servers, dict(tool_descriptions_by_server.get(IN_PROCESS_SERVER) or {})


claude_agent_sdk.create_sdk_mcp_server = recording_create_server
try:
    servers_on, described_on = in_agent_turn(lambda: claude_servers(BRAIN_ON))
    check('Claude: có server naota-plugins', IN_PROCESS_SERVER in servers_on)
    check('Claude: naota-plugins mang naota_goal', 'naota_goal' in described_on)
    check(
        'Claude: hub nhận X-Naota-No-Plugins=1',
        (servers_on.get('naota', {}).get('headers') or {}).get('X-Naota-No-Plugins') == '1',
    )
    _, described_off = claude_servers(BRAIN_OFF)
    check(
        'Claude, brain tắt: naota-plugins không mang naota_goal', 'naota_goal' not in described_off
    )
    _, described_unset = claude_servers(None)
    check(
        'Claude, chưa đặt naota_vault: không mang naota_goal (main._apply_mcp phải đặt)',
        'naota_goal' not in described_unset,
    )
finally:
    claude_agent_sdk.create_sdk_mcp_server = real_create_server


# ---- 3. Search route: the hub finds naota_goal with plugins (API/Codex), NOT on the Claude route ----
async def hub_search_finds_goal(include_plugins):
    _, route = await mcp_hub.discover_all(
        'full',
        vault_root=BRAIN_ON,
        include_plugins=include_plugins,
        include_ambient=not include_plugins,
        force_refresh=True,
        force_lazy=True,
    )
    found = await route[mcp_hub._LAZY_SEARCH]['call']({'query': 'naota_goal mục tiêu'})
    return 'naota_goal' in str(found)


check(
    'hub có plugin (engine API/Codex): naota_search_tools tìm ra naota_goal',
    asyncio.run(hub_search_finds_goal(True)),
)
check(
    'hub đường Claude (No-Plugins): naota_search_tools KHÔNG tìm ra naota_goal',
    not asyncio.run(hub_search_finds_goal(False)),
)

# ---- 4. The prompt names the right route per engine (the hint exists only in an enabled agent's turn) ----
prompt_on = in_agent_turn(lambda: main.build_system_prompt(BRAIN_ON))
prompt_off = main.build_system_prompt(BRAIN_OFF)
check(
    'lượt chat thường cùng brain: prompt không nhắc naota_goal',
    'naota_goal' not in in_plain_turn(lambda: main.build_system_prompt(BRAIN_ON)),
)
check(
    'prompt nêu ToolSearch kèm tên đầy đủ đúng server in-process',
    'ToolSearch' in prompt_on
    and FULL_GOAL_NAME in prompt_on
    and FULL_GOAL_NAME == f'mcp__{IN_PROCESS_SERVER}__naota_goal',
)
check('prompt vẫn nêu naota_search_tools cho engine khác', 'naota_search_tools' in prompt_on)
check(
    'prompt nêu đủ ranh giới: làm luôn, naota_task, naota_schedule, naota_goal',
    all(
        phrase in prompt_on
        for phrase in ('just do it', 'naota_task', 'naota_schedule', 'naota_goal op=create')
    ),
)
check(
    'brain tắt: prompt không nhắc naota_goal hay ToolSearch',
    'naota_goal' not in prompt_off and FULL_GOAL_NAME not in prompt_off,
)

# ---- 5. The tool descriptions that REALLY reach Claude (in-process server metadata), brain on and off ----
# A brain with Resonance off must get no new instructions: naota_task's description stays the
# same and never mentions naota_goal (review, P2). The boundary lives only in naota_goal's
# description and the hint line, both present only when on.
task_on = described_on.get('naota_task')
task_off = described_off.get('naota_task', '')
check(
    'naota_task: mô tả tới engine giống hệt nhau khi bật và khi tắt',
    bool(task_on) and task_on == described_off.get('naota_task'),
)
check(
    'naota_task: mô tả không nhắc naota_goal hay ranh giới Resonance',
    'naota_goal' not in task_off and 'hết trách nhiệm' not in task_off,
)
check('brain tắt: engine không nhận naota_goal', 'naota_goal' not in described_off)
goal_on = described_on.get('naota_goal', '')
check(
    'naota_goal (brain bật): nhắc sửa theo phản hồi và chỉ việc một lần sang naota_task',
    'sửa theo phản hồi' in goal_on and 'naota_task' in goal_on,
)

# ---- 6. The user-message source: the tool reads the brain's running turn ----
running_key = luot_dang_chay.bat_dau('web:sess-tp', BRAIN_ON, msg_id=11, user_text=USER_WORDS)
running = luot_dang_chay.doan_luot(BRAIN_ON) or {}
check(
    'lượt đang chạy: đúng phiên, id tin, lời người dùng',
    running.get('chat_id') == 'web:sess-tp'
    and int(running.get('msg_id') or 0) == 11
    and running.get('user_text') == USER_WORDS,
)
words_of = luot_dang_chay.loi_cua_luot
check(
    'A1: đọc lời theo ĐÚNG khoá (phiên, id tin) của ngữ cảnh lượt',
    words_of('web:sess-tp', 11, BRAIN_ON) == USER_WORDS
    and words_of('web:sess-tp', 12, BRAIN_ON) is None
    and words_of('web:khac', 11, BRAIN_ON) is None,
)
luot_dang_chay.ket_thuc(running_key)
check('hết lượt: không còn lượt để đoán', not luot_dang_chay.doan_luot(BRAIN_ON))
check('hết lượt: khoá chính xác cũng không còn', words_of('web:sess-tp', 11, BRAIN_ON) is None)

print(f"\n{'FAIL' if _fails else 'OK'}: {len(_fails)} lỗi")
raise SystemExit(1 if _fails else 0)
