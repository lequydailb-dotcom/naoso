"""Plugins must see the RIGHT brain instead of quietly falling back to Brain Default.

    python tests/run.py plugin_vault

The bug: claude_sdk_engine._plugins_server called plugin_tools(mode, None), so every plugin
reached from Claude Code got PluginContext.vault_root = None. image-chatgpt hands
cctx.vault_root to image_gen._resolve_vault, which treats an empty value as "use
brains/Brain Default", so generated images were silently saved into the WRONG brain.

Covered:
- PluginContext keeps the vault_root it is given.
- plugin_tools(mode, vault) builds contexts carrying that vault (not None).
- _resolve_vault honours a real vault and only falls back when given nothing (the premise
  of the bug).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see _paths.py)
import inspect
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-pvault-'))

import plugins_host  # noqa: E402
import image_gen  # noqa: E402

_failures = []


def expect(label, passed):
    print(('ok  ' if passed else 'FAIL ') + label)
    if not passed:
        _failures.append(label)


BRAIN_DIR = tempfile.mkdtemp(prefix='naota-brain-that-')

# ---- 1. The premise: _resolve_vault falls back to Brain Default on an empty vault.
# If this ever goes red the fallback was fixed elsewhere and this test needs a rethink.
fallback = str(image_gen._resolve_vault(None))
expect('tiền đề: _resolve_vault(None) rơi về Brain Default', fallback.endswith('Brain Default'))
expect(
    'tiền đề: _resolve_vault(<vault thật>) tôn trọng vault',
    str(image_gen._resolve_vault(BRAIN_DIR)) == BRAIN_DIR,
)

# ---- 2. PluginContext keeps vault_root.
# Real signature: __init__(self, slug, source, plugin_dir, vault_root).
context = plugins_host.PluginContext(
    slug='thu-nghiem', source='bundled', plugin_dir=Path(BRAIN_DIR), vault_root=BRAIN_DIR
)
expect('ctx: giữ đúng vault_root được truyền', context.vault_root == BRAIN_DIR)
expect('ctx: data_dir là property, không phải field gán tay', isinstance(context.data_dir, Path))

# ---- 3. _load_all builds contexts that SEE the vault (where the bug lived).
# Check the real ctx of each loaded plugin (LoadedPlugin keeps it in __slots__), not the
# return type: `isinstance(tools, list)` would pass even with a vault-blind ctx.
loaded = plugins_host._load_all(BRAIN_DIR)['plugins']
expect('nạp: có ít nhất 1 plugin bundled để soi ctx', len(loaded) > 0)
expect(
    'ctx: MỌI plugin đã nạp thấy đúng brain (không None, không Brain Default)',
    all(plugin.ctx.vault_root == BRAIN_DIR for plugin in loaded),
)

# The bug reproduced: passing None leaves every ctx blind, exactly what the SDK path did.
loaded_blind = plugins_host._load_all(None)['plugins']
expect(
    'bug: _load_all(None) -> ctx.vault_root là None (tiền đề của lỗi lưu nhầm brain)',
    all(plugin.ctx.vault_root is None for plugin in loaded_blind),
)

# ---- 4. scope_vault=False: the ctx still sees the vault but vault-only plugins stay out.
plugin_tools_params = inspect.signature(plugins_host.plugin_tools).parameters
expect('plugin_tools: có tham số scope_vault', 'scope_vault' in plugin_tools_params)
expect(
    'plugin_tools: scope_vault mặc định True (giữ hành vi cũ cho hub)',
    plugin_tools_params['scope_vault'].default is True,
)

# ---- 5. Real behaviour: the SDK engine passes the brain it was GIVEN, never one guessed
# from cwd. The old _plugins_server derived vault_root from self.cwd, but chat runs with
# cwd = the project root (CLAUDE_CWD), not a brain folder, so vault_root was always None on
# the chat path. Spy on plugin_tools to capture what it really receives, rather than
# grepping the source (brittle, and it proves nothing about behaviour).
import claude_sdk_engine  # noqa: E402

captured = {}
real_plugin_tools = plugins_host.plugin_tools


def spy_plugin_tools(mode, vault_root=None, *, scope_vault=True):
    captured['mode'] = mode
    captured['vault_root'] = vault_root
    captured['scope_vault'] = scope_vault
    return [], {}  # no tools, so _plugins_server returns early; enough to read the arguments


plugins_host.plugin_tools = spy_plugin_tools
try:
    # Build the engine with a cwd that is NOT a brain, the same as chat's CLAUDE_CWD
    # (project root, no Naota/ at its top): the exact scene of the original bug.
    project_root = str(ROOT)
    expect(
        'tiền đề: cwd mô phỏng KHÔNG phải một brain (không có Naota/ ở gốc)',
        not (Path(project_root) / 'Naota').is_dir(),
    )

    engine = claude_sdk_engine.ClaudeSDK(cwd=project_root)
    engine.naota_vault = BRAIN_DIR  # _apply_mcp (main.py) sets this explicitly
    engine._plugins_server()
    expect(
        'hành vi: plugin_tools nhận đúng brain đã đặt qua naota_vault (không None)',
        captured.get('vault_root') == BRAIN_DIR,
    )

    # The main regression: non-brain cwd and no naota_vault yet (a fresh engine before
    # _apply_mcp ran) must give vault_root None. "Brain unknown" beats a wrong guess.
    fresh_engine = claude_sdk_engine.ClaudeSDK(cwd=project_root)
    captured.clear()
    fresh_engine._plugins_server()
    expect(
        'hồi quy: chưa đặt naota_vault -> vault_root None (không suy mù từ cwd)',
        captured.get('vault_root') is None,
    )
    expect(
        'hành vi: scope_vault vẫn False (không nạp plugin riêng-của-vault)',
        captured.get('scope_vault') is False,
    )
finally:
    plugins_host.plugin_tools = real_plugin_tools

# The cwd-guessing _brain_root was removed from the engine (main._brain_root at module level
# is the real source); a same-named method would only mislead readers.
expect(
    'SDK: đã xoá helper _brain_root suy-từ-cwd (trùng tên, vô dụng)',
    not hasattr(claude_sdk_engine.ClaudeSDK, '_brain_root'),
)


if _failures:
    print(f'\nFAIL - test_plugin_vault: {len(_failures)} lỗi: {_failures}')
    sys.exit(1)
print('\nOK - test_plugin_vault: tất cả pass')
