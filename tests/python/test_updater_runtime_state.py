"""Runtime state files the server rewrites must never stop an update, whatever a release does with them.

On a live install files such as server/push_policy.json are always dirty because the server writes
them while it runs. When a release shipped fresh copies, `git stash apply --index` used to conflict
on every update. The updater now moves the allowlisted files out of the way before stashing and puts
them back afterwards. Everything here runs real git in a throwaway folder; a conflict on an ordinary
source file must keep its old behaviour.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'server'))
import _paths  # noqa: E402,F401  - private temp folder, removed on exit (see _paths.py)

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-runtime-state-')
import updater  # noqa: E402

STATE = 'server/push_policy.json'
PIDS = 'server/mcp-stdio-pids.json'
IDENTITY = (('user.name', 'Naota Test'), ('user.email', 'naota-test@example.invalid'))


def git(repo, *args):
    done = subprocess.run(
        ['git', *(str(a) for a in args)],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
    )
    assert done.returncode == 0, (args, done.stdout, done.stderr)
    return done.stdout.strip()


def commit(repo, message, files):
    for rel, body in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding='utf-8')
        git(repo, 'add', rel)
    git(repo, 'commit', '-m', message)


def put(path, body):
    path.write_text(body, encoding='utf-8')


def text_of(path):
    return path.read_text(encoding='utf-8')


def set_identity(repo):
    for key, value in IDENTITY:
        git(repo, 'config', key, value)


def run_update(install, health=(True,), version='2.0.0'):
    """Run updater.main() against a real clone; only the server, pip and health probe are stubbed."""
    written = {}
    probes = iter(health)
    argv = [
        'updater.py',
        '--old-sha',
        git(install, 'rev-parse', 'HEAD'),
        '--old-version',
        '1.0.0',
        '--target',
        version,
    ]
    stubs = dict(
        ROOT=install,
        release_source=lambda: ('origin', 'main'),
        service_mode=lambda: 'nohup',
        stop_server=lambda *a: None,
        start_server=lambda *a: None,
        pip_install=lambda: SimpleNamespace(returncode=0),
        poll_health=lambda *a: next(probes),
        mark_server_logs=lambda: None,
        record_startup_failure=lambda *a: '',
    )
    with (
        patch.object(sys, 'argv', argv),
        patch.multiple(updater, **stubs),
        patch.object(updater.time, 'sleep', lambda _: None),
        patch.object(updater.us, 'write_state', written.update),
        patch.object(updater.us, 'record_boot_version', lambda v: None),
    ):
        code = updater.main()
    return code, written


def stash_is_empty(install):
    return git(install, 'stash', 'list') == ''


with tempfile.TemporaryDirectory(prefix='naota-updater-runtime-') as tmp:
    work = Path(tmp)
    remote = work / 'release'
    remote.mkdir()
    git(remote, 'init', '-b', 'main')
    set_identity(remote)
    first_release = {
        'VERSION': '1.0.0\n',
        'server/app.py': "print('one')\n",
        STATE: '{"shipped": 1}\n',
        PIDS: '{}\n',
    }
    commit(remote, 'release one', first_release)

    install = work / 'install'
    git(work, 'clone', remote, install)
    set_identity(install)
    local_py = install / 'server' / 'local.py'
    state_file = install / STATE

    # Case 1: the server has rewritten its state file and the owner has a dirty source file too.
    mine = '{"learned": {"job": 3}, "digest": ["mine"]}\n'
    put(state_file, mine)
    put(install / 'notes.txt', 'untracked notes\n')
    second_release = {
        'VERSION': '2.0.0\n',
        STATE: '{"shipped": 2}\n',
        'server/app.py': "print('two')\n",
    }
    commit(remote, 'release two', second_release)
    put(local_py, 'x = 1\n')
    git(install, 'add', 'server/local.py')
    git(install, 'commit', '-m', "owner's own file")
    put(local_py, 'x = 2\n')

    code, written = run_update(install)
    assert code == 0 and written['result'] == 'success', written
    assert text_of(install / 'VERSION') == '2.0.0\n'
    assert text_of(state_file) == mine, "the machine's state must survive the update"
    assert text_of(local_py) == 'x = 2\n'
    assert text_of(install / 'notes.txt') == 'untracked notes\n'
    assert stash_is_empty(install), 'nothing may be left in the stash'
    print('ok   tracked state file changed by the release: update is clean, local copy kept')

    # Case 2: this release untracks the state files; the local copies stay as ignored files.
    mine = '{"learned": {"job": 4}}\n'
    pids_body = '{"123": {"server": "zalo"}}\n'
    put(state_file, mine)
    put(install / PIDS, pids_body)
    git(remote, 'rm', '-q', '--cached', STATE, PIDS)
    commit(remote, 'release three', {'VERSION': '3.0.0\n', '.gitignore': f'{STATE}\n{PIDS}\n'})
    code, written = run_update(install, version='3.0.0')
    assert code == 0 and written['result'] == 'success', written
    assert text_of(state_file) == mine
    assert text_of(install / PIDS) == pids_body
    assert git(install, 'ls-files', STATE, PIDS) == '', 'the state files must no longer be tracked'
    assert git(install, 'check-ignore', STATE, PIDS).split() == [STATE, PIDS]
    assert git(install, 'status', '--porcelain', '--untracked-files=no') == 'M server/local.py'
    assert stash_is_empty(install)
    print('ok   untracking release: the local copies stay on disk, untracked and ignored')

    # Case 3: start fails, so the updater rolls back to the release that still tracked the file.
    git(install, 'reset', '-q', '--hard', 'HEAD~1')
    put(local_py, 'x = 3\n')
    mine = '{"learned": {"job": 5}}\n'
    put(state_file, mine)
    before = git(install, 'rev-parse', 'HEAD')
    code, written = run_update(install, health=(False, True), version='3.0.0')
    assert code == 0 and written['result'] == 'rolled_back', written
    assert git(install, 'rev-parse', 'HEAD') == before
    assert text_of(state_file) == mine
    assert text_of(local_py) == 'x = 3\n'
    assert stash_is_empty(install)
    print('ok   rollback onto a release that tracks the file: local copy kept')

    # Git refuses the merge (a local commit clashes with the release): it is aborted, copy intact.
    put(install / 'VERSION', '2.0.0-mine\n')
    git(install, 'commit', '-q', '-m', 'local version', 'VERSION')
    code, written = run_update(install, version='3.0.0')
    assert code == 1 and written['result'] == 'pull_failed', written
    assert text_of(state_file) == mine
    assert text_of(local_py) == 'x = 3\n'
    assert stash_is_empty(install)
    git(install, 'reset', '-q', '--keep', 'HEAD~1')
    print('ok   aborted merge: local copy kept')

    # Case 4: a genuine source conflict still installs the release and parks the edit in the stash.
    code, written = run_update(install, version='3.0.0')
    assert code == 0 and written['result'] == 'success', written
    put(install / 'server' / 'app.py', "print('mine')\n")
    commit(remote, 'release four', {'VERSION': '4.0.0\n', 'server/app.py': "print('four')\n"})
    code, written = run_update(install, version='4.0.0')
    assert code == 1 and written['result'] == 'error' and written['stashed'] is True, written
    assert 'git stash' in written['error'], written
    assert text_of(install / 'server' / 'app.py') == "print('four')\n"
    parked = git(install, 'stash', 'show', '--name-only', 'stash@{0}').split()
    assert 'server/app.py' in parked and STATE not in parked, parked
    assert git(install, 'show', 'stash@{0}:server/app.py') == "print('mine')"
    assert text_of(state_file) == mine
    print("ok   genuine source conflict: the owner's edit still waits in the stash")

    # Case 5: only allowlisted paths are touched; a clean state file and an untracked one stay put.
    assert updater.RUNTIME_STATE_FILES == ('server/engine_down_notified.json', PIDS, STATE)
    with patch.object(updater, 'ROOT', install):
        assert updater.set_aside_runtime_state() == {}

print('ALL PASS: tracked runtime state never blocks an update and survives it')
