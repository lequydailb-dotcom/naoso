"""The updater's backup of local edits, exercised against a real Git repository.

Two promises: a backup that conflicts with the new release is kept (never dropped), and a
rollback to the old code brings the owner's edits back and only then clears the backup.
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


def git(repo, *args):
    proc = subprocess.run(
        ['git', *args], cwd=repo, capture_output=True, text=True, encoding='utf-8', errors='replace'
    )
    assert proc.returncode == 0, (args, proc.stderr, proc.stdout)
    return proc.stdout.strip()


def commit_file(repo, path, text, message):
    path.write_text(text, encoding='utf-8')
    git(repo, 'add', path.name)
    git(repo, 'commit', '-m', message)


def new_repo(folder):
    git(folder, 'init')
    git(folder, 'config', 'user.name', 'Naota Test')
    git(folder, 'config', 'user.email', 'naota-test@example.invalid')


# Part 1: stash, conflicting restore, then a rollback that restores cleanly.
with tempfile.TemporaryDirectory(prefix='naota-updater-stash-') as temp:
    repo = Path(temp)
    new_repo(repo)
    config_file = repo / 'config.txt'
    commit_file(repo, config_file, 'base\n', 'base')

    saved_root = updater.ROOT
    updater.ROOT = repo
    try:
        config_file.write_text('local change\n', encoding='utf-8')
        backup_oid, error = updater.stash_local_changes()
        assert not error and len(backup_oid) == 40, (backup_oid, error)
        assert config_file.read_text(encoding='utf-8') == 'base\n'
        assert git(repo, 'rev-parse', 'refs/stash') == backup_oid

        # The release rewrites the very same line, so putting the backup back must conflict.
        commit_file(repo, config_file, 'release change\n', 'release')
        restored, error = updater.restore_local_changes(backup_oid)
        assert not restored and error
        assert config_file.read_text(encoding='utf-8') == 'release change\n'
        assert git(repo, 'status', '--porcelain') == ''
        assert git(repo, 'rev-parse', 'refs/stash') == backup_oid
        assert updater.drop_update_stash(backup_oid, restored) is False
        assert git(repo, 'rev-parse', 'refs/stash') == backup_oid

        # Rolling back to the original commit lets the backup apply without trouble.
        git(repo, 'reset', '--hard', 'HEAD~1')
        restored, error = updater.restore_local_changes(backup_oid)
        assert restored and not error
        assert config_file.read_text(encoding='utf-8') == 'local change\n'
        assert updater.drop_update_stash(backup_oid, restored) is True
        assert git(repo, 'stash', 'list') == ''
    finally:
        updater.ROOT = saved_root


# Part 2: the real updater.main() decisions, with every side effect replaced.
def run_updater(health_answers, restore_answers):
    """Drive updater.main() without stopping or starting any real server."""
    recorded_state = {}
    drops = []
    next_restore = iter(restore_answers)
    next_health = iter(health_answers)

    def only_git_reset(command):
        assert command[:2] == ['git', 'reset'], command
        return SimpleNamespace(returncode=0, stdout='', stderr='')

    def record_drop(oid, restored):
        drops.append((oid, restored))
        return True

    argv = ['updater.py', '--old-sha', OLD_SHA, '--old-version', '1.0.0', '--target', '2.0.0']
    fakes = dict(
        service_mode=lambda: 'nohup',
        stop_server=lambda *a: None,
        start_server=lambda *a: None,
        set_aside_runtime_state=lambda: {},  # leaves this checkout's own files alone
        stash_local_changes=lambda: (BACKUP_OID, ''),
        restore_local_changes=lambda oid: next(next_restore),
        drop_update_stash=record_drop,
        merge_release=lambda: (SimpleNamespace(returncode=0, stdout='', stderr=''), True),
        run=only_git_reset,
        pip_install=lambda: SimpleNamespace(returncode=0),
        poll_health=lambda *a: next(next_health),
        read_current_version=lambda: '2.0.0',
        _head_hien_tai=lambda: OLD_SHA,
    )
    with (
        patch.object(sys, 'argv', argv),
        patch.multiple(updater, **fakes),
        patch.object(updater.time, 'sleep', lambda _: None),
        patch.object(updater.us, 'write_state', recorded_state.update),
        patch.object(updater.us, 'record_boot_version', lambda version: None),
    ):
        exit_code = updater.main()
    return exit_code, recorded_state, drops


# Healthy new version, but the backup will not go back on: report it and keep the backup.
exit_code, state, drops = run_updater([True], [(False, 'conflict')])
assert exit_code == 1 and state['result'] == 'error'
assert state['stashed'] is True and 'git stash' in state['error']
assert drops == [], 'Conflicting backup must never be dropped on success'

# New version unhealthy: roll back, the backup then applies and is dropped.
exit_code, state, drops = run_updater([False, True], [(False, 'conflict'), (True, '')])
assert exit_code == 0 and state['result'] == 'rolled_back'
assert state['stashed'] is False and drops == [(BACKUP_OID, True)]

print('TẤT CẢ PASS: updater stash an toàn khi khôi phục xung đột và rollback')
