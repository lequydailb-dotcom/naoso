"""Windows: the Claude Agent SDK must never receive npm's claude.cmd shim. Run by
hand or in CI:

    python tests/run.py claude_cmd_windows

Owner report, 2026-11-10: after an update every Claude turn failed with
"CLIConnectionError: Refusing to execute batch script '...\\npm\\claude.CMD'".
The SDK, which now updates itself within the 0.2.x line, will not launch a
.cmd/.bat as its CLI, and Naota was handing it whatever PATH found first, which
on a machine with `npm install -g` is the shim.

Covered: finding the native claude.exe from the shim (from the shim's text, from
the npm package layout, from the native installer), skipping the placeholder
stub, letting the SDK fall back to its bundled binary on a shim-only machine,
leaving other platforms alone, and routing both SDK call sites through one
helper.

No network access.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-cmdwin-')
os.environ.pop('NAOTA_CLAUDE_CLI', None)
os.environ.pop('NAOTA_CLAUDE_BIN', None)

import claude_cli as cc  # noqa: E402

_failed_names = []
CLAUDE_CODE_PKG = Path('node_modules') / '@anthropic-ai' / 'claude-code'


def check(name, cond) -> None:
    print(('  ok   ' if cond else '  FAIL ') + name)
    if not cond:
        _failed_names.append(name)


def real_sized_exe(path: Path) -> Path:
    """A file big enough to pass as the real claude.exe rather than the stub."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'wb') as out:
        out.truncate(cc._NATIVE_EXE_MIN_BYTES + 10)
    return path


def write_shim(
    folder: Path, body: str = '@ECHO off\r\nnode cli.js %*\r\n', name: str = 'claude.CMD'
) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    shim_path = folder / name
    shim_path.write_text(body, encoding='utf-8')
    return shim_path


def new_npm_folder() -> Path:
    return Path(tempfile.mkdtemp()) / 'npm'


def on_windows(flag: bool) -> None:
    cc._is_windows = lambda: flag


def path_finds(found) -> None:
    cc.tim_binary = lambda ten: found


saved_hooks = (cc._is_windows, cc._home_dir, cc.tim_binary, cc._duong_dan_tim_binary)
saved_path = os.environ.get('PATH')
fake_home = Path(tempfile.mkdtemp(prefix='naota-home-'))
cc._home_dir = lambda: fake_home
cc._duong_dan_tim_binary = lambda: ''
os.environ['PATH'] = ''
try:
    # Off Windows, nothing is rewritten.
    on_windows(False)
    unix_shim = write_shim(new_npm_folder())
    real_sized_exe(unix_shim.parent / 'claude.exe')
    check(
        'off Windows a .cmd path is returned untouched',
        cc.native_claude_exe(str(unix_shim)) == str(unix_shim),
    )

    on_windows(True)
    check(
        'is_batch_script: .CMD from PATHEXT, .bat, trailing dot',
        all(
            cc.is_batch_script(name) for name in (r'C:\a\claude.CMD', 'claude.bat', 'claude.cmd. ')
        ),
    )
    check('is_batch_script: an .exe is not one', not cc.is_batch_script(r'C:\a\claude.exe'))
    check(
        'a native path passes through',
        cc.native_claude_exe(r'C:\x\claude.exe') == r'C:\x\claude.exe',
    )
    check('None stays None', cc.native_claude_exe(None) is None)

    # Current npm layout: the shim itself names the executable.
    current_npm = new_npm_folder()
    current_shim = write_shim(
        current_npm,
        '@ECHO off\r\nSETLOCAL\r\n"%dp0%\\node_modules\\@anthropic-ai\\claude-code\\bin\\claude.exe"   %*\r\n',
    )
    current_exe = real_sized_exe(current_npm / CLAUDE_CODE_PKG / 'bin' / 'claude.exe')
    check(
        'executable named inside the shim is used',
        cc.native_claude_exe(str(current_shim)) == str(current_exe),
    )

    # Older shim that runs `node cli.js`, with the platform package next to it.
    older_npm = new_npm_folder()
    older_shim = write_shim(
        older_npm,
        '@ECHO off\r\n"%dp0%\\node.exe" "%dp0%\\node_modules\\@anthropic-ai\\claude-code\\cli.js" %*\r\n',
    )
    real_sized_exe(older_npm / 'node.exe')
    platform_exe = real_sized_exe(
        older_npm / 'node_modules' / '@anthropic-ai' / 'claude-code-win32-x64' / 'claude.exe'
    )
    check(
        'node.exe in the shim is never mistaken for the CLI; platform package is found',
        cc.native_claude_exe(str(older_shim)) == str(platform_exe),
    )

    # Only the placeholder stub exists; then the native installer's copy appears.
    stub_npm = new_npm_folder()
    stub_shim = write_shim(stub_npm)
    stub_exe = stub_npm / CLAUDE_CODE_PKG / 'bin' / 'claude.exe'
    stub_exe.parent.mkdir(parents=True)
    stub_exe.write_bytes(b'MZ stub')
    check(
        'shim only (stub exe): the shim is returned so direct spawns keep working',
        cc.native_claude_exe(str(stub_shim)) == str(stub_shim),
    )
    installer_exe = real_sized_exe(fake_home / '.local' / 'bin' / 'claude.exe')
    check(
        "native installer's ~/.local/bin/claude.exe wins over the shim",
        cc.native_claude_exe(str(stub_shim)) == str(installer_exe),
    )

    # What the SDK is actually handed.
    path_finds(str(stub_shim))
    check('SDK gets the native exe, never the shim', cc.claude_cli_for_sdk() == str(installer_exe))
    installer_exe.unlink()
    check(
        'shim-only machine: SDK gets no cli_path and falls back to its bundled claude.exe',
        cc.claude_cli_for_sdk() == '',
    )
    path_finds(str(current_shim))
    check(
        'find_claude_cli also prefers the native exe',
        cc.find_claude_cli() == str(current_exe) and cc.claude_cli_for_sdk() == str(current_exe),
    )
    os.environ['NAOTA_CLAUDE_CLI'] = str(current_shim)
    check(
        'NAOTA_CLAUDE_CLI pointing at a shim is upgraded too',
        cc.claude_cli_for_sdk() == str(current_exe),
    )
    os.environ['NAOTA_CLAUDE_CLI'] = r'C:\py\claude_agent_sdk\_bundled\claude.exe'
    check("the SDK's own _bundled binary is never passed back", cc.claude_cli_for_sdk() == '')
    os.environ.pop('NAOTA_CLAUDE_CLI')
    path_finds(None)
    check('no CLI at all gives an empty cli_path', cc.claude_cli_for_sdk() == '')

    # The pinned engine reads NAOTA_CLAUDE_CLI before anything else, so that is
    # the channel through which the fix reaches it.
    def engine_cli_path():
        """Mirrors what the pinned ClaudeSDK._options does to pick cli_path."""
        cc.use_native_claude_for_sdk()
        chosen = (os.environ.get('NAOTA_CLAUDE_CLI') or '').strip() or (
            cc.tim_binary('claude') or ''
        )
        return chosen if chosen and '_bundled' not in chosen.replace('\\', '/') else ''

    saved_bundled = cc._sdk_bundled_claude
    try:
        path_finds(str(current_shim))
        check('engine gets the native exe, not the shim', engine_cli_path() == str(current_exe))
        check("it is Naota's own value in the env", cc._SDK_CLI_ENV['set'] == str(current_exe))
        path_finds(str(current_exe))
        check(
            'PATH resolves a real exe again: Naota removes its own override',
            engine_cli_path() == str(current_exe) and 'NAOTA_CLAUDE_CLI' not in os.environ,
        )
        path_finds(str(stub_shim))
        bundled_exe = str(
            real_sized_exe(
                Path(tempfile.mkdtemp()) / 'claude_agent_sdk' / '_bundled' / 'claude.exe'
            )
        )
        cc._sdk_bundled_claude = lambda: bundled_exe
        check(
            'shim only: engine passes no cli_path, so the SDK runs its bundled claude.exe',
            engine_cli_path() == '' and os.environ.get('NAOTA_CLAUDE_CLI') == bundled_exe,
        )
        os.environ.pop('NAOTA_CLAUDE_CLI', None)
        cc._SDK_CLI_ENV['set'] = ''
        cc._sdk_bundled_claude = lambda: None
        check(
            'shim only and no bundled exe: nothing is invented (the SDK explains how to fix it)',
            engine_cli_path() == str(stub_shim) and 'NAOTA_CLAUDE_CLI' not in os.environ,
        )
        os.environ['NAOTA_CLAUDE_CLI'] = r'D:\tools\claude.exe'
        check(
            "a user's own NAOTA_CLAUDE_CLI executable is left alone",
            engine_cli_path() == r'D:\tools\claude.exe' and cc._SDK_CLI_ENV['set'] == '',
        )
        os.environ['NAOTA_CLAUDE_CLI'] = str(current_shim)
        check(
            "a user's NAOTA_CLAUDE_CLI naming a shim is upgraded",
            engine_cli_path() == str(current_exe),
        )
        os.environ.pop('NAOTA_CLAUDE_CLI', None)
        cc._SDK_CLI_ENV['set'] = ''
        on_windows(False)
        path_finds(str(current_shim))
        check(
            'off Windows the env is never touched',
            engine_cli_path() == str(current_shim) and 'NAOTA_CLAUDE_CLI' not in os.environ,
        )
        on_windows(True)
    finally:
        cc._sdk_bundled_claude = saved_bundled
        os.environ.pop('NAOTA_CLAUDE_CLI', None)
        cc._SDK_CLI_ENV['set'] = ''

    # Cross-check with the real SDK: what Naota hands over is not a batch script
    # by the SDK's own test.
    try:
        from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport as T
        import platform

        saved_system = platform.system
        platform.system = lambda: 'Windows'
        try:
            path_finds(str(current_shim))
            check(
                'SDK refuses the raw shim (the bug) and accepts what Naota now passes',
                T._is_windows_batch_cli(str(current_shim))
                and not T._is_windows_batch_cli(cc.claude_cli_for_sdk()),
            )
        finally:
            platform.system = saved_system
    except ImportError:
        print('  skip SDK cross-check (claude-agent-sdk too old or absent)')
finally:
    cc._is_windows, cc._home_dir, cc.tim_binary, cc._duong_dan_tim_binary = saved_hooks
    os.environ['PATH'] = saved_path or ''

# Both places that start the SDK go through the helper.
engine_src = (SERVER / 'claude_sdk_engine.py').read_text(encoding='utf-8')
voice_src = (SERVER / 'voice_brain.py').read_text(encoding='utf-8')
claude_cli_src = (SERVER / 'claude_cli.py').read_text(encoding='utf-8')
check(
    'chat engine (pinned source) reads NAOTA_CLAUDE_CLI before PATH',
    "os.environ.get('NAOTA_CLAUDE_CLI')" in engine_src and "'_bundled' not in" in engine_src,
)
before_factory = claude_cli_src.split('eng = ClaudeSDK(')[0][-600:]
check(
    'the one factory that builds ClaudeSDK applies the fix first',
    'use_native_claude_for_sdk()' in before_factory,
)
check('voice brain asks claude_cli_for_sdk', 'claude_cli_for_sdk()' in voice_src)

if _failed_names:
    print(f'\nFAIL {len(_failed_names)}: ' + ', '.join(_failed_names))
    sys.exit(1)
print('\nOK - test_claude_cmd_windows: all pass')
