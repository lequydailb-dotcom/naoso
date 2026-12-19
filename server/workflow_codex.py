"""Chạy bước workflow bị giới hạn trên ChatGPT, việc ghi file giao cho hub có cổng kiểm làm."""

from __future__ import annotations

import json
import re

from claude_cli import CodexCLI, codex_sandbox_cho_mode

HEADER = 'X-Naota-Tool-Allowlist'
# Tool gốc của Claude Code -> tool tương ứng trên hub Naota.
_FILE_TOOLS = {
    'Read': ('naota_read_file',),
    'LS': ('naota_list_dir',),
    'Glob': ('naota_list_dir', 'naota_search_files'),
    'Grep': ('naota_search_files',),
    'Write': ('naota_write_file',),
    'Edit': ('naota_edit_file',),
    'WebFetch': ('naota_web_fetch',),
    'WebSearch': ('naota_web_search',),
}
_HUB_PREFIXES = ('mcp__naota__', 'mcp__naota-plugins__')
_SAFE_SERVER_NAME = re.compile(r'[A-Za-z0-9_-]+')
# Tắt mọi lối thoát native của Codex (shell, mạng, trình duyệt, máy tính, plugin...) cho tiến trình này.
_LOCKDOWN = (
    'features.shell_tool=false',
    'features.multi_agent=false',
    'features.plugins=false',
    'features.browser_use=false',
    'features.browser_use_external=false',
    'features.computer_use=false',
    'features.image_generation=false',
    'features.goals=false',
    'features.skill_mcp_dependency_install=false',
    'web_search="disabled"',
    'sandbox_workspace_write.network_access=false',
    'service_tier="default"',
)


def _hub_names_for(name: str) -> tuple:
    if name in _FILE_TOOLS:
        return _FILE_TOOLS[name]
    if name.startswith(_HUB_PREFIXES):
        return (name.split('__', 2)[2],)
    if name.startswith('mcp__') and len(name.split('__', 2)) == 3:
        return (name[len('mcp__') :],)
    raise ValueError('Restricted ChatGPT workflow cannot grant tool: ' + name)


def hub_allowlist(allowed):
    """Dịch danh sách tool được phép kiểu Claude, không bao giờ cấp một bộ điều phối không giới hạn."""
    granted = set()
    for item in allowed:
        granted.update(_hub_names_for(str(item)))
    return sorted(granted)


def _check_preconditions(extra_servers) -> None:
    if codex_sandbox_cho_mode('suggest') != 'read-only':
        raise ValueError('Restricted ChatGPT workflow requires the read-only Codex sandbox')
    if not all(_SAFE_SERVER_NAME.fullmatch(server) for server in extra_servers):
        raise ValueError(
            'Restricted ChatGPT workflow cannot safely disable an external MCP server name'
        )


def build(*, cwd, model, instructions, allowed, mode, apply_hub, extra_servers):
    """Không lùi về Claude, và không có lối ghi hay mạng native nào thoát khỏi danh sách tool đã cho."""
    _check_preconditions(extra_servers)
    names = hub_allowlist(allowed)
    cli = CodexCLI(cwd=cwd, tag='workflow', model=model, instructions=instructions)
    if not cli.is_available():
        raise ValueError('ChatGPT workflow requires the Codex CLI')
    apply_hub(cli, cwd)
    if not (cli.profile and cli.hub_turn):
        raise ValueError('Restricted ChatGPT workflow requires the Naota MCP Hub')
    import mcp_hub

    cli.sandbox = 'read-only'
    config = cli.extra_config
    mcp_hub.dat_codex_mode(config, mode)
    mcp_hub.dat_codex_hub_bat_buoc(config)
    mcp_hub.dat_codex_tat_app(config)
    allow_header = f'mcp_servers.naota.http_headers.{HEADER}={json.dumps(json.dumps(names))}'
    config += [*_LOCKDOWN, allow_header]
    # Cấu hình MCP lâu dài của chủ giữ nguyên. Server nằm ngoài hub có phân quyền chỉ bị tắt cho
    # đúng tiến trình workflow bị giới hạn này.
    config += [f'mcp_servers.{server}.enabled=false' for server in extra_servers]
    if all('*' not in name for name in names):
        config.append('mcp_servers.naota.enabled_tools=' + json.dumps(names))
    return cli
