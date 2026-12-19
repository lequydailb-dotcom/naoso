"""GitHub in chat: the chat engine can run git in its worktree on a machine with no git identity.

Run with: python tests/run.py github_clone_identity
(offline: a local fake GitHub and bare repos; git must be installed)

Naota names itself through the environment of its own commits, so its clones never stored
`user.name`. But the engine runs git in the worktree as well: a conflict fix round asks it for
`git merge origin/<base>`. There git falls back to the machine, and a container or a fresh server
has no identity to give, so the merge aborted with "empty ident name" or "unable to auto-detect
email address" before doing anything (seen on a CI runner, 12/11/2026).

A clone without an identity now gets one of its own, the same one Naota commits with. Covered:
  1. A repo attached to a chat: plain git in the worktree knows who is committing.
  2. A conflict fix round: the merge starts, stops at the real conflict, and is completed, with
     the same author as Naota's own commits.
  3. A worktree created before this change receives the identity while the fix round is prepared.
  4. An identity the clone already has is left alone.

This file strips the machine of any identity for itself (no global config, no auto-detection), so
it tests the same thing on a developer laptop and on CI.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ghi-')
# Simulate a machine without a git identity: no global or system config, and no guessing one
# from the login name.
IDENTITY_VARS = (
    'GIT_AUTHOR_NAME',
    'GIT_AUTHOR_EMAIL',
    'GIT_COMMITTER_NAME',
    'GIT_COMMITTER_EMAIL',
    'EMAIL',
)
for variable in IDENTITY_VARS:
    os.environ.pop(variable, None)
os.environ.update(
    GIT_CONFIG_GLOBAL=os.devnull,
    GIT_CONFIG_NOSYSTEM='1',
    GIT_CONFIG_COUNT='1',
    GIT_CONFIG_KEY_0='user.useConfigOnly',
    GIT_CONFIG_VALUE_0='true',
)
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from _fake_github import FakeGitHub, GOOD_TOKEN, git  # noqa: E402

fake = FakeGitHub()
os.environ['NAOTA_GITHUB_API'] = fake.url

import github_repos  # noqa: E402
import github_store  # noqa: E402
import github_work as work  # noqa: E402

failed_checks = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


started_turns = []


async def ignore_message(session_id, text, passed):
    pass


async def record_turn(session_id, text):
    started_turns.append((session_id, text))
    return True


work.configure(
    notify=ignore_message,
    start_turn=record_turn,
    session_info=lambda session_id: {'title': f'Job {session_id}', 'engine': 'x'},
)
brain_dir = tempfile.mkdtemp(prefix='brain-')
github_repos.connect(GOOD_TOKEN)
naota_identity = github_repos.identity()
NAOTA_SIGNATURE = f'{naota_identity["name"]} <{naota_identity["email"]}>'


def committer(cwd):
    """Who plain git says is committing in `cwd`, as the engine's shell sees it ('' if nobody)."""
    probe = git(['var', 'GIT_COMMITTER_IDENT'], cwd, check=False)
    if probe.returncode != 0:
        return ''
    return probe.stdout.strip()


def attach_repo(chat, repo):
    fake.add_repo(repo, files={'README.md': 'x\n', 'src/a.py': 'a = 1\n'})
    github_repos.attach(chat, brain_dir, brain_dir, [repo])
    github_repos.set_checks(brain_dir, repo, [])
    return Path(chat_repo(chat)['worktree'])


def chat_repo(chat):
    return github_repos.session_repos(chat, brain_dir)[0]


def make_conflicting_pr(chat, repo, worktree):
    """The chat edits a line, someone else edits the same line on the base, the PR is unmergeable."""
    (worktree / 'src' / 'a.py').write_text("a = 'the chat'\n", encoding='utf-8')
    asyncio.run(work.after_turn(chat, brain_dir, 'change a'))
    job = github_store.store().get(chat, repo)
    fake.push_to_default(repo, 'src/a.py', "a = 'someone else'\n")
    fake.pulls[repo][0]['mergeable'] = False
    fake.set_checks(job['head_sha'], [('test', 'completed', 'success')])
    return job


def merge_base(worktree):
    result = git(['merge', 'origin/main'], worktree, check=False)
    return result, result.stdout + result.stderr


check('the test machine itself has no git identity', committer(brain_dir) == '')
check(
    'Naota commits as the connected account with its noreply address',
    naota_identity == {'name': 'tester', 'email': '4242+tester@users.noreply.github.com'},
)

# Case 1: a repo attached to a chat.
worktree = attach_repo('c1', 'acme/app')
check('plain git in the worktree knows who commits', NAOTA_SIGNATURE in committer(worktree))

# Case 2: the conflict fix round.
make_conflicting_pr('c1', 'acme/app', worktree)
asyncio.run(work.tick())
check(
    'the conflict triggers a fix round',
    len(started_turns) == 1 and 'git merge origin/main' in started_turns[0][1],
)
merge, merge_output = merge_base(worktree)
last_line = merge_output.strip().splitlines()[-1] if merge_output.strip() else ''
check(
    f"the engine's merge starts and halts at the real conflict: {last_line}",
    merge.returncode != 0
    and 'CONFLICT' in merge_output
    and 'ident' not in merge_output
    and 'email' not in merge_output,
)
(worktree / 'src' / 'a.py').write_text("a = 'both'\n", encoding='utf-8')
git(['add', '-A'], worktree)
commit = git(['commit', '-q', '--no-edit'], worktree, check=False)
log_lines = git(
    ['log', '-2', '--first-parent', '--format=%an <%ae>|%cn <%ce>'], worktree
).stdout.split('\n')
parents = git(['rev-list', '--parents', '-n', '1', 'HEAD'], worktree).stdout.split()
check(
    'the merge completes without an identity on the command line',
    commit.returncode == 0 and len(parents) == 3,
)
expected_pair = f'{NAOTA_SIGNATURE}|{NAOTA_SIGNATURE}'
check(
    "the engine's commit and Naota's own commit share author and committer",
    len(log_lines) >= 2 and log_lines[0] == log_lines[1] == expected_pair,
)

# Case 3: a worktree made before clones carried an identity.
old_worktree = attach_repo('c2', 'acme/old')
old_clone = chat_repo('c2')['clone']
for key in ('user.name', 'user.email'):
    git(['config', '--local', '--unset-all', key], old_clone, check=False)
check('such a worktree has no committer', committer(old_worktree) == '')
make_conflicting_pr('c2', 'acme/old', old_worktree)
asyncio.run(work.tick())
check(
    'preparing the fix round gives it one',
    f'<{naota_identity["email"]}>' in committer(old_worktree) and len(started_turns) == 2,
)
_, old_merge_output = merge_base(old_worktree)
check("and the engine's merge gets as far as the conflict", 'CONFLICT' in old_merge_output)

# Case 4: an identity already in the clone is kept.
own_worktree = attach_repo('c3', 'acme/own')
own_clone = chat_repo('c3')['clone']
git(['config', '--local', 'user.name', 'Someone Else'], own_clone)
git(['config', '--local', 'user.email', 'someone@example.test'], own_clone)
github_repos.ensure_identity(str(own_worktree))
github_repos.attach('c3', brain_dir, brain_dir, ['acme/own'])
check(
    'a name and address set in the clone are not overwritten',
    'Someone Else <someone@example.test>' in committer(own_worktree),
)
git_config = (Path(own_clone) / '.git' / 'config').read_text()
check('the git config of the clone still has no token', GOOD_TOKEN not in git_config)

fake.close()
print()
if failed_checks:
    print(f'FAIL {len(failed_checks)} test: ' + ', '.join(failed_checks))
    sys.exit(1)
print('TẤT CẢ PASS')
