"""GitHub in chat: the model can merge a PRIVATE repo's PR that conflicts with its base.

Run with: python tests/run.py github_conflict_private
(offline: a local fake GitHub served over HTTP; git must be installed)

A conflict turns into a fix round: the chat engine merges the base branch into its worktree and
resolves it. By design the engine's shell holds no GitHub credential, and the clone is partial
(`--filter=blob:none`), so on a private repo it could manage neither half alone (owner,
12/11/2026):
  - `git fetch origin` stopped with "could not read Username";
  - `git merge origin/<base>` stopped with "could not fetch <sha> from promisor remote", because
    the merge needed file contents that had never been downloaded.

Naota now fetches the base and those contents itself, with its token, before the fix round
begins. Covered:
  1. The fix round no longer asks the engine to fetch.
  2. A plain `git merge` with no token in its env merges the CURRENT base, sends GitHub no
     request, and can be finished once the conflict is resolved.
  3. When Naota cannot reach GitHub the fix round waits and starts on a later tick, rather than
     being wasted on a merge that cannot succeed.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ghc-')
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


messages = []
started_turns = []


async def record_message(session_id, text, passed):
    messages.append((session_id, text, passed))


async def record_turn(session_id, text):
    started_turns.append((session_id, text))
    return True


work.configure(
    notify=record_message,
    start_turn=record_turn,
    session_info=lambda session_id: {'title': f'Job {session_id}', 'engine': 'x'},
)
brain_dir = tempfile.mkdtemp(prefix='brain-')
github_repos.connect(GOOD_TOKEN)
jobs = github_store.store
STARTING_FILES = {
    'README.md': 'x\n',
    'src/a.py': 'a = 1\n',
    'docs/guide.md': 'guide v1\n',
    'old.txt': 'to be removed\n',
}


def clone_of(chat):
    return github_repos.session_repos(chat, brain_dir)[0]['clone']


def open_pr(chat, repo):
    """Attach a private repo to a chat and open a PR that edits src/a.py."""
    fake.add_repo(repo, files=STARTING_FILES)
    fake.serve_private(repo)
    github_repos.attach(chat, brain_dir, brain_dir, [repo])
    github_repos.set_checks(brain_dir, repo, [])
    worktree = Path(github_repos.session_repos(chat, brain_dir)[0]['worktree'])
    (worktree / 'src' / 'a.py').write_text("a = 'the chat'\n", encoding='utf-8')
    asyncio.run(work.after_turn(chat, brain_dir, 'change a'))
    return worktree, jobs().get(chat, repo)


def others_push(repo):
    """Others land work on the base: the same line (a conflict), a new file, an edited file."""
    fake.push_to_default(repo, 'src/a.py', "a = 'someone else'\n")
    fake.push_to_default(repo, 'NEW.md', 'landed after the clone\n')
    fake.push_to_default(repo, 'docs/guide.md', 'guide v2\n')


def git_as_engine(args, cwd):
    """git the way the engine's shell runs it: no token. The identity is explicit since CI has none."""
    identity = ['-c', 'user.name=Engine', '-c', 'user.email=engine@test']
    return git(identity + args, cwd, check=False)


def report_conflict_and_tick(repo, job):
    fake.pulls[repo][0]['mergeable'] = False
    fake.set_checks(job['head_sha'], [('test', 'completed', 'success')])
    asyncio.run(work.tick())


def last_line(text):
    stripped = text.strip()
    return stripped.splitlines()[-1] if stripped else ''


# Part 1: the fix round.
worktree, job = open_pr('c1', 'acme/secret')
check("the private repo's PR is open", job['integ'] == 'pr_open' and job['pr_number'] == 1)
others_push('acme/secret')
report_conflict_and_tick('acme/secret', job)
fix_prompt = started_turns[-1][1] if started_turns else ''
check(
    'a conflict on a private repo starts exactly one fix round',
    len(started_turns) == 1 and jobs().get('c1', 'acme/secret')['integ'] == 'conflict',
)
check('the fix round asks to merge the base', 'git merge origin/main' in fix_prompt)
check(
    'the fix round does not ask the engine to fetch (its shell has no token)',
    'git fetch' not in fix_prompt,
)

# Part 2: what the engine's shell can do, where `git` carries no token.
requests_before = len(fake.git_requests)
merge = git_as_engine(['merge', 'origin/main'], worktree)
merge_output = merge.stdout + merge.stderr
check(
    f'the merge needs nothing from GitHub: {last_line(merge_output)}',
    'promisor' not in merge_output and 'could not read' not in merge_output,
)
check('git sent GitHub no request during the merge', len(fake.git_requests) == requests_before)
base_head = fake.branch_sha('acme/secret', 'main')
merge_head = git(
    ['rev-parse', '--verify', '-q', 'MERGE_HEAD'], worktree, check=False
).stdout.strip()
check('the CURRENT base is what gets merged', merge_head == base_head)
conflicted = (worktree / 'src' / 'a.py').read_text(encoding='utf-8')
check(
    'the merge halts at the real conflict',
    merge.returncode != 0 and 'CONFLICT' in merge_output and '<<<<<<<' in conflicted,
)
new_file = worktree / 'NEW.md'
check(
    'files changed only on the base arrive with their contents',
    new_file.is_file()
    and new_file.read_text() == 'landed after the clone\n'
    and (worktree / 'docs' / 'guide.md').read_text() == 'guide v2\n',
)
(worktree / 'src' / 'a.py').write_text("a = 'both'\n", encoding='utf-8')
git(['add', '-A'], worktree)
commit = git_as_engine(['commit', '-q', '--no-edit'], worktree)
parents = git(['rev-list', '--parents', '-n', '1', 'HEAD'], worktree).stdout.split()
check(
    'the merge is completed without a token',
    commit.returncode == 0 and len(parents) == 3 and parents[2] == base_head,
)
check('still no request to GitHub', len(fake.git_requests) == requests_before)

# Part 3: GitHub unreachable, so the round waits and starts later.
offline_worktree, offline_job = open_pr('c2', 'acme/offline')
others_push('acme/offline')
origin_url = git(['remote', 'get-url', 'origin'], clone_of('c2')).stdout.strip()
# The outage sits on the MACHINE side: its own git config (here the process env, which git reads
# as config) points GitHub's host at a dead port. Rewriting `origin` in the clone would test
# something else, since Naota refuses to use the token in a clone whose origin changed
# (test_github_token_isolation).
slot = int(os.environ.get('GIT_CONFIG_COUNT') or 0)
outage_env = {
    'GIT_CONFIG_COUNT': str(slot + 1),
    f'GIT_CONFIG_KEY_{slot}': 'url.http://127.0.0.1:9/.insteadOf',
    f'GIT_CONFIG_VALUE_{slot}': origin_url.rsplit('/', 1)[0] + '/',
}
saved_env = {name: os.environ.get(name) for name in outage_env}
os.environ.update(outage_env)
turns_before = len(started_turns)
report_conflict_and_tick('acme/offline', offline_job)
offline_row = jobs().get('c2', 'acme/offline')
check('no fix round is wasted while the base cannot be fetched', len(started_turns) == turns_before)
check(
    "the job stays on the watcher's list", any(active['sid'] == 'c2' for active in jobs().active())
)
check('the card explains why', 'git fetch' in (offline_row.get('stuck_reason') or ''))
for name, value in saved_env.items():
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value
asyncio.run(work.tick())
check(
    'the fix round starts once GitHub answers again',
    len(started_turns) == turns_before + 1
    and 'git merge origin/main' in started_turns[-1][1]
    and jobs().get('c2', 'acme/offline')['integ'] == 'conflict',
)
asyncio.run(work.tick())
check('and only once', len(started_turns) == turns_before + 1)
offline_merge = git_as_engine(['merge', 'origin/main'], offline_worktree)
offline_output = offline_merge.stdout + offline_merge.stderr
check(
    'that merge needs nothing from GitHub either',
    'CONFLICT' in offline_output and 'promisor' not in offline_output,
)

# The token still never lands on disk or in the engine's shell.
for chat in ('c1', 'c2'):
    git_config = (Path(clone_of(chat)) / '.git' / 'config').read_text()
    check(
        f'{chat}: the git config of the clone holds no token',
        GOOD_TOKEN not in git_config and 'extraheader' not in git_config.lower(),
    )
check(
    'every request git sent carried the token',
    all(authorised for _path, authorised in fake.git_requests),
)

fake.close()
print()
if failed_checks:
    print(f'FAIL {len(failed_checks)} test: ' + ', '.join(failed_checks))
    sys.exit(1)
print('TẤT CẢ PASS')
