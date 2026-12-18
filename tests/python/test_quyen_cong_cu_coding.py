"""Which turns get to see the command-running tools.

    python tests/run.py quyen_cong_cu_coding

The table to keep, one check per row:

    ordinary chat                       no naota_run_command, no naota_terminal
    Coding at Plan (suggest)            no command tool at all
    Coding at Auto (auto)               naota_run_command (allowlist, no shell), no terminal
    Coding at Full                      naota_run_command + naota_terminal + naota_process
    Full, but a /plan turn (hub mode suggest)   no terminal

Also: main.py really hands the working folder to the hub for API engines (no code
did that before, so an API engine inside a Coding session could not read a single
repo file), and the hub's tool cache is split per session (a terminal keeps the
cwd, environment variables and background processes of ONE session)."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

tmp_root = tempfile.mkdtemp(prefix='naota-quyencd-')
os.environ['NAOTA_STATE_DIR'] = tmp_root

import mcp_hub  # noqa: E402
from coding_ctx import CodingToolContext  # noqa: E402

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


VAULT = Path(tmp_root) / 'brain'
WORKSPACE = Path(tmp_root) / 'du-an'
VAULT.mkdir(parents=True)
WORKSPACE.mkdir(parents=True)

COMMAND_TOOLS = {'naota_run_command', 'naota_terminal', 'naota_process'}
FILE_TOOLS = {'naota_edit_file', 'naota_search_files'}


def coding_context(permission, session_id):
    return CodingToolContext(
        session_id=session_id,
        workspace_root=str(WORKSPACE),
        workspace_roots=(str(WORKSPACE),),
        permission_mode=permission,
    )


def hub_tools(hub_mode, permission=None, session_id='p1'):
    """(tool specs, routes) of the hub at `hub_mode`; with `permission`, as seen from a
    Coding session at that permission level."""
    if permission is None:
        return mcp_hub._builtin_tools(hub_mode, str(VAULT))
    return mcp_hub._builtin_tools(
        hub_mode,
        str(VAULT),
        workspace_root=[str(WORKSPACE)],
        coding_ctx_cua_phien=coding_context(permission, session_id),
    )


def visible(hub_mode, permission=None):
    return set(hub_tools(hub_mode, permission)[1])


# ---- The permission table ----
expect('chat thường: không công cụ chạy lệnh nào', not (visible('full') & COMMAND_TOOLS))
expect(
    'Coding Plan: không công cụ chạy lệnh nào',
    not (visible('suggest', 'suggest') & COMMAND_TOOLS),
)
expect(
    'Coding Tự động: chỉ naota_run_command',
    visible('auto', 'auto') & COMMAND_TOOLS == {'naota_run_command'},
)
expect(
    'Coding Toàn quyền: có cả terminal và process',
    visible('full', 'full') & COMMAND_TOOLS == COMMAND_TOOLS,
)
expect(
    'Toàn quyền nhưng lượt /plan: không terminal',
    not (visible('suggest', 'full') & {'naota_terminal', 'naota_process'}),
)
expect(
    'mọi bậc đều có sửa và tìm file',
    all(
        FILE_TOOLS <= visible(hub_mode, permission)
        for hub_mode, permission in (('full', None), ('auto', 'auto'), ('full', 'full'))
    ),
)

# ---- The session terminal really runs through its route, and the hard block holds ----
coding_specs, coding_routes = hub_tools('full', 'full', session_id='p-chay')
if os.name != 'nt':
    run_terminal = coding_routes['naota_terminal']['call']
    output = asyncio.run(run_terminal({'command': 'echo xin-chao | tr a-z A-Z'}))
    expect('terminal qua hub chạy được pipe', 'XIN-CHAO' in output)
    output = asyncio.run(run_terminal({'command': 'sudo rm -rf /'}))
    expect(
        'terminal qua hub: chặn cứng vẫn chặn',
        output.startswith('ERROR') and 'chặn cứng' in output,
    )
else:
    print('bỏ qua: chạy terminal thật cần bash (Windows CI)')

# ---- Hub cache and lazy loading ----
hub_src = (SERVER / 'mcp_hub.py').read_text(encoding='utf-8')
expect(
    'khoá cache của hub có mã phiên Coding',
    "coding_session = getattr(coding_ctx_cua_phien, 'session_id', '')" in hub_src
    and "str(coding_session or '')" in hub_src,
)
expect(
    'terminal có trong nhóm hạt nhân (không bị giấu sau tìm kiếm)',
    {'naota_terminal', 'naota_process'} <= set(mcp_hub.CORE_TOOL_FNS),
)


def shown_names(specs, routes):
    shown, _hidden = mcp_hub._apply_lazy(specs, routes, force=True)
    return {spec['fn'] for spec in shown}


# Edit and search are core inside a Coding session but sit in the pool in ordinary chat
# (the token ceiling in test_prompt_budget leaves no room for them on EVERY turn).
coding_shown = shown_names(coding_specs, coding_routes)
chat_shown = shown_names(*hub_tools('full'))
expect('phiên Coding: sửa và tìm file luôn hiện thẳng', FILE_TOOLS <= coding_shown)
expect(
    'chat thường: sửa và tìm file nằm sau naota_search_tools',
    not (FILE_TOOLS & chat_shown) and 'naota_search_tools' in chat_shown,
)
expect('terminal ghi nhật ký kiểm toán', "'conn_id': 'naota-terminal'" in hub_src)

# ---- main.py wires the Coding session into the hub ----
main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
expect(
    'main truyền thư mục làm việc vào hub cho engine API',
    'workspace_root=list(work_ctx.workspace_roots)' in main_src
    and 'coding_ctx_cua_phien=work_ctx' in main_src,
)
expect(
    'đường chat dashboard truyền dòng phiên và mức quyền của phiên',
    'coding_row=_row0' in main_src and '_muc_quyen_luot_chat(_row0, user_message)' in main_src,
)
expect(
    'chỉ phiên trang Coding (kênh coding:) mới nhận ngữ cảnh Coding',
    'str(row.get("channel") or "").startswith("coding:")' in main_src,
)
expect(
    'phiên Coding chạy vòng tool với trần riêng',
    'engine.chay_trong_phien_coding(' in main_src,
)
expect(
    'xoá phiên thì dọn terminal và mốc',
    'coding_terminal.don_phien' in main_src and 'coding_checkpoint.don_phien' in main_src,
)

# ---- Coding has its own round limit and result size ----
import engine  # noqa: E402

LONG_RESULT = 'x' * 20_000


async def inside_coding_session(*probes):
    """Evaluate each probe inside engine.chay_trong_phien_coding and collect the values."""

    async def run_probes():
        for probe in probes:
            yield probe()

    return [value async for value in engine.chay_trong_phien_coding(run_probes)]


round_limit, clipped = asyncio.run(
    inside_coding_session(
        engine._max_tool_rounds,
        lambda: engine._clip_tool_result(LONG_RESULT, ten='naota_terminal'),
    )
)
expect('việc của chủ (Coding, chat, việc nền): trần mặc định 500 vòng', round_limit == 500)
expect(
    'tool tự phân trang (terminal, đọc file, web): 20.000 ký tự không bị cắt',
    len(clipped) == 20_000,
)
expect(
    'kết quả MCP vẫn cắt ở 8.000 kể cả trong phiên Coding',
    len(engine._clip_tool_result(LONG_RESULT, ten='pos_list_orders')) < 9_000,
)
expect('ngoài phiên Coding: vẫn 30 vòng', engine._max_tool_rounds() == 30)
expect('ngoài phiên Coding: vẫn cắt ở 8.000', len(engine._clip_tool_result(LONG_RESULT)) < 9_000)
expect(
    'nhắc chốt việc khi còn 10 vòng',
    engine._nhac_sap_het(489, 500) != '' and engine._nhac_sap_het(10, 500) == '',
)


def coding_round_limit_with(env_value):
    os.environ['NAOTA_MAX_TOOL_ROUNDS_CODING'] = env_value
    return asyncio.run(inside_coding_session(engine._max_tool_rounds))[0]


expect('NAOTA_MAX_TOOL_ROUNDS_CODING kẹp ở 2000', coding_round_limit_with('9999') == 2000)
expect(
    'NAOTA_MAX_TOOL_ROUNDS_CODING=0 là không đặt trần',
    coding_round_limit_with('0') == engine.KHONG_TRAN,
)
os.environ.pop('NAOTA_MAX_TOOL_ROUNDS_CODING', None)

print()
if failed_labels:
    print(f'THẤT BẠI {len(failed_labels)}: {failed_labels}')
    sys.exit(1)
print('OK - test_quyen_cong_cu_coding: tất cả pass')
