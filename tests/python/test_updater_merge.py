"""Updating an owner's customized branch from the release branch, checked with real Git.

The owner's own commits have to survive every outcome: a clean merge, a content conflict, a
failed fetch and a detached HEAD.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'server'))
import _paths  # noqa: E402,F401  - private temp folder, removed on exit (see _paths.py)

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-merge-state-')
import updater  # noqa: E402


def git(repo, *args):
    proc = subprocess.run(
        ['git', *map(str, args)],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
    )
    assert proc.returncode == 0, (args, proc.stdout, proc.stderr)
    return proc.stdout.strip()


def set_identity(repo):
    git(repo, 'config', 'user.name', 'Naota Test')
    git(repo, 'config', 'user.email', 'naota-test@example.invalid')


def commit(repo, files, message):
    """Write {name: text} into `repo`, stage those names and commit them."""
    for name, text in files.items():
        (repo / name).write_text(text, encoding='utf-8')
    git(repo, 'add', *files)
    git(repo, 'commit', '-m', message)


def read(path):
    return path.read_text(encoding='utf-8')


with tempfile.TemporaryDirectory(prefix='naota-updater-merge-') as tmp:
    workspace = Path(tmp)

    # The release repository, standing in for GitHub.
    upstream = workspace / 'release'
    upstream.mkdir()
    git(upstream, 'init', '-b', 'main')
    set_identity(upstream)
    commit(upstream, {'VERSION': '1.0.0\n', 'shared.txt': 'base\n'}, 'release one')

    # The owner's install: a clone carrying one commit of their own on a custom branch.
    install = workspace / 'install'
    git(workspace, 'clone', upstream, install)
    set_identity(install)
    git(install, 'switch', '-c', 'my-custom-branch')
    commit(install, {'custom.txt': 'my own commit\n'}, 'local customization')
    owner_commit = git(install, 'rev-parse', 'HEAD')

    commit(upstream, {'VERSION': '2.0.0\n'}, 'release two')

    saved_root = updater.ROOT
    saved_source = updater.release_source
    updater.ROOT = install
    updater.release_source = lambda: ('origin', 'main')
    try:
        # Clean merge: the new version arrives and the owner's commit stays in history.
        merged, safe = updater.merge_release()
        assert merged.returncode == 0 and safe, (merged.stdout, merged.stderr)
        assert read(install / 'VERSION') == '2.0.0\n'
        assert read(install / 'custom.txt') == 'my own commit\n'
        assert git(install, 'merge-base', '--is-ancestor', owner_commit, 'HEAD') == ''
        assert git(install, 'branch', '--show-current') == 'my-custom-branch'

        # Both sides edit shared.txt: the merge is aborted and nothing of the owner's is lost.
        commit(install, {'shared.txt': 'local edit\n'}, 'local shared edit')
        head_before = git(install, 'rev-parse', 'HEAD')
        commit(upstream, {'shared.txt': 'release edit\n'}, 'release shared edit')
        conflict, safe = updater.merge_release()
        assert conflict.returncode != 0 and safe
        assert git(install, 'rev-parse', 'HEAD') == head_before
        assert read(install / 'shared.txt') == 'local edit\n'
        assert git(install, 'status', '--porcelain') == ''
        git_output = '\n'.join((conflict.stdout or '', conflict.stderr or ''))
        diagnosis = updater.chan_doan_pull_hong(git_output, merge_aborted=safe)
        assert 'xung đột' in diagnosis.lower() and 'shared.txt' in diagnosis
        assert 'checkout main' not in diagnosis and 'reset --hard' not in diagnosis

        # A fetch that fails leaves the branch exactly where it was.
        updater.release_source = lambda: ('missing-remote', 'main')
        try:
            failed, safe = updater.merge_release()
            assert failed.returncode != 0 and safe
            assert git(install, 'rev-parse', 'HEAD') == head_before
        finally:
            updater.release_source = lambda: ('origin', 'main')

        # On a detached HEAD the updater refuses rather than guessing a branch.
        git(install, 'switch', '--detach', head_before)
        detached, safe = updater.merge_release()
        assert detached.returncode != 0 and safe
        assert 'detached HEAD' in (detached.stderr or '')
        assert git(install, 'rev-parse', 'HEAD') == head_before
    finally:
        updater.ROOT = saved_root
        updater.release_source = saved_source

print('TẤT CẢ PASS: cập nhật nhánh tùy chỉnh và hủy merge xung đột')
