"""GitHub in chat: which base branch a chat builds on ("Change branch" on the repo chip).

Run with: python tests/run.py github_branch
(offline: a local fake GitHub and bare repos; git and bash must be installed)

Checked: the branch list starts with the default branch; a chat with nothing on its own branch
can move to another base, and its worktree then starts there; the PR opened later aims at that
base; unsaved edits or unmerged work block the switch (work is never thrown away); names git
could misread are refused; returning to the default branch drops the saved choice; deleting the
chat forgets it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ghb-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from _fake_github import FakeGitHub, GOOD_TOKEN, git  # noqa: E402,F401

fake = FakeGitHub()
os.environ['NAOTA_GITHUB_API'] = fake.url

import github_repos as repos  # noqa: E402
import github_store  # noqa: E402
import github_work as work  # noqa: E402

failed_checks = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


REPO = 'acme/app'


def refusal(action, *args):
    """False when `action` went through, otherwise the refusal text (or True if it was blank)."""
    try:
        action(*args)
    except repos.RepoError as error:
        return str(error) or True
    return False


def is_refused(session_id, branch):
    return bool(refusal(repos.set_base, session_id, brain_dir, REPO, branch))


def first_repo(session_id):
    return repos.session_repos(session_id, brain_dir)[0]


messages = []
started_turns = []


async def record_message(session_id, text, passed):
    messages.append((session_id, text, passed))


async def record_turn(session_id, text):
    started_turns.append((session_id, text))
    return True


def session_details(session_id):
    return {'title': 'Việc', 'task': 'Sửa trên dev', 'engine': 'x'}


work.configure(notify=record_message, start_turn=record_turn, session_info=session_details)
brain_dir = tempfile.mkdtemp(prefix='brain-')
repos.connect(GOOD_TOKEN)
fake.add_repo(REPO, files={'README.md': 'x\n', 'src/a.py': 'a = 1\n'})
fake.add_branch(REPO, 'dev', 'DEV.md')
fake.add_branch(REPO, 'release/1.0', 'REL.md')

# The branch list.
fake.add_branch(REPO, 'naota/old-work', 'OLD.md')
listing = repos.branches(REPO)
check(
    'the default branch is first, the others follow by name',
    listing['items'] == ['main', 'dev', 'release/1.0'] and listing['default'] == 'main',
)
check(
    "Naota's own work branches are never offered as a base",
    not any(name.startswith('naota/') for name in listing['items']),
)

# Moving a fresh chat to dev.
repos.attach('c1', brain_dir, brain_dir, [REPO])
repos.set_checks(brain_dir, REPO, [])
check('a new chat starts from the default branch', first_repo('c1')['base_branch'] == 'main')
view = repos.set_base('c1', brain_dir, REPO, 'dev')
chat_repo = first_repo('c1')
worktree = Path(chat_repo['worktree'])
check(
    'the chat now builds on dev',
    chat_repo['base_branch'] == 'dev' and view['repos'][0]['base_branch'] == 'dev',
)
check("the worktree starts from dev (dev's file is present)", (worktree / 'DEV.md').exists())
check('the chat keeps its own branch name', chat_repo['branch'] == repos.session_branch('c1'))
check(
    'the prompt tells the engine which base it is on',
    'tách từ dev' in repos.prompt_block('c1', brain_dir),
)
release_view = repos.set_base('c1', brain_dir, REPO, 'release/1.0')
check(
    'a branch name with a slash works as well',
    release_view['repos'][0]['base_branch'] == 'release/1.0'
    and (worktree / 'REL.md').exists()
    and not (worktree / 'DEV.md').exists(),
)
repos.set_base('c1', brain_dir, REPO, 'dev')

# Refusals.
check('a branch missing on GitHub is refused', is_refused('c1', 'nope'))
for risky_name in ['-x', 'a..b', 'x.lock', 'a b', '/x', 'x/']:
    check(f'a name git might misread is refused: {risky_name!r}', is_refused('c1', risky_name))
check('a repo not attached to that chat is refused', is_refused('c9', 'dev'))
source_file = worktree / 'src' / 'a.py'
source_file.write_text('a = 2\n', encoding='utf-8')
reason = refusal(repos.set_base, 'c1', brain_dir, REPO, 'main')
check(
    'unsaved edits block the switch and the edit is kept',
    bool(reason)
    and source_file.read_text() == 'a = 2\n'
    and first_repo('c1')['base_branch'] == 'dev',
)

# The PR aims at the chosen base.
asyncio.run(work.after_turn('c1', brain_dir, 'sửa a.py'))
pulls = fake.pulls[REPO]
check('the PR opened afterwards targets dev', len(pulls) == 1 and pulls[0]['base']['ref'] == 'dev')
check(
    'the job row records dev as its base',
    github_store.store().get('c1', REPO)['base_branch'] == 'dev',
)
reason = refusal(repos.set_base, 'c1', brain_dir, REPO, 'main')
check('unmerged work (an open PR) blocks the switch', bool(reason) and 'dev' in str(reason))

# Returning to the default drops the choice, deleting the chat forgets it.
repos.attach('c2', brain_dir, brain_dir, [REPO])
repos.set_base('c2', brain_dir, REPO, 'dev')
check('the choice is saved for the chat', repos.session_base('c2', REPO) == 'dev')
repos.set_base('c2', brain_dir, REPO, 'main')
check(
    'returning to the default branch drops the saved choice',
    repos.session_base('c2', REPO) == '' and first_repo('c2')['base_branch'] == 'main',
)
repos.set_base('c2', brain_dir, REPO, 'dev')
repos.forget_session('c2')
check('deleting the chat forgets its choice', repos.session_base('c2', REPO) == '')
check("another chat's choice is left alone", repos.session_base('c1', REPO) == 'dev')

# A chat that picks its base before the worktree exists gets a worktree from that base.
repos._set_session_base('c3', REPO, 'dev')
repos.attach('c3', brain_dir, brain_dir, [REPO])
late_worktree = Path(first_repo('c3')['worktree'])
check(
    'a worktree made after the choice starts from that branch', (late_worktree / 'DEV.md').exists()
)

print()
if failed_checks:
    print(f'FAIL {len(failed_checks)} test: ' + ', '.join(failed_checks))
    sys.exit(1)
print('TẤT CẢ PASS')
