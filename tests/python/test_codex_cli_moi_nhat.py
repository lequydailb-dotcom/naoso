"""With more than one Codex CLI on the machine, NAOTA has to run the newest build.

    python tests/run.py codex_cli_moi_nhat

Codex itself reports which models exist, so an old binary hides the new ones without any
error. Every version answer below is invented; no real Codex install is touched.
"""

import _paths  # noqa: F401
import contextlib
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import claude_cli as cc  # noqa: E402

failures = []


def check(label, passed) -> None:
    print(f'{"ok   " if passed else "FAIL "}{label}')
    if not passed:
        failures.append(label)


def picks(expected_cli):
    return cc.find_codex_cli() == str(expected_cli)


class FakeInstall:
    """Placeholder CLI files in a temp folder, plus a version table the finder reads from."""

    def __init__(self, root):
        self.home = root / 'home'
        self.appdata = root / 'appdata'
        self.desktop = self.home / '.codex' / '.sandbox-bin' / 'codex.exe'
        self.npm = self.appdata / 'npm' / 'codex.cmd'
        self.on_path = self.home / 'path-codex'
        self.local = self.home / '.local' / 'bin' / 'codex'
        self.versions = {}

    def create_files(self, windows):
        files = [self.desktop, self.npm]
        if not windows:
            files.extend([self.on_path, self.local])
        for cli in files:
            cli.parent.mkdir(parents=True, exist_ok=True)
            cli.write_text('mock')

    def set_version(self, cli, version):
        self.versions[str(cli)] = version


@contextlib.contextmanager
def hooked_finder(install):
    """Point claude_cli at the fake install; patch() puts the real hooks and env back."""
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, {'APPDATA': str(install.appdata)}))
        stack.enter_context(patch.object(cc, '_home_dir', lambda: install.home))
        stack.enter_context(patch.object(cc, '_codex_version', install.versions.get))
        # The scenarios replace tim_binary themselves; this only restores it afterwards.
        stack.enter_context(patch.object(cc, 'tim_binary', cc.tim_binary))
        os.environ.pop('NAOTA_CODEX_BIN', None)
        yield


def run_windows(install):
    cc.tim_binary = lambda program: None  # nothing on PATH
    install.set_version(install.desktop, (0, 147, 0))
    install.set_version(install.npm, (0, 160, 0))
    check('an npm CLI that is newer beats the older Desktop one', picks(install.npm))

    install.set_version(install.desktop, (0, 161, 0))
    check('a Desktop CLI that is newer beats the npm one', picks(install.desktop))

    # When no version can be read, the finder falls back to its usual search order.
    install.versions.clear()
    check('unreadable versions keep the old candidate order', picks(install.desktop))

    install.npm.unlink()
    check('the only CLI left installed is the one used', picks(install.desktop))


def run_posix(install):
    cc.tim_binary = lambda name: str(install.on_path)
    install.set_version(install.on_path, (0, 153, 4))
    install.set_version(install.local, (0, 162, 1))
    check('a newer ~/.local CLI beats an outdated one on PATH', picks(install.local))

    install.set_version(install.on_path, (0, 163, 0))
    check('the PATH CLI stays chosen once it is the newest', picks(install.on_path))

    install.versions.clear()
    check('unreadable versions on POSIX keep PATH first', picks(install.on_path))

    install.local.unlink()
    install.set_version(install.on_path, (0, 153, 4))
    check('with no ~/.local CLI the PATH one is used', picks(install.on_path))

    # A path named in the environment wins whatever the versions say.
    pinned = install.home / 'custom-codex'
    pinned.write_text('mock')
    os.environ['NAOTA_CODEX_BIN'] = str(pinned)
    check('NAOTA_CODEX_BIN still has the final word', picks(pinned))


def main():
    windows = os.name == 'nt'
    with tempfile.TemporaryDirectory() as workdir:
        install = FakeInstall(Path(workdir))
        install.create_files(windows)
        scenarios = run_windows if windows else run_posix
        with hooked_finder(install):
            scenarios(install)
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
