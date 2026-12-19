"""GitHub in chat: a PRIVATE repo must keep working once its base branch has moved on.

Run with: python tests/run.py github_private_partial_clone
(offline: a local fake GitHub served over HTTP; git must be installed)

Naota clones with `--filter=blob:none`. The clone therefore only holds file contents for what was
checked out at clone time; a later `git fetch` brings commits and trees but no new contents. When a
checkout first needs a newer file, git quietly downloads it from origin in the middle of that
command. For a private repo that hidden download needs the token like everything else, and without
it attaching the repo to a new chat failed with "could not read Username" (owner, 12/11/2026).

The other GitHub tests use `file://` remotes, which ignore the filter and never ask for a token,
so they were blind to this. Here the remote speaks HTTP and turns away any request lacking the
token.

Each case below is a checkout that Naota performs itself:
  1. Attaching to a new chat after a commit reached the default branch.
  2. Moving a chat to a different base branch ("Change branch").
  3. Restarting the chat's branch from the updated base after a merge.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ghp-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from _fake_github import FakeGitHub, GOOD_TOKEN, git  # noqa: E402

fake = FakeGitHub()
os.environ['NAOTA_GITHUB_API'] = fake.url

import github_repos as repos  # noqa: E402
import github_work as work  # noqa: E402

failed_checks = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


REPO = 'acme/secret'


def refusal(action, *args):
    """Empty string when `action` succeeded, otherwise the RepoError text."""
    try:
        action(*args)
    except repos.RepoError as error:
        return str(error) or 'failed'
    return ''


def with_reason(label, reason):
    return label + (': ' + reason if reason else '')


def absent_objects(clone_dir):
    listing = git(['rev-list', '--objects', '--all', '--missing=print'], clone_dir).stdout
    return [row for row in listing.splitlines() if row.startswith('?')]


def holds(worktree, name, text=None):
    target = worktree / name
    if not target.is_file():
        return False
    return text is None or target.read_text() == text


brain_dir = tempfile.mkdtemp(prefix='brain-')
repos.connect(GOOD_TOKEN)
fake.add_repo(REPO, files={'README.md': 'x\n', 'src/a.py': 'a = 1\n'})
fake.add_branch(REPO, 'dev', 'DEV.md', 'only on dev\n')
private_url = fake.serve_private(REPO)

# The fake really behaves like a private github.com repo.
anonymous = git(['ls-remote', private_url], brain_dir, check=False)
check('a caller without the token is turned away', anonymous.returncode != 0)

repos.attach('c1', brain_dir, brain_dir, [REPO])
first_repo = repos.session_repos('c1', brain_dir)[0]
clone_dir = first_repo['clone']
first_worktree = Path(first_repo['worktree'])
check('the first chat gets a worktree', (first_worktree / 'src' / 'a.py').read_text() == 'a = 1\n')
check("the clone is partial (dev's file stayed on GitHub)", len(absent_objects(clone_dir)) == 1)
check(
    'the remote URL stored in the clone has no token',
    GOOD_TOKEN not in git(['remote', 'get-url', 'origin'], clone_dir).stdout,
)

# Case 1: a commit reaches main, then a second chat attaches the same repo.
LATE_TEXT = 'landed after the clone\n'
fake.push_to_default(REPO, 'NEW.md', LATE_TEXT)
reason = refusal(repos.attach, 'c2', brain_dir, brain_dir, [REPO])
check(with_reason('a new chat can attach after the base moved', reason), not reason)
second_repos = repos.session_repos('c2', brain_dir)
has_worktree = bool(second_repos) and bool(second_repos[0].get('worktree'))
second_worktree = Path(second_repos[0]['worktree']) if has_worktree else None
check(
    "the new chat's worktree contains the later file",
    bool(second_worktree) and holds(second_worktree, 'NEW.md', LATE_TEXT),
)

# Case 2: "Change branch", whose files were never downloaded.
reason = refusal(repos.set_base, 'c1', brain_dir, REPO, 'dev')
check(with_reason('a chat can switch to another base branch', reason), not reason)
check("the worktree then contains that branch's file", holds(first_worktree, 'DEV.md'))

# Case 3: after a merge, the chat's branch restarts from the updated base.
fake.push_to_default(REPO, 'MERGED.md', 'the merged work\n')
if second_worktree:
    current_head = git(['rev-parse', 'HEAD'], second_worktree).stdout.strip()
    work._restart_branch(
        {
            'sid': 'c2',
            'full_name': REPO,
            'worktree': str(second_worktree),
            'head_sha': current_head,
            'base_branch': 'main',
        }
    )
    branch_now = git(['rev-parse', '--abbrev-ref', 'HEAD'], second_worktree).stdout.strip()
    check(
        'the branch restarts from the updated base',
        branch_now == repos.session_branch('c2') + '-r2',
    )
    check('and the worktree contains the merged file', holds(second_worktree, 'MERGED.md'))
else:
    check('the branch restarts from the updated base', False)

# The token still never lands on disk or in the model's shell.
git_config = (Path(clone_dir) / '.git' / 'config').read_text()
check(
    'the git config of the clone holds no token',
    GOOD_TOKEN not in git_config and 'extraheader' not in git_config.lower(),
)
check(
    'every request git sent carried the token',
    all(authorised for _path, authorised in fake.git_requests[1:]),
)

fake.close()
print()
if failed_checks:
    print(f'FAIL {len(failed_checks)} test: ' + ', '.join(failed_checks))
    sys.exit(1)
print('TẤT CẢ PASS')
