"""updater.merge_release on an owner's customised branch, run against real Git repositories.

Whatever happens (a clean merge, a content conflict, a fetch that fails, a detached HEAD), the
commits the owner made themselves must still be there afterwards.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / 'server'))
import _paths  # noqa: E402,F401  - private temp folder, removed on exit (see _paths.py)

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-merge-state-')
import updater  # noqa: E402

RELEASE = ('origin', 'main')


def run_git(repo, *args):
    """Run git in `repo`, insist it succeeds and return its trimmed stdout."""
    completed = subprocess.run(
        ['git', *(str(arg) for arg in args)],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
    )
    assert completed.returncode == 0, (args, completed.stdout, completed.stderr)
    return completed.stdout.strip()


def new_identity(repo):
    for key, value in (('user.name', 'Naota Test'), ('user.email', 'naota-test@example.invalid')):
        run_git(repo, 'config', key, value)


def commit_files(repo, contents, message):
    """Write each {file name: text} pair into `repo`, then stage and commit exactly those files."""
    for file_name, text in contents.items():
        (repo / file_name).write_text(text, encoding='utf-8')
    run_git(repo, 'add', *contents)
    run_git(repo, 'commit', '-m', message)


def text_of(path):
    return path.read_text(encoding='utf-8')


def head(repo):
    return run_git(repo, 'rev-parse', 'HEAD')


def clean_merge(install, owner_commit):
    result, no_harm = updater.merge_release()
    assert result.returncode == 0 and no_harm, (result.stdout, result.stderr)
    assert text_of(install / 'VERSION') == '2.0.0\n'
    assert text_of(install / 'custom.txt') == 'my own commit\n'
    assert run_git(install, 'merge-base', '--is-ancestor', owner_commit, 'HEAD') == ''
    assert run_git(install, 'branch', '--show-current') == 'my-custom-branch'


def conflicting_merge(install, release):
    """Both sides change shared.txt: the merge is backed out and the owner keeps their edit."""
    commit_files(install, {'shared.txt': 'local edit\n'}, 'local shared edit')
    before = head(install)
    commit_files(release, {'shared.txt': 'release edit\n'}, 'release shared edit')
    conflict, no_harm = updater.merge_release()
    assert conflict.returncode != 0 and no_harm
    assert head(install) == before
    assert text_of(install / 'shared.txt') == 'local edit\n'
    assert run_git(install, 'status', '--porcelain') == ''
    output = '\n'.join((conflict.stdout or '', conflict.stderr or ''))
    advice = updater.chan_doan_pull_hong(output, merge_aborted=no_harm)
    assert 'xung đột' in advice.lower() and 'shared.txt' in advice
    assert 'checkout main' not in advice and 'reset --hard' not in advice
    return before


def failed_fetch(install, expected_head):
    updater.release_source = lambda: ('missing-remote', 'main')
    try:
        fetch_result, no_harm = updater.merge_release()
        assert fetch_result.returncode != 0 and no_harm
        assert head(install) == expected_head
    finally:
        updater.release_source = lambda: RELEASE


def detached_head(install, expected_head):
    """With no branch checked out the updater refuses instead of picking one."""
    run_git(install, 'switch', '--detach', expected_head)
    refused, no_harm = updater.merge_release()
    assert refused.returncode != 0 and no_harm
    assert 'detached HEAD' in (refused.stderr or '')
    assert head(install) == expected_head


with tempfile.TemporaryDirectory(prefix='naota-updater-merge-') as scratch:
    scratch_dir = Path(scratch)

    # A local repository playing the part of the GitHub release branch.
    release_repo = scratch_dir / 'release'
    release_repo.mkdir()
    run_git(release_repo, 'init', '-b', 'main')
    new_identity(release_repo)
    commit_files(release_repo, {'VERSION': '1.0.0\n', 'shared.txt': 'base\n'}, 'release one')

    # The owner's install: a clone with one commit of their own on a branch of their own.
    install_repo = scratch_dir / 'install'
    run_git(scratch_dir, 'clone', release_repo, install_repo)
    new_identity(install_repo)
    run_git(install_repo, 'switch', '-c', 'my-custom-branch')
    commit_files(install_repo, {'custom.txt': 'my own commit\n'}, 'local customization')
    own_commit = head(install_repo)

    commit_files(release_repo, {'VERSION': '2.0.0\n'}, 'release two')

    real_root = updater.ROOT
    real_source = updater.release_source
    updater.ROOT = install_repo
    updater.release_source = lambda: RELEASE
    try:
        clean_merge(install_repo, own_commit)
        head_after_conflict = conflicting_merge(install_repo, release_repo)
        failed_fetch(install_repo, head_after_conflict)
        detached_head(install_repo, head_after_conflict)
    finally:
        updater.ROOT = real_root
        updater.release_source = real_source

print('TẤT CẢ PASS: cập nhật nhánh tùy chỉnh và hủy merge xung đột')
