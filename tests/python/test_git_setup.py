"""git comes before GitHub: Connect checks for git and installs it when the machine lacks it.

Run with: python tests/run.py git_setup
(no network, nothing installed: the install steps are fakes)

Covered:
  - a git that exists but is not on this process's PATH (installed after the server started) is
    found, and its folder is added to PATH so every later `git ...` works;
  - start() runs the install on a worker thread, reports installing, then ok with the version;
  - a failing step falls through to the next; when all fail the state is failed, carrying the
    tool's own last line;
  - a second start() during an install does not begin another one;
  - no install method on this machine (Linux without root or sudo) = nothing started,
    can_install false, and a command to run by hand;
  - the Git for Windows asset picker chooses the installer for the CPU, never the portable or
    MinGit builds;
  - the routes exist, and GitHub status and brain backup ask git_setup instead of a bare PATH
    lookup.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-gitsetup-'))

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import git_setup  # noqa: E402

failed_checks = []


def check(label, passed, detail=''):
    note = f'  ({detail})' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failed_checks.append(label)


def wait_for_install(limit=10.0):
    give_up_at = time.time() + limit
    while time.time() < give_up_at and git_setup.state()['install'] == 'installing':
        time.sleep(0.05)


def reset_install_job():
    with git_setup._LOCK:
        git_setup._JOB.update(
            install='idle', method='', wait_user=False, error='', version='', started=0.0
        )


def picked(assets, machine):
    return (git_setup.pick_asset(assets, machine) or {}).get('name')


# Pure logic: the Git for Windows asset picker.
RELEASE_ASSETS = [
    {'name': 'PortableGit-2.47.0-64-bit.7z.exe'},
    {'name': 'MinGit-2.47.0-64-bit.zip'},
    {'name': 'Git-2.47.0-64-bit.tar.bz2'},
    {'name': 'Git-2.47.0-arm64.exe'},
    {'name': 'Git-2.47.0-64-bit.exe'},
]
check('x64 gets the 64-bit installer', picked(RELEASE_ASSETS, 'AMD64') == 'Git-2.47.0-64-bit.exe')
check('ARM gets the arm64 installer', picked(RELEASE_ASSETS, 'ARM64') == 'Git-2.47.0-arm64.exe')
check(
    'a patch release name (2.47.0.2) still matches',
    picked([{'name': 'Git-2.47.0.2-64-bit.exe'}], 'x86_64') == 'Git-2.47.0.2-64-bit.exe',
)
check(
    'a release with no installer gives None',
    git_setup.pick_asset(RELEASE_ASSETS[:3], 'AMD64') is None,
)
installer_output = (
    'Downloading\r  ██████  30%\r  ██████████ 100%\nInstaller failed with exit code: 1618\n'
)
check(
    "an installer's progress bars do not hide its last real line",
    git_setup._tail(installer_output) == 'Installer failed with exit code: 1618',
)

check('the manual command is never empty', bool(git_setup.manual()))
check('the manual page is git-scm', git_setup.MANUAL_URL.startswith('https://git-scm.com/'))

if os.name == 'nt':
    print('SKIP: the fake-git part needs a POSIX shell script')
else:
    empty_path = tempfile.mkdtemp(prefix='nopath-')
    git_dir = Path(tempfile.mkdtemp(prefix='gitdir-'))
    fake_git = git_dir / 'git'

    def install_fake_git(version='9.9.9'):
        fake_git.write_text("#!/bin/sh\necho 'git version " + version + "'\n", encoding='utf-8')
        fake_git.chmod(fake_git.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    # A machine without git: nothing on PATH, nothing in the folders installers use.
    saved_path = os.environ.get('PATH', '')
    os.environ['PATH'] = empty_path
    git_setup._candidate_dirs = lambda: [str(git_dir)]
    check('no git anywhere: find() is empty', git_setup.find() == '' and not git_setup.available())

    # Installed after the server started: the file exists but PATH does not list it yet.
    install_fake_git()
    check(
        "a git outside PATH is found in the installers' folders", git_setup.find() == str(fake_git)
    )
    check(
        'its folder joins PATH for every later git call',
        str(git_dir) in os.environ['PATH'].split(os.pathsep),
    )
    check('version() reads `git --version`', git_setup.version() == '9.9.9')
    fake_git.unlink()
    os.environ['PATH'] = empty_path

    # start(): the first method fails, the second one installs.
    attempted = []

    def failing_method():
        attempted.append('bad')
        raise git_setup._Fail('E: Unable to locate package git')

    def working_method():
        attempted.append('good')
        time.sleep(0.3)
        install_fake_git('2.47.0')

    real_runner = git_setup._runner
    git_setup._runner = lambda method: {'bad': failing_method, 'good': working_method}[method]
    git_setup.plan = lambda: ['bad', 'good']
    reset_install_job()
    status = git_setup.start()
    check(
        'start() answers immediately with installing',
        status['install'] == 'installing' and not status['has_git'],
        status,
    )
    check(
        'a second start() during the install starts nothing new',
        git_setup.start()['install'] == 'installing',
    )
    wait_for_install()
    status = git_setup.state()
    check('a failing method falls through to the next one', attempted == ['bad', 'good'], attempted)
    check(
        'after the install: has_git, ok, with the version',
        status['has_git'] and status['install'] == 'ok' and status['version'] == '2.47.0',
        status,
    )
    check('no error once git exists', status['error'] == '')
    check(
        'start() with git present starts nothing',
        git_setup.start()['has_git'] and attempted == ['bad', 'good'],
        attempted,
    )

    # Every method fails: failed, with the tool's own last line.
    fake_git.unlink(missing_ok=True)
    os.environ['PATH'] = empty_path
    attempted.clear()
    git_setup.plan = lambda: ['bad']
    reset_install_job()
    git_setup.start()
    wait_for_install()
    status = git_setup.state()
    check(
        'every method failed: install=failed, no git',
        status['install'] == 'failed' and not status['has_git'],
        status,
    )
    check(
        "the error carries the installer's own line",
        'Unable to locate package git' in status['error'],
        status['error'],
    )
    attempted.clear()
    git_setup.start()
    wait_for_install()
    check('a failed install can be started again', attempted == ['bad'], attempted)

    # An unexpected exception in a step must not leave the job installing forever.
    def exploding_method():
        raise RuntimeError('boom')

    git_setup._runner = lambda method: exploding_method
    git_setup.plan = lambda: ['weird']
    reset_install_job()
    git_setup.start()
    wait_for_install()
    check(
        'an unexpected error ends as failed, not stuck installing',
        git_setup.state()['install'] == 'failed',
    )

    # No method on this machine: nothing starts, and the dashboard shows the manual command.
    git_setup.plan = lambda: []
    reset_install_job()
    status = git_setup.start()
    check(
        'no install method: nothing starts',
        status['install'] == 'idle' and not status['has_git'],
        status,
    )
    check(
        'no install method: can_install is false and there is a manual command',
        status['can_install'] is False and status['manual'],
        status,
    )

    # Linux runners: root calls the package manager directly; apt-get retries after `apt-get update`.
    commands = []

    def fake_run(argv, timeout=0, env=None):
        commands.append(list(argv))
        updated = any('update' in previous for previous in commands)
        if argv[-1] == 'git' and 'install' in argv and not updated:
            return 100, 'E: Unable to locate package git'
        if 'update' in argv:
            return 0, 'ok'
        install_fake_git()
        return 0, 'done'

    real_run, real_is_root = git_setup._run, git_setup._is_root
    git_setup._run = fake_run
    git_setup._is_root = lambda: True
    fake_git.unlink(missing_ok=True)
    git_setup._install_linux('apt-get')
    check(
        'apt-get: install, then update and install again when the package lists are missing',
        commands
        == [
            ['apt-get', 'install', '-y', 'git'],
            ['apt-get', 'update'],
            ['apt-get', 'install', '-y', 'git'],
        ],
        commands,
    )
    git_setup._is_root = lambda: False
    commands.clear()
    fake_git.unlink()

    def recording_run(argv, timeout=0, env=None):
        commands.append(list(argv))
        install_fake_git()
        return 0, ''

    git_setup._run = recording_run
    git_setup._install_linux('dnf')
    check(
        'not root: password-less sudo, never a prompt',
        commands and commands[0][:2] == ['sudo', '-n'],
        commands,
    )
    git_setup._run, git_setup._is_root, git_setup._runner = real_run, real_is_root, real_runner

    os.environ['PATH'] = saved_path


# The routes and their callers.
def server_source(*parts):
    return SERVER.joinpath(*parts).read_text(encoding='utf-8')


github_routes = server_source('routes', 'github.py')
check(
    'GET /github/git reports git_setup.state',
    "@api.get('/github/git')" in github_routes
    and "run_in_threadpool(_late('git_setup').state)" in github_routes,
)
check(
    'POST /github/git/install runs git_setup.start off the event loop',
    "@api.post('/github/git/install')" in github_routes
    and "run_in_threadpool(_late('git_setup').start)" in github_routes,
)
check(
    'GitHub status asks git_setup, which also sees a git installed after start-up',
    "'has_git': git_setup.available()" in server_source('github_repos.py'),
)
check('brain backup asks git_setup too', 'git_setup.available()' in server_source('git_brain.py'))
check('the module has no em dash', chr(0x2014) not in server_source('git_setup.py'))

print()
if failed_checks:
    print(f'{len(failed_checks)} FAILED: ' + ', '.join(failed_checks))
    sys.exit(1)
print('All git_setup tests passed.')
