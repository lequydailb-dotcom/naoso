"""git comes before GitHub: Connect checks for git and installs it on a machine without one.

    python tests/run.py git_setup      (no network, installs nothing: the install steps are fakes)

Covered:
  - a git that exists but is not on this process's PATH (installed after the server started) is
    found, and its folder joins PATH so every later `git ...` works;
  - start() installs on a worker thread, reports installing, then ok with the version;
  - a failed step falls through to the next; when all fail the state is failed with the tool's
    own last line;
  - a second start() during an install does not begin another one;
  - no install method on the machine (Linux without root or sudo) means nothing starts,
    can_install is false, and a command to run by hand is offered;
  - the Git for Windows asset picker takes the installer for the CPU, never the portable or MinGit
    builds;
  - the routes exist, and GitHub status and brain backup ask git_setup rather than a bare PATH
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

_failures = []


def expect(name, cond, detail=''):
    note = f'  ({detail})' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        _failures.append(name)


def wait_finished(limit=10.0):
    """Poll until the background install leaves the installing state (or time runs out)."""
    end = time.time() + limit
    while time.time() < end:
        if git_setup.state()['install'] != 'installing':
            return
        time.sleep(0.05)


def reset_job():
    with git_setup._LOCK:
        git_setup._JOB.update(
            install='idle', method='', wait_user=False, error='', version='', started=0.0
        )


def picked_name(release_assets, machine):
    return (git_setup.pick_asset(release_assets, machine) or {}).get('name')


# -- Pure: the Git for Windows asset picker --
RELEASE_ASSETS = [
    {'name': 'PortableGit-2.47.0-64-bit.7z.exe'},
    {'name': 'MinGit-2.47.0-64-bit.zip'},
    {'name': 'Git-2.47.0-64-bit.tar.bz2'},
    {'name': 'Git-2.47.0-arm64.exe'},
    {'name': 'Git-2.47.0-64-bit.exe'},
]
expect(
    'x64 takes the 64-bit installer',
    picked_name(RELEASE_ASSETS, 'AMD64') == 'Git-2.47.0-64-bit.exe',
)
expect(
    'ARM takes the arm64 installer', picked_name(RELEASE_ASSETS, 'ARM64') == 'Git-2.47.0-arm64.exe'
)
expect(
    'a patch release name (2.47.0.2) still matches',
    picked_name([{'name': 'Git-2.47.0.2-64-bit.exe'}], 'x86_64') == 'Git-2.47.0.2-64-bit.exe',
)
expect(
    'no installer in the release = None',
    git_setup.pick_asset(RELEASE_ASSETS[:3], 'AMD64') is None,
)
progress_output = (
    'Downloading\r  \u2588\u2588\u2588\u2588\u2588\u2588  30%\r'
    '  \u2588\u2588\u2588\u2588\u2588\u2588\u2588\u2588\u2588\u2588 100%\n'
    'Installer failed with exit code: 1618\n'
)
expect(
    "an installer's progress bars do not hide its last real line",
    git_setup._tail(progress_output) == 'Installer failed with exit code: 1618',
)

expect('the manual command is never empty', bool(git_setup.manual()))
expect('the manual page is git-scm', git_setup.MANUAL_URL.startswith('https://git-scm.com/'))

if os.name == 'nt':
    print('SKIP: the fake-git part needs a POSIX shell script')
else:
    empty_dir = tempfile.mkdtemp(prefix='nopath-')
    git_home = Path(tempfile.mkdtemp(prefix='gitdir-'))
    fake_git = git_home / 'git'

    def make_git(ver='9.9.9'):
        """Drop an executable shell script that answers `git --version` with `ver`."""
        fake_git.write_text("#!/bin/sh\necho 'git version " + ver + "'\n", encoding='utf-8')
        fake_git.chmod(fake_git.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    def no_git_anywhere():
        fake_git.unlink(missing_ok=True)
        os.environ['PATH'] = empty_dir

    def run_install(methods):
        git_setup.plan = lambda: list(methods)
        reset_job()
        git_setup.start()
        wait_finished()
        return git_setup.state()

    # A machine without git: nothing on PATH and nothing in the installers' usual folders.
    saved_path = os.environ.get('PATH', '')
    os.environ['PATH'] = empty_dir
    git_setup._candidate_dirs = lambda: [str(git_home)]
    expect('no git anywhere: find() is empty', git_setup.find() == '' and not git_setup.available())

    # Installed after the server started: the file exists, PATH does not list it yet.
    make_git()
    expect(
        "a git outside PATH is found in the installers' folders", git_setup.find() == str(fake_git)
    )
    expect(
        'its folder is added to PATH for every later git call',
        str(git_home) in os.environ['PATH'].split(os.pathsep),
    )
    expect('version() reads `git --version`', git_setup.version() == '9.9.9')
    fake_git.unlink()
    os.environ['PATH'] = empty_dir

    # start(): the first method fails and the second one installs.
    method_calls = []

    def failing_method():
        method_calls.append('bad')
        raise git_setup._Fail('E: Unable to locate package git')

    def working_method():
        method_calls.append('good')
        time.sleep(0.3)
        make_git('2.47.0')

    real_runner = git_setup._runner
    git_setup._runner = lambda m: {'bad': failing_method, 'good': working_method}[m]
    git_setup.plan = lambda: ['bad', 'good']
    reset_job()
    first = git_setup.start()
    expect(
        'start() answers at once with installing',
        first['install'] == 'installing' and not first['has_git'],
        first,
    )
    expect(
        'a second start() while installing starts nothing new',
        git_setup.start()['install'] == 'installing',
    )
    wait_finished()
    finished = git_setup.state()
    expect(
        'a failed method falls through to the next one',
        method_calls == ['bad', 'good'],
        method_calls,
    )
    expect(
        'after the install: has_git, ok, with the version',
        finished['has_git'] and finished['install'] == 'ok' and finished['version'] == '2.47.0',
        finished,
    )
    expect('no error once git is there', finished['error'] == '')
    expect(
        'start() with git present starts nothing',
        git_setup.start()['has_git'] and method_calls == ['bad', 'good'],
        method_calls,
    )

    # Every method fails: failed, carrying the tool's own last line.
    no_git_anywhere()
    method_calls.clear()
    failed = run_install(['bad'])
    expect(
        'all methods failed: install=failed, no git',
        failed['install'] == 'failed' and not failed['has_git'],
        failed,
    )
    expect(
        "the error carries the installer's own line",
        'Unable to locate package git' in failed['error'],
        failed['error'],
    )
    method_calls.clear()
    git_setup.start()
    wait_finished()
    expect('a failed install can be started again', method_calls == ['bad'], method_calls)

    # A step raising something unexpected must not leave the job installing forever.
    def exploding_method():
        raise RuntimeError('boom')

    git_setup._runner = lambda m: exploding_method
    expect(
        'an unexpected error ends as failed, not stuck installing',
        run_install(['weird'])['install'] == 'failed',
    )

    # No method on this machine: nothing starts and the dashboard offers a command to run by hand.
    git_setup.plan = lambda: []
    reset_job()
    idle = git_setup.start()
    expect(
        'no install method: nothing starts',
        idle['install'] == 'idle' and not idle['has_git'],
        idle,
    )
    expect(
        'no install method: can_install false, a manual command',
        idle['can_install'] is False and idle['manual'],
        idle,
    )

    # Linux runners: root runs the package manager directly; apt-get retries after an update.
    commands_run = []

    def fake_run(argv, timeout=0, env=None):
        commands_run.append(list(argv))
        updated = any('update' in command for command in commands_run)
        if argv[-1] == 'git' and 'install' in argv and not updated:
            return 100, 'E: Unable to locate package git'
        if 'update' in argv:
            return 0, 'ok'
        make_git()
        return 0, 'done'

    def record_and_install(argv, timeout=0, env=None):
        commands_run.append(list(argv))
        make_git()
        return 0, ''

    real_run = git_setup._run
    real_is_root = git_setup._is_root
    git_setup._run = fake_run
    git_setup._is_root = lambda: True
    fake_git.unlink(missing_ok=True)
    git_setup._install_linux('apt-get')
    apt_install = ['apt-get', 'install', '-y', 'git']
    expect(
        'apt-get: install, then update and install again when the lists are missing',
        commands_run == [apt_install, ['apt-get', 'update'], apt_install],
        commands_run,
    )
    git_setup._is_root = lambda: False
    commands_run.clear()
    fake_git.unlink()
    git_setup._run = record_and_install
    git_setup._install_linux('dnf')
    expect(
        'not root: password-less sudo, never a prompt',
        commands_run and commands_run[0][:2] == ['sudo', '-n'],
        commands_run,
    )
    git_setup._run = real_run
    git_setup._is_root = real_is_root
    git_setup._runner = real_runner

    os.environ['PATH'] = saved_path


# -- The routes and their callers --
def server_source(*parts):
    return SERVER.joinpath(*parts).read_text(encoding='utf-8')


routes = server_source('routes', 'github.py')
expect(
    'GET /github/git reports git_setup.state',
    "@api.get('/github/git')" in routes and "_late('git_setup').state" in routes,
)
expect(
    'POST /github/git/install runs git_setup.start off the event loop',
    "@api.post('/github/git/install')" in routes
    and "run_in_threadpool(_late('git_setup').start)" in routes,
)
expect(
    'GitHub status asks git_setup, which also sees a git installed after start-up',
    "'has_git': git_setup.available()" in server_source('github_repos.py'),
)
expect('brain backup asks git_setup too', 'git_setup.available()' in server_source('git_brain.py'))
expect('no em dash in the module', chr(0x2014) not in server_source('git_setup.py'))

print()
if _failures:
    print(f'{len(_failures)} FAILED: ' + ', '.join(_failures))
    sys.exit(1)
print('All git_setup tests passed.')
