"""The plugin system (plugins_host).

    python tests/run.py plugins_host

No pytest needed and no network: it relies on the plugins bundled in system/plugins/ plus
two tiny plugins written on the fly. STATE_DIR points at a temp folder so real state is
never touched.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see _paths.py)
import asyncio
import json
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-plugtest-')

import plugins_host  # noqa: E402


def tool_names(tools):
    return {tool['fn'] for tool in tools}


def available_tools(vault_root):
    """Tool names plugins provide at full access for `vault_root` (None = the hub path)."""
    return tool_names(plugins_host.plugin_tools('full', vault_root)[0])


def described(vault_root):
    return {entry['slug']: entry for entry in plugins_host.describe(vault_root)}


def write_plugin(plugin_dir, name, slug, tool_fn, description, tool_result):
    """Write a minimal enabled plugin registering one readonly tool."""
    os.makedirs(plugin_dir, exist_ok=True)
    with open(os.path.join(plugin_dir, 'plugin.yaml'), 'w', encoding='utf-8') as handle:
        handle.write(f'name: {name}\nslug: {slug}\nenabled: true\nmin_mode: readonly\n')
    with open(os.path.join(plugin_dir, 'plugin.py'), 'w', encoding='utf-8') as handle:
        handle.write(
            'def register(ctx):\n'
            f"    ctx.register_tool('{tool_fn}','{description}',"
            f"lambda a,c:'{tool_result}',min_mode='readonly')\n"
        )


def set_env(**values):
    """Set (str) or clear (None) environment variables, then drop cached plugin state."""
    for key, value in values.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    plugins_host.invalidate()


async def main():
    # 1) Bundled plugins are discovered with their default state.
    bundled = described(None)
    assert 'datetime-vn' in bundled and 'tool-audit' in bundled, sorted(bundled)
    assert bundled['datetime-vn']['enabled'] and bundled['datetime-vn']['loaded']
    assert bundled['tool-audit']['enabled'] is False

    # 2) datetime-vn's tools are offered and work.
    tools, route = plugins_host.plugin_tools('full', None)
    assert {'naota_now', 'naota_date_add'} <= tool_names(tools)
    assert 'naota_tool_stats' not in tool_names(tools)
    now = json.loads(await route['naota_now']['call']({}))
    assert now['tz'].startswith('Asia/Ho_Chi_Minh')
    shifted = json.loads(await route['naota_date_add']['call']({'days': 3, 'from': '2026-07-09'}))
    assert shifted['date'] == '2026-07-12', shifted

    # 3) min_mode is gated by the run mode.
    mode_ok = plugins_host._min_mode_ok
    assert mode_ok('readonly', 'suggest')
    assert not mode_ok('safe', 'suggest')
    assert mode_ok('safe', 'auto')
    assert not mode_ok('full', 'auto')
    assert mode_ok('full', 'full')

    # 4) Enabling tool-audit installs its hook, and the hook counts calls.
    assert plugins_host.set_enabled('tool-audit', True, None)['ok']
    assert plugins_host.has_tool_hooks(None)
    audited_tools, audited_route = plugins_host.plugin_tools('full', None)
    assert 'naota_tool_stats' in tool_names(audited_tools)
    hooked_now = plugins_host.wrap_with_hooks(
        'naota_now', audited_route['naota_now']['call'], 'full', None
    )
    await hooked_now({})
    await hooked_now({})
    stats = json.loads(await audited_route['naota_tool_stats']['call']({}))
    assert stats['total_calls'] >= 2, stats
    assert any(entry['tool'] == 'naota_now' for entry in stats['top']), stats

    # 5) A plugin can never shadow a core tool.
    assert 'naota_read_file' not in tool_names(audited_tools)
    # 6) Disabling it again removes its tool.
    plugins_host.set_enabled('tool-audit', False, None)
    assert 'naota_tool_stats' not in available_tools(None)

    # 7) User plugins load BY DEFAULT; NAOTA_ENABLE_USER_PLUGINS=false opts out.
    vault = tempfile.mkdtemp(prefix='naota-vault-')
    write_plugin(
        os.path.join(vault, 'plugins', 'demo-x'), 'Demo', 'demo-x', 'demo_ping', 'ping', 'pong'
    )
    set_env(NAOTA_ENABLE_USER_PLUGINS=None, NAOTA_ENABLE_VAULT_PLUGINS=None)
    assert 'demo_ping' in available_tools(vault), 'an enabled vault plugin did not load by default'
    assert described(vault)['demo-x']['gated'] is False

    set_env(NAOTA_ENABLE_VAULT_PLUGINS='false')  # the legacy alias still opts out
    assert 'demo_ping' not in available_tools(vault), 'opt-out through the old alias was ignored'
    assert described(vault)['demo-x']['gated'] is True

    set_env(NAOTA_ENABLE_USER_PLUGINS='true')  # the new name beats the legacy alias
    assert 'demo_ping' in available_tools(vault), 'NAOTA_ENABLE_USER_PLUGINS=true must win'
    os.environ.pop('NAOTA_ENABLE_USER_PLUGINS', None)

    # 8) A GLOBAL plugin (STATE_DIR/plugins) serves every brain, and also loads when
    #    vault_root is None (the Claude/Codex hub path).
    os.environ.pop('NAOTA_ENABLE_VAULT_PLUGINS', None)
    write_plugin(
        os.path.join(plugins_host.GLOBAL_DIR, 'demo-global'),
        'Demo Global',
        'demo-global',
        'demo_global',
        'g',
        'G',
    )
    set_env(NAOTA_ENABLE_USER_PLUGINS='false')
    assert 'demo_global' not in available_tools(None), 'global plugin ran despite the opt-out'
    global_entry = described(None)['demo-global']
    assert global_entry['source'] == 'user' and global_entry['gated'] is True

    # An empty value means "not set": loads by default, even with vault_root=None.
    set_env(NAOTA_ENABLE_USER_PLUGINS='')
    hub_tools = available_tools(None)
    other_brain_tools = available_tools(tempfile.mkdtemp())
    assert 'demo_global' in hub_tools, 'global plugin không thấy ở đường vault_root=None'
    assert 'demo_global' in other_brain_tools, 'global plugin không dùng được ở brain khác'

    print('OK - test_plugins_host: tất cả assertion pass')


if __name__ == '__main__':
    asyncio.run(main())
