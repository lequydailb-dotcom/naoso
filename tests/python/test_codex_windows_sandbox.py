"""On Windows Codex receives `windows.sandbox`, so `--sandbox workspace-write` can really write.

    python tests/run.py codex_windows_sandbox

The bug: without `[windows] sandbox` in config.toml, Codex on Windows silently turns
`workspace-write` into `read-only`. Every `auto` background job on a native Windows install
was unable to save its output and stopped as though waiting for the owner. Passing
`windows.sandbox="unelevated"` (no admin prompt) makes the session genuinely
`workspace-write`; the reporter confirmed it on codex-cli 0.162.1.

Checked here, with Windows simulated since CI runs on Linux:
  1. Windows with a sandbox: both the `codex exec` argv and the `codex app-server` argv
     carry the override
  2. full access (no sandbox): no override
  3. not Windows: no override, argv unchanged
  4. a `[windows] sandbox` already set in that Codex home's config.toml is respected (no
     override that would win over it)
"""

import _paths  # noqa: F401
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-codex-win-'))

import claude_cli  # noqa: E402
import codex_steer  # noqa: E402

fails = []
OVERRIDE = 'windows.sandbox="unelevated"'


def check(name, cond, extra='') -> None:
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        fails.append(name)


def has_override(argv):
    """True when argv contains the pair `-c windows.sandbox="unelevated"`."""
    return any(flag == '-c' and value == OVERRIDE for flag, value in zip(argv, argv[1:]))


def codex_home(config_text=None, prefix='naota-codex-win-home-'):
    home = Path(tempfile.mkdtemp(prefix=prefix))
    if config_text is not None:
        (home / 'config.toml').write_text(config_text, encoding='utf-8')
    return home


def make_cli(sandbox, home):
    cli = claude_cli.CodexCLI(cwd=tempfile.mkdtemp(prefix='naota-codex-win-cwd-'), tag='bg-test')
    cli.codex_home = str(home)
    cli.sandbox = sandbox
    cli.transport = 'ws'
    return cli


def app_server_argv(cli):
    return codex_steer._args(cli, None)


plain_home = codex_home('model = "gpt-5"\n')

with patch.object(claude_cli, '_windows', lambda: True):
    # 1. Sandboxed runs on Windows.
    writer = make_cli('workspace-write', plain_home)
    exec_argv = writer._build_args()
    serve_argv = app_server_argv(writer)
    check('1. codex exec carries windows.sandbox', has_override(exec_argv), exec_argv)
    check(
        '1. the override sits before the exec subcommand',
        has_override(exec_argv[: exec_argv.index('exec')]),
        exec_argv,
    )
    check('1. --sandbox workspace-write is still passed', 'workspace-write' in exec_argv, exec_argv)
    check('1. codex app-server carries windows.sandbox', has_override(serve_argv), serve_argv)
    check(
        '1. read-only gets it too',
        has_override(make_cli('read-only', plain_home)._build_args()),
    )

    # 2. No sandbox at all.
    unrestricted = make_cli(None, plain_home)
    check(
        '2. full access: no override',
        not has_override(unrestricted._build_args())
        and not has_override(app_server_argv(unrestricted)),
    )

    # 4. The user's own choice in config.toml wins.
    configured_home = codex_home(
        '[windows]\nsandbox = "elevated"\n', prefix='naota-codex-win-home2-'
    )
    respects_config = make_cli('workspace-write', configured_home)
    check(
        '4. config.toml choice kept (exec)',
        not has_override(respects_config._build_args()),
        respects_config._build_args(),
    )
    check(
        '4. config.toml choice kept (app-server)',
        not has_override(app_server_argv(respects_config)),
    )
    bare_home = codex_home(prefix='naota-codex-win-home3-')
    check(
        '4. no config.toml at all: override added',
        has_override(make_cli('workspace-write', bare_home)._build_args()),
    )

# 3. Linux and macOS are left alone.
with patch.object(claude_cli, '_windows', lambda: False):
    posix_cli = make_cli('workspace-write', plain_home)
    check('3. Linux/macOS: no override (exec)', not has_override(posix_cli._build_args()))
    check('3. Linux/macOS: no override (app-server)', not has_override(app_server_argv(posix_cli)))

if fails:
    raise SystemExit(f'{len(fails)} check(s) failed: {fails}')
print('all ok')
