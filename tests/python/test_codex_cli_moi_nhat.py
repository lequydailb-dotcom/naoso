"""When several Codex CLIs are installed, NAOTA must pick the newest one.

    python tests/run.py codex_cli_moi_nhat

The model list comes from the CLI itself, so an outdated binary quietly hides new models.
Version lookups are faked here, which keeps the test away from any real Codex install.
"""

import _paths  # noqa: F401
import os
import sys
import tempfile
from pathlib import Path

import claude_cli as cc  # noqa: E402

_fails = []
ENV_NAMES = ('APPDATA', 'NAOTA_CODEX_BIN')


def check(name, condition) -> None:
    print(('ok   ' if condition else 'FAIL ') + name)
    if not condition:
        _fails.append(name)


def touch(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('mock')


def restore_env(saved):
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


def windows_cases(fake_versions, desktop_cli, npm_cli):
    cc.tim_binary = lambda name: None
    fake_versions[str(desktop_cli)] = (0, 147, 0)
    fake_versions[str(npm_cli)] = (0, 160, 0)
    check('newer npm CLI wins over older Desktop CLI', cc.find_codex_cli() == str(npm_cli))

    fake_versions[str(desktop_cli)] = (0, 161, 0)
    check('newer Desktop CLI wins over npm CLI', cc.find_codex_cli() == str(desktop_cli))

    # No version information at all: the built-in search order decides.
    fake_versions.clear()
    check(
        'unknown versions preserve the prior candidate order',
        cc.find_codex_cli() == str(desktop_cli),
    )

    npm_cli.unlink()
    check('a single installed CLI is selected', cc.find_codex_cli() == str(desktop_cli))


def posix_cases(fake_versions, home, on_path_cli, local_cli):
    cc.tim_binary = lambda name: str(on_path_cli)
    fake_versions[str(on_path_cli)] = (0, 153, 4)
    fake_versions[str(local_cli)] = (0, 162, 1)
    check('newer local CLI wins over stale PATH CLI', cc.find_codex_cli() == str(local_cli))

    fake_versions[str(on_path_cli)] = (0, 163, 0)
    check('newer PATH CLI remains selected', cc.find_codex_cli() == str(on_path_cli))

    fake_versions.clear()
    check(
        'unknown POSIX versions preserve PATH precedence',
        cc.find_codex_cli() == str(on_path_cli),
    )

    local_cli.unlink()
    fake_versions[str(on_path_cli)] = (0, 153, 4)
    check('PATH CLI works when no local CLI exists', cc.find_codex_cli() == str(on_path_cli))

    # An explicit path from the environment beats every version comparison.
    pinned_cli = home / 'custom-codex'
    pinned_cli.write_text('mock')
    os.environ['NAOTA_CODEX_BIN'] = str(pinned_cli)
    check('explicit CLI override remains authoritative', cc.find_codex_cli() == str(pinned_cli))


def main():
    with tempfile.TemporaryDirectory() as workdir:
        home = Path(workdir) / 'home'
        appdata = Path(workdir) / 'appdata'
        desktop_cli = home / '.codex' / '.sandbox-bin' / 'codex.exe'
        npm_cli = appdata / 'npm' / 'codex.cmd'
        on_path_cli = home / 'path-codex'
        local_cli = home / '.local' / 'bin' / 'codex'

        installed = [desktop_cli, npm_cli]
        if os.name != 'nt':
            installed += [on_path_cli, local_cli]
        for cli_path in installed:
            touch(cli_path)

        real_hooks = (cc._home_dir, cc.tim_binary, cc._codex_version)
        saved_env = {name: os.environ.get(name) for name in ENV_NAMES}
        fake_versions = {}
        cc._home_dir = lambda: home
        cc._codex_version = lambda path: fake_versions.get(path)
        os.environ['APPDATA'] = str(appdata)
        os.environ.pop('NAOTA_CODEX_BIN', None)
        try:
            if os.name == 'nt':
                windows_cases(fake_versions, desktop_cli, npm_cli)
            else:
                posix_cases(fake_versions, home, on_path_cli, local_cli)
        finally:
            cc._home_dir, cc.tim_binary, cc._codex_version = real_hooks
            restore_env(saved_env)
    return 1 if _fails else 0


if __name__ == '__main__':
    sys.exit(main())
