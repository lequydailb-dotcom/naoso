"""GitHub in chat: a PRIVATE repo still works after its base branch moves.

    python tests/run.py github_private_partial_clone      (no network: local fake GitHub over HTTP; needs git)

Naota clones with `--filter=blob:none`, so a clone only has the file contents of what was checked
out when it was made; a later `git fetch` brings commits and trees, not contents. The first
checkout that needs a newer file makes git fetch that content from origin on its own, in the
middle of the command. On a private repo that hidden fetch needs the token like any other; without
it, attaching the repo to a new chat failed with "could not read Username" (owner, 12/11/2026).

The other GitHub tests use `file://` remotes, which ignore the filter and never want a token, so
they could not catch this. Here the remote is served over HTTP and turns away every request that
lacks the token.

Each case is a checkout Naota runs by itself:
  1. Attaching to a new chat after a commit landed on the default branch.
  2. Moving a chat onto another base branch ("Change branch").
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

import github_repos as r  # noqa: E402
import github_work as w  # noqa: E402

_failures = []
REPO = 'acme/secret'


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failures.append(name)


def attempt(fn, *a):
    """'' when the call goes through, otherwise the refusal text."""
    try:
        fn(*a)
    except r.RepoError as error:
        return str(error) or 'failed'
    return ''


def with_reason(label, failure):
    return label + (': ' + failure if failure else '')


def missing_blobs(clone):
    listing = git(['rev-list', '--objects', '--all', '--missing=print'], clone).stdout
    return [line for line in listing.splitlines() if line.startswith('?')]


def current_branch(worktree):
    return git(['rev-parse', '--abbrev-ref', 'HEAD'], worktree).stdout.strip()


BRAIN = tempfile.mkdtemp(prefix='brain-')
r.connect(GOOD_TOKEN)
fake.add_repo(REPO, files={'README.md': 'x\n', 'src/a.py': 'a = 1\n'})
fake.add_branch(REPO, 'dev', 'DEV.md', 'only on dev\n')
address = fake.serve_private(REPO)

# The fixture really acts like a private repo on github.com.
anonymous = git(['ls-remote', address], BRAIN, check=False)
check('the remote refuses a caller without the token', anonymous.returncode != 0)

r.attach('c1', BRAIN, BRAIN, [REPO])
first_repo = r.session_repos('c1', BRAIN)[0]
clone = first_repo['clone']
first_worktree = Path(first_repo['worktree'])
check(
    'the first chat gets its worktree',
    (first_worktree / 'src' / 'a.py').read_text() == 'a = 1\n',
)
check("the clone is a partial one (dev's file was left on GitHub)", len(missing_blobs(clone)) == 1)
check(
    "the clone's remote URL carries no token",
    GOOD_TOKEN not in git(['remote', 'get-url', 'origin'], clone).stdout,
)

# 1. A commit lands on main, then a second chat attaches the same repo.
fake.push_to_default(REPO, 'NEW.md', 'landed after the clone\n')
failure = attempt(r.attach, 'c2', BRAIN, BRAIN, [REPO])
check(with_reason('attaching to a new chat works after the base moved', failure), not failure)
second_repos = r.session_repos('c2', BRAIN)
has_worktree = second_repos and second_repos[0].get('worktree')
second_worktree = Path(second_repos[0]['worktree']) if has_worktree else None
late_file = second_worktree / 'NEW.md' if second_worktree else None
check(
    "the new chat's worktree has the file that landed later",
    bool(second_worktree)
    and late_file.is_file()
    and late_file.read_text() == 'landed after the clone\n',
)

# 2. "Change branch": the other branch's file contents were never downloaded.
failure = attempt(r.set_base, 'c1', BRAIN, REPO, 'dev')
check(with_reason('a chat can move onto another base branch', failure), not failure)
check("the worktree then holds that branch's file", (first_worktree / 'DEV.md').is_file())

# 3. After a merge the chat's branch starts again from the updated base.
fake.push_to_default(REPO, 'MERGED.md', 'the merged work\n')
if second_worktree:
    head = git(['rev-parse', 'HEAD'], second_worktree).stdout.strip()
    w._restart_branch(
        {
            'sid': 'c2',
            'full_name': REPO,
            'worktree': str(second_worktree),
            'head_sha': head,
            'base_branch': 'main',
        }
    )
    check(
        'the branch restarts from the updated base',
        current_branch(second_worktree) == r.session_branch('c2') + '-r2',
    )
    check('and the worktree has the merged file', (second_worktree / 'MERGED.md').is_file())
else:
    check('the branch restarts from the updated base', False)

# The token still never reaches the disk or the model's shell.
config_text = (Path(clone) / '.git' / 'config').read_text()
check(
    "the clone's git config holds no token",
    GOOD_TOKEN not in config_text and 'extraheader' not in config_text.lower(),
)
# The first request is the anonymous ls-remote above, refused on purpose.
check(
    'every request git made carried the token',
    all(carried for _path, carried in fake.git_requests[1:]),
)

fake.close()
print()
if _failures:
    print(f'FAIL {len(_failures)} test: ' + ', '.join(_failures))
    sys.exit(1)
print('TẤT CẢ PASS')
