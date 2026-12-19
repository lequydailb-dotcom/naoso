"""How the updater backs up the owner's local edits, checked on a real Git repository.

It must keep a backup that clashes with the new release instead of throwing it away, and when it
rolls back to the old code it must put the edits back first and clear the backup only after that.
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

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-stash-state-')
import updater  # noqa: E402

OLD_SHA = 'a' * 40
BACKUP_OID = 'b' * 40
CLEAN = SimpleNamespace(returncode=0, stdout='', stderr='')


def git(repo, *args):
    done = subprocess.run(
        ['git', *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
    )
    assert done.returncode == 0, (args, done.stderr, done.stdout)
    return done.stdout.strip()


def save_and_commit(repo, target, body, message):
    target.write_text(body, encoding='utf-8')
    git(repo, 'add', target.name)
    git(repo, 'commit', '-m', message)


def fresh_repo(where):
    git(where, 'init')
    for key, value in (('user.name', 'Naota Test'), ('user.email', 'naota-test@example.invalid')):
        git(where, 'config', key, value)


def stash_ref(repo):
    return git(repo, 'rev-parse', 'refs/stash')


# First half: real stash, a restore that clashes, then a rollback where the restore succeeds.
with tempfile.TemporaryDirectory(prefix='naota-updater-stash-') as folder:
    repo = Path(folder)
    fresh_repo(repo)
    cfg = repo / 'config.txt'
    save_and_commit(repo, cfg, 'base\n', 'base')

    real_root = updater.ROOT
    updater.ROOT = repo
    try:
        cfg.write_text('local change\n', encoding='utf-8')
        oid, err = updater.stash_local_changes()
        assert not err and len(oid) == 40, (oid, err)
        assert cfg.read_text(encoding='utf-8') == 'base\n'
        assert stash_ref(repo) == oid

        # The release edits that same line, so applying the backup on top has to clash.
        save_and_commit(repo, cfg, 'release change\n', 'release')
        back, err = updater.restore_local_changes(oid)
        assert not back and err
        assert cfg.read_text(encoding='utf-8') == 'release change\n'
        assert git(repo, 'status', '--porcelain') == ''
        assert stash_ref(repo) == oid
        assert updater.drop_update_stash(oid, back) is False
        assert stash_ref(repo) == oid

        # After going back to the first commit the backup applies cleanly and can be dropped.
        git(repo, 'reset', '--hard', 'HEAD~1')
        back, err = updater.restore_local_changes(oid)
        assert back and not err
        assert cfg.read_text(encoding='utf-8') == 'local change\n'
        assert updater.drop_update_stash(oid, back) is True
        assert git(repo, 'stash', 'list') == ''
    finally:
        updater.ROOT = real_root


# Second half: the decisions inside updater.main(), with every side effect stubbed out.
def run_updater(health_answers, restore_answers):
    """Call updater.main() while no real server is stopped or started."""
    state = {}
    dropped = []
    restores = iter(restore_answers)
    probes = iter(health_answers)

    def reset_only(command):
        assert command[:2] == ['git', 'reset'], command
        return CLEAN

    def note_drop(oid, restored):
        dropped.append((oid, restored))
        return True

    stubs = dict(
        service_mode=lambda: 'nohup',
        stop_server=lambda *a: None,
        start_server=lambda *a: None,
        set_aside_runtime_state=lambda: {},  # this checkout's own files stay untouched
        stash_local_changes=lambda: (BACKUP_OID, ''),
        restore_local_changes=lambda oid: next(restores),
        drop_update_stash=note_drop,
        merge_release=lambda: (CLEAN, True),
        run=reset_only,
        pip_install=lambda: SimpleNamespace(returncode=0),
        poll_health=lambda *a: next(probes),
        read_current_version=lambda: '2.0.0',
        _head_hien_tai=lambda: OLD_SHA,
    )
    argv = ['updater.py', '--old-sha', OLD_SHA, '--old-version', '1.0.0', '--target', '2.0.0']
    with (
        patch.object(sys, 'argv', argv),
        patch.multiple(updater, **stubs),
        patch.object(updater.time, 'sleep', lambda _: None),
        patch.object(updater.us, 'write_state', state.update),
        patch.object(updater.us, 'record_boot_version', lambda version: None),
    ):
        code = updater.main()
    return code, state, dropped


# The new version is healthy but the backup will not apply: say so and hold on to the backup.
code, state, dropped = run_updater([True], [(False, 'conflict')])
assert code == 1 and state['result'] == 'error'
assert state['stashed'] is True and 'git stash' in state['error']
assert dropped == [], 'Conflicting backup must never be dropped on success'

# The new version fails its health check: roll back, the backup now applies and gets dropped.
code, state, dropped = run_updater([False, True], [(False, 'conflict'), (True, '')])
assert code == 0 and state['result'] == 'rolled_back'
assert state['stashed'] is False and dropped == [(BACKUP_OID, True)]

print('TẤT CẢ PASS: updater stash an toàn khi khôi phục xung đột và rollback')
