"""On Windows Codex is given `windows.sandbox`, so `--sandbox workspace-write` can write files.

    python tests/run.py codex_windows_sandbox

The fault: when config.toml has no `[windows] sandbox`, Codex on Windows quietly runs
`workspace-write` as `read-only`. On native Windows installs every `auto` background job could
not save what it made and stopped as if it were waiting for the owner. Adding
`windows.sandbox="unelevated"` (no admin prompt) gives a real `workspace-write` session, which
the reporter confirmed on codex-cli 0.162.1.

CI runs on Linux, so Windows is faked here. Checked:
  1. on Windows with a sandbox, the override is in both the `codex exec` argv and the
     `codex app-server` argv;
  2. with full access and no sandbox, it is left out;
  3. off Windows, it is left out and argv stays as it was;
  4. if the Codex home's config.toml already picks a `[windows] sandbox`, Naota adds nothing
     that would override that choice.
"""

import _paths  # noqa: F401
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-codex-win-'))

import claude_cli  # noqa: E402
import codex_steer  # noqa: E402

failures = []
SANDBOX_FLAG = 'windows.sandbox="unelevated"'


def check(label, passed, shown='') -> None:
    tail = f'  {str(shown)[:400]}' if shown and not passed else ''
    print(f'{"ok   " if passed else "FAIL "}{label}{tail}')
    if not passed:
        failures.append(label)


def carries_flag(argv):
    """True when `-c` is directly followed by the windows.sandbox value somewhere in argv."""
    pairs = zip(argv, argv[1:])
    return ('-c', SANDBOX_FLAG) in pairs


def new_codex_home(prefix, config=None):
    folder = Path(tempfile.mkdtemp(prefix=prefix))
    if config is not None:
        (folder / 'config.toml').write_text(config, encoding='utf-8')
    return folder


def codex_cli(sandbox, home):
    workdir = tempfile.mkdtemp(prefix='naota-codex-win-cwd-')
    cli = claude_cli.CodexCLI(cwd=workdir, tag='bg-test')
    cli.transport = 'ws'
    cli.codex_home, cli.sandbox = str(home), sandbox
    return cli


def server_argv(cli):
    return codex_steer._args(cli, None)


def running_on_windows(answer):
    return patch.object(claude_cli, '_windows', lambda: answer)


home_with_model = new_codex_home('naota-codex-win-home-', 'model = "gpt-5"\n')

with running_on_windows(True):
    # Sandboxed runs on Windows.
    writer = codex_cli('workspace-write', home_with_model)
    exec_argv = writer._build_args()
    before_exec = exec_argv[: exec_argv.index('exec')]
    check('1. codex exec gets windows.sandbox', carries_flag(exec_argv), exec_argv)
    check('1. the flag comes ahead of the exec subcommand', carries_flag(before_exec), exec_argv)
    check(
        '1. --sandbox workspace-write is passed as before',
        'workspace-write' in exec_argv,
        exec_argv,
    )
    app_argv = server_argv(writer)
    check('1. codex app-server gets windows.sandbox', carries_flag(app_argv), app_argv)
    check(
        '1. a read-only sandbox gets it as well',
        carries_flag(codex_cli('read-only', home_with_model)._build_args()),
    )

    # Full access, no sandbox.
    open_cli = codex_cli(None, home_with_model)
    check(
        '2. full access: no flag anywhere',
        not carries_flag(open_cli._build_args()) and not carries_flag(server_argv(open_cli)),
    )

    # A choice already made in config.toml wins.
    chosen_home = new_codex_home('naota-codex-win-home2-', '[windows]\nsandbox = "elevated"\n')
    chosen = codex_cli('workspace-write', chosen_home)
    check(
        '4. the config.toml choice stands (exec)',
        not carries_flag(chosen._build_args()),
        chosen._build_args(),
    )
    check('4. the config.toml choice stands (app-server)', not carries_flag(server_argv(chosen)))
    empty_home = new_codex_home('naota-codex-win-home3-')
    check(
        '4. with no config.toml the flag is added',
        carries_flag(codex_cli('workspace-write', empty_home)._build_args()),
    )

# Linux and macOS keep argv as it was.
with running_on_windows(False):
    other_os = codex_cli('workspace-write', home_with_model)
    check('3. Linux/macOS: no flag (exec)', not carries_flag(other_os._build_args()))
    check('3. Linux/macOS: no flag (app-server)', not carries_flag(server_argv(other_os)))

if failures:
    raise SystemExit(f'{len(failures)} check(s) failed: {failures}')
print('all ok')
