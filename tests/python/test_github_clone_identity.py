"""GitHub in chat: the chat's engine can run git in the worktree on a machine with no git identity.

    python tests/run.py github_clone_identity      (no network: a local fake GitHub and bare repos; needs git)

Naota gives its own commits a name through the environment, so its clones never stored
`user.name`. But the engine also runs git in the worktree: a conflict fix round asks it to run
`git merge origin/<base>`. Then git falls back to the machine, and a container or a fresh server
has no identity, so the merge stopped with "empty ident name" or "unable to auto-detect email
address" before it did anything (seen on a CI runner, 12/11/2026).

Now a clone without an identity gets one of its own, the same one Naota commits with. Covered:
  1. A repo attached to a chat: plain git in the worktree knows who is committing.
  2. A conflict fix round: the merge starts, stops on the real conflict and is completed, with the
     same author as Naota's own commits.
  3. A worktree created before this change receives the identity when the fix round is prepared.
  4. An identity the clone already has is left as it is.

The file strips the machine's identity for its own process (no global config, no auto-detection),
so it tests the same thing on a developer laptop as on CI.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ghi-')
# A machine with no git identity: no global or system config, and git may not guess one from the
# login name either.
IDENTITY_VARIABLES = (
    'GIT_AUTHOR_NAME',
    'GIT_AUTHOR_EMAIL',
    'GIT_COMMITTER_NAME',
    'GIT_COMMITTER_EMAIL',
    'EMAIL',
)
for variable in IDENTITY_VARIABLES:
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
import github_work as w  # noqa: E402

_failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failures.append(name)


started_turns = []


async def notify(sid, text, ok):
    pass


async def start_turn(sid, text):
    started_turns.append((sid, text))
    return True


w.configure(
    notify=notify,
    start_turn=start_turn,
    session_info=lambda sid: {'title': f'Job {sid}', 'engine': 'x'},
)


def run(coro):
    return asyncio.run(coro)


BRAIN = tempfile.mkdtemp(prefix='brain-')
github_repos.connect(GOOD_TOKEN)
work_store = github_store.store
WHO = github_repos.identity()
NAOTA_IDENT = f"{WHO['name']} <{WHO['email']}>"


def committer(cwd):
    """The committer plain git reports in `cwd`, as the engine's shell sees it; "" when none."""
    answer = git(['var', 'GIT_COMMITTER_IDENT'], cwd, check=False)
    return answer.stdout.strip() if answer.returncode == 0 else ''


def setup(chat, repo):
    """Create the repo on the fake GitHub, attach it to `chat` and return its worktree."""
    fake.add_repo(repo, files={'README.md': 'x\n', 'src/a.py': 'a = 1\n'})
    github_repos.attach(chat, BRAIN, BRAIN, [repo])
    github_repos.set_checks(BRAIN, repo, [])
    return Path(github_repos.session_repos(chat, BRAIN)[0]['worktree'])


def clone_of(chat):
    return github_repos.session_repos(chat, BRAIN)[0]['clone']


def conflicting_pr(chat, repo, worktree):
    """The chat edits a line, someone else edits the same line on the base, and GitHub reports
    the PR as not mergeable."""
    (worktree / 'src' / 'a.py').write_text("a = 'the chat'\n", encoding='utf-8')
    run(w.after_turn(chat, BRAIN, 'change a'))
    record = work_store().get(chat, repo)
    fake.push_to_default(repo, 'src/a.py', "a = 'someone else'\n")
    fake.pulls[repo][0]['mergeable'] = False
    fake.set_checks(record['head_sha'], [('test', 'completed', 'success')])
    return record


def merge_base(worktree):
    """Run the merge the fix round asks for; return (exit code, combined output)."""
    merged = git(['merge', 'origin/main'], worktree, check=False)
    return merged.returncode, merged.stdout + merged.stderr


check('the test machine itself has no git identity', committer(BRAIN) == '')
check(
    'Naota commits as the connected account, with its noreply address',
    WHO == {'name': 'tester', 'email': '4242+tester@users.noreply.github.com'},
)

# 1. A repo attached to a chat.
first_worktree = setup('c1', 'acme/app')
check('plain git in the worktree knows who commits', NAOTA_IDENT in committer(first_worktree))

# 2. The conflict fix round.
conflicting_pr('c1', 'acme/app', first_worktree)
run(w.tick())
check(
    'the conflict starts a fix round',
    len(started_turns) == 1 and 'git merge origin/main' in started_turns[0][1],
)
exit_code, merge_output = merge_base(first_worktree)
last_line = merge_output.strip().splitlines()[-1] if merge_output.strip() else ''
check(
    f"the engine's merge starts and stops on the real conflict: {last_line}",
    exit_code != 0
    and 'CONFLICT' in merge_output
    and 'ident' not in merge_output
    and 'email' not in merge_output,
)
(first_worktree / 'src' / 'a.py').write_text("a = 'both'\n", encoding='utf-8')
git(['add', '-A'], first_worktree)
finished = git(['commit', '-q', '--no-edit'], first_worktree, check=False)
head_with_parents = git(['rev-list', '--parents', '-n', '1', 'HEAD'], first_worktree).stdout
check(
    'the merge is completed with no identity given on the command line',
    finished.returncode == 0 and len(head_with_parents.split()) == 3,
)
log_format = '--format=%an <%ae>|%cn <%ce>'
signatures = git(['log', '-2', '--first-parent', log_format], first_worktree).stdout.split('\n')
check(
    "the engine's commit and Naota's own commit carry the same author and committer",
    len(signatures) >= 2 and signatures[0] == signatures[1] == f'{NAOTA_IDENT}|{NAOTA_IDENT}',
)

# 3. A worktree created before clones carried an identity.
old_worktree = setup('c2', 'acme/old')
for key in ('user.name', 'user.email'):
    git(['config', '--local', '--unset-all', key], clone_of('c2'), check=False)
check('such a worktree has no committer', committer(old_worktree) == '')
conflicting_pr('c2', 'acme/old', old_worktree)
run(w.tick())
check(
    'preparing the conflict fix round gives it one',
    f"<{WHO['email']}>" in committer(old_worktree) and len(started_turns) == 2,
)
_, old_merge_output = merge_base(old_worktree)
check("and the engine's merge reaches the conflict", 'CONFLICT' in old_merge_output)

# 4. An identity the clone already has is kept.
own_worktree = setup('c3', 'acme/own')
own_clone = clone_of('c3')
git(['config', '--local', 'user.name', 'Someone Else'], own_clone)
git(['config', '--local', 'user.email', 'someone@example.test'], own_clone)
github_repos.ensure_identity(str(own_worktree))
github_repos.attach('c3', BRAIN, BRAIN, ['acme/own'])
check(
    'a name and an address set in the clone are left alone',
    'Someone Else <someone@example.test>' in committer(own_worktree),
)
clone_config = (Path(own_clone) / '.git' / 'config').read_text()
check("the clone's git config still holds no token", GOOD_TOKEN not in clone_config)

fake.close()
print()
if _failures:
    print(f'FAIL {len(_failures)} test: ' + ', '.join(_failures))
    sys.exit(1)
print('TẤT CẢ PASS')
