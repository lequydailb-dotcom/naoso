"""GitHub in chat: the model can merge a PR of a PRIVATE repo that conflicts with its base.

    python tests/run.py github_conflict_private      (no network: local fake GitHub over HTTP; needs git)

A conflict turns into a fix round: the chat's engine merges the base branch into the worktree and
resolves it. By design the engine's shell holds no GitHub credential, and the clone is partial
(`--filter=blob:none`), so on a private repo it could do neither half alone (owner, 12/11/2026):
  - `git fetch origin` stopped with "could not read Username";
  - `git merge origin/<base>` stopped with "could not fetch <sha> from promisor remote", because
    the merge needed file contents that were never downloaded.

Naota now downloads the base and those contents itself, with its token, before the round starts.
Covered:
  1. The fix round no longer asks the engine to fetch.
  2. A plain `git merge` without a token in its environment merges the CURRENT base, sends nothing
     to GitHub, and can be completed once the conflict is resolved.
  3. When Naota cannot reach GitHub, the fix round waits and starts on a later tick rather than
     being spent on a merge that cannot work.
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
import github_work as w  # noqa: E402

_failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failures.append(name)


notices = []
started_turns = []


async def notify(sid, text, ok):
    notices.append((sid, text, ok))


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
FILES = {
    'README.md': 'x\n',
    'src/a.py': 'a = 1\n',
    'docs/guide.md': 'guide v1\n',
    'old.txt': 'to be removed\n',
}


def setup(chat, repo):
    """Attach a private repo to `chat` and open a PR that changes src/a.py."""
    fake.add_repo(repo, files=FILES)
    fake.serve_private(repo)
    github_repos.attach(chat, BRAIN, BRAIN, [repo])
    github_repos.set_checks(BRAIN, repo, [])
    worktree = Path(github_repos.session_repos(chat, BRAIN)[0]['worktree'])
    (worktree / 'src' / 'a.py').write_text("a = 'the chat'\n", encoding='utf-8')
    run(w.after_turn(chat, BRAIN, 'change a'))
    return worktree, work_store().get(chat, repo)


def move_base(repo):
    """Others land work on the base: the same line (a conflict), a new file and an edited one."""
    fake.push_to_default(repo, 'src/a.py', "a = 'someone else'\n")
    fake.push_to_default(repo, 'NEW.md', 'landed after the clone\n')
    fake.push_to_default(repo, 'docs/guide.md', 'guide v2\n')


def engine_git(args, cwd):
    """git the way the engine's shell runs it: no token. The identity is given explicitly
    because a CI runner has none."""
    identity = ['-c', 'user.name=Engine', '-c', 'user.email=engine@test']
    return git(identity + args, cwd, check=False)


def engine_merge(worktree):
    merged = engine_git(['merge', 'origin/main'], worktree)
    return merged, merged.stdout + merged.stderr


def conflict_tick(repo, record):
    """GitHub reports the PR unmergeable with green checks; let the watcher react."""
    fake.pulls[repo][0]['mergeable'] = False
    fake.set_checks(record['head_sha'], [('test', 'completed', 'success')])
    run(w.tick())


def set_env(values):
    for key, value in values.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


# 1. The fix round.
first_worktree, first_record = setup('c1', 'acme/secret')
check(
    'the PR of the private repo is open',
    first_record['integ'] == 'pr_open' and first_record['pr_number'] == 1,
)
move_base('acme/secret')
conflict_tick('acme/secret', first_record)
fix_prompt = started_turns[-1][1] if started_turns else ''
check(
    'a conflict on a private repo starts one fix round',
    len(started_turns) == 1 and work_store().get('c1', 'acme/secret')['integ'] == 'conflict',
)
check('the fix round asks for the merge of the base', 'git merge origin/main' in fix_prompt)
check(
    'the fix round does not ask the engine to fetch (its shell has no token)',
    'git fetch' not in fix_prompt,
)

# 2. What the engine's shell manages on its own: this `git` carries no token.
requests_before = len(fake.git_requests)
merge, merge_output = engine_merge(first_worktree)
last_line = merge_output.strip().splitlines()[-1] if merge_output.strip() else ''
check(
    f'the merge needs nothing from GitHub: {last_line}',
    'promisor' not in merge_output and 'could not read' not in merge_output,
)
check('git made no request to GitHub during the merge', len(fake.git_requests) == requests_before)
base_sha = fake.branch_sha('acme/secret', 'main')
merge_head = git(['rev-parse', '--verify', '-q', 'MERGE_HEAD'], first_worktree, check=False)
check('it is the CURRENT base that is merged', merge_head.stdout.strip() == base_sha)
conflicted = (first_worktree / 'src' / 'a.py').read_text(encoding='utf-8')
check(
    'the merge stops on the real conflict',
    merge.returncode != 0 and 'CONFLICT' in merge_output and '<<<<<<<' in conflicted,
)
new_file = first_worktree / 'NEW.md'
check(
    'files only the base changed arrive with their contents',
    new_file.is_file()
    and new_file.read_text() == 'landed after the clone\n'
    and (first_worktree / 'docs' / 'guide.md').read_text() == 'guide v2\n',
)
(first_worktree / 'src' / 'a.py').write_text("a = 'both'\n", encoding='utf-8')
git(['add', '-A'], first_worktree)
finished = engine_git(['commit', '-q', '--no-edit'], first_worktree)
parents = git(['rev-list', '--parents', '-n', '1', 'HEAD'], first_worktree).stdout.split()
check(
    'the merge is completed without a token',
    finished.returncode == 0 and len(parents) == 3 and parents[2] == base_sha,
)
check('still no request to GitHub', len(fake.git_requests) == requests_before)

# 3. GitHub out of reach: the round waits, then starts.
second_worktree, second_record = setup('c2', 'acme/offline')
move_base('acme/offline')
second_clone = github_repos.session_repos('c2', BRAIN)[0]['clone']
real_address = git(['remote', 'get-url', 'origin'], second_clone).stdout.strip()
# The outage sits on the MACHINE's side: its own git config (here the process environment, which
# git reads as config) points GitHub's host at a dead port. Rewriting `origin` in the clone would
# test something else, since Naota refuses to use the token in a clone whose origin was changed
# (test_github_token_isolation).
slot = int(os.environ.get('GIT_CONFIG_COUNT') or 0)
outage = {
    'GIT_CONFIG_COUNT': str(slot + 1),
    f'GIT_CONFIG_KEY_{slot}': 'url.http://127.0.0.1:9/.insteadOf',
    f'GIT_CONFIG_VALUE_{slot}': real_address.rsplit('/', 1)[0] + '/',
}
saved_env = {key: os.environ.get(key) for key in outage}
os.environ.update(outage)
turns_before = len(started_turns)
conflict_tick('acme/offline', second_record)
waiting = work_store().get('c2', 'acme/offline')
check(
    'no fix round is spent while the base cannot be downloaded', len(started_turns) == turns_before
)
check(
    "the job stays on the watcher's list",
    any(item['sid'] == 'c2' for item in work_store().active()),
)
check('the card says why', 'git fetch' in (waiting.get('stuck_reason') or ''))
set_env(saved_env)
run(w.tick())
check(
    'the fix round starts once GitHub answers again',
    len(started_turns) == turns_before + 1
    and 'git merge origin/main' in started_turns[-1][1]
    and work_store().get('c2', 'acme/offline')['integ'] == 'conflict',
)
run(w.tick())
check('and only once', len(started_turns) == turns_before + 1)
_, second_output = engine_merge(second_worktree)
check(
    'that merge needs nothing from GitHub either',
    'CONFLICT' in second_output and 'promisor' not in second_output,
)

# The token still never reaches the disk or the engine's shell.
for chat in ('c1', 'c2'):
    clone = github_repos.session_repos(chat, BRAIN)[0]['clone']
    config_text = (Path(clone) / '.git' / 'config').read_text()
    check(
        f"{chat}: the clone's git config holds no token",
        GOOD_TOKEN not in config_text and 'extraheader' not in config_text.lower(),
    )
check(
    'every request git made carried the token',
    all(carried for _path, carried in fake.git_requests),
)

fake.close()
print()
if _failures:
    print(f'FAIL {len(_failures)} test: ' + ', '.join(_failures))
    sys.exit(1)
print('TẤT CẢ PASS')
