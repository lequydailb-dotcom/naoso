"""GitHub in chat, phase G3: commit, push, PR, CI per commit, fix rounds and idempotency (spec sections 8-9).

    python tests/run.py github_ci      (offline: a local fake GitHub plus bare repos; git and bash required)

Acceptance criteria pinned by this file:
  8.  A fresh commit never carries over the green CI of the commit before it.
  9.  "No checks at all" is never treated as green.
  10. Replayed events or a restart never open a second PR, a second fix round or a second notice.
  13. After 3 fix rounds the job is stuck, with its reason, in the chat it belongs to.
Also covered: the red-on-base rule, a single rerun for runner failures, cancelled CI, required
checks, a PR merged or closed by a person, and the fallback when no automatic turn can start.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ghci-')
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

failures = []
APP, LIB = 'acme/app', 'acme/lib'


def check(name, cond):
    print(f"{'ok  ' if cond else 'FAIL'} {name}")
    if not cond:
        failures.append(name)


posted, turns = [], []


async def notify(sid, text, ok):
    posted.append((sid, text, ok))


async def start_turn(sid, text):
    turns.append((sid, text))
    return True


w.configure(
    notify=notify,
    start_turn=start_turn,
    session_info=lambda sid: {
        'title': 'Sửa lỗi đăng nhập',
        'engine': 'anthropic-cli',
        'model': 'opus',
    },
)
BRAIN = tempfile.mkdtemp(prefix='brain-')
fake.add_repo(APP, files={'README.md': 'app\n', 'src/a.py': 'a = 1\n'})
github_repos.connect(GOOD_TOKEN)
github_repos.attach('chat', BRAIN, BRAIN, [APP])
worktree = Path(github_repos.session_repos('chat', BRAIN)[0]['worktree'])
github_repos.set_checks(BRAIN, APP, [{'run': 'true'}])
# Merging (default on since G4) belongs to test_github_merge.py; this file is about CI per commit.
github_repos.set_auto_merge(BRAIN, APP, False)


def row():
    return github_store.store().get('chat', APP)


def tick():
    asyncio.run(w.tick())


def change_and_turn(value, message):
    (worktree / 'src/a.py').write_text(f'a = {value}\n', encoding='utf-8')
    asyncio.run(w.after_turn('chat', BRAIN, message))


def fail_head(job_id=None, name='test'):
    check_run = (
        (name, 'completed', 'failure') if job_id is None else (name, 'completed', 'failure', job_id)
    )
    fake.set_checks(row()['head_sha'], [check_run])


def pr_body():
    return fake.pulls[APP][0]['body']


def rerun_error():
    try:
        asyncio.run(w.rerun_ci('chat', APP))
        return ''
    except github_repos.RepoError as exc:
        return str(exc)


# === aggregate(), a pure function ===
def run_of(name, status, conclusion):
    return {'name': name, 'status': status, 'conclusion': conclusion, 'url': '', 'job_id': 0}


done = lambda name, conclusion: run_of(name, 'completed', conclusion)  # noqa: E731
check("with no checks the result is 'none'", w.aggregate([], None) == 'none')
check(
    "a single check still going makes it 'running'",
    w.aggregate([done('a', 'success'), run_of('b', 'in_progress', '')], None) == 'running',
)
check(
    "any failure makes it 'red'",
    w.aggregate([done('a', 'failure'), done('b', 'success')], None) == 'red',
)
check(
    "criterion 9: everything skipped is 'no_ci', never green",
    w.aggregate([done('a', 'skipped')], None) == 'no_ci',
)
check(
    'cancelled does not count as green', w.aggregate([done('a', 'cancelled')], None) == 'cancelled'
)
check(
    'a skipped check beside a success is green',
    w.aggregate([done('a', 'skipped'), done('b', 'success')], None) == 'green',
)
check(
    'a required check that has not shown up yet keeps it running',
    w.aggregate([done('lint', 'success')], ['lint', 'test']) == 'running',
)
check(
    'only the required checks are counted',
    w.aggregate([done('test', 'success'), done('extra', 'failure')], ['test']) == 'green',
)

# === First push ===
change_and_turn(2, 'sửa giúp anh lỗi đăng nhập')
state = row()
check(
    'the gate passed and the branch was named from the chat title',
    state['branch'].startswith('naota/sua-loi-dang-nhap-'),
)
check('GitHub has the commit', fake.branch_sha(APP, state['branch']) == state['head_sha'] != '')
pulls = fake.pulls[APP]
check(
    'a draft PR targets the default branch',
    len(pulls) == 1 and pulls[0]['draft'] and pulls[0]['base']['ref'] == 'main',
)
check(
    'the PR body lists the local checks and the engine',
    'Local checks' in pr_body() and 'anthropic-cli' in pr_body(),
)
check(
    'state: the pushed commit waits for CI and the PR is open',
    state['ci'] == 'pending' and state['integ'] == 'pr_open' and state['pr_number'] == 1,
)
check(
    'the chat hears about the push and the PR',
    any('PR #1' in text and ok for _, text, ok in posted),
)
author = git(['log', '-1', '--format=%an <%ae>'], worktree).stdout.strip()
check(
    'the commit author is the connected account',
    author == 'tester <4242+tester@users.noreply.github.com>',
)
before = len(posted)
asyncio.run(w.after_turn('chat', BRAIN, 'còn gì không'))
check(
    'a turn with no changes pushes nothing and posts nothing',
    len(fake.pulls[APP]) == 1 and len(posted) == before,
)

# === CI runs, then goes green ===
first_sha = state['head_sha']
fake.set_checks(first_sha, [('test', 'in_progress', None)])
tick()
check('while checks run, ci is running', row()['ci'] == 'running')
fake.set_checks(first_sha, [('test', 'completed', 'success')])
tick()
state = row()
check('green CI makes the PR ready to merge', state['ci'] == 'green' and state['integ'] == 'ready')
check('the draft PR gets marked ready for review', ('POST', '/graphql') in fake.calls)
check(
    'the chat is told it is ready',
    any('PR #1' in text and ('sẵn sàng' in text or 'ready' in text) for _, text, _ in posted),
)

# === Criterion 8: green is not inherited by a new commit ===
change_and_turn(3, 'đổi thành 3')
state = row()
check('the second push reuses the PR', len(fake.pulls[APP]) == 1 and state['pr_number'] == 1)
check(
    'criterion 8: the new commit starts out pending, not green',
    state['head_sha'] != first_sha and state['ci'] == 'pending' and state['integ'] == 'pr_open',
)
tick()
check(
    'criterion 8: still not green while the new commit has no result',
    row()['ci'] in ('pending', 'running') and row()['integ'] == 'pr_open',
)
second_sha = row()['head_sha']

# === Someone else pushes to the branch: the stored head follows GitHub ===
outsider = Path(tempfile.mkdtemp(prefix='other-'))
git(['clone', '-q', fake.repos[APP]['bare'], str(outsider)], outsider.parent)
for args in (
    ['config', 'user.email', 'o@o'],
    ['config', 'user.name', 'O'],
    ['checkout', '-q', state['branch']],
):
    git(args, outsider)
(outsider / 'x.txt').write_text('x\n', encoding='utf-8')
for args in (
    ['add', '-A'],
    ['commit', '-qm', 'outside'],
    ['push', '-q', 'origin', state['branch']],
):
    git(args, outsider)
fake.set_checks(second_sha, [('test', 'completed', 'success')])
tick()
check(
    "another person's commit replaces the stored one and the old green is ignored",
    row()['head_sha'] == fake.branch_sha(APP, state['branch']) != second_sha
    and row()['ci'] in ('pending', 'running'),
)
git(['pull', '-q', 'origin', state['branch']], worktree)
third_sha = row()['head_sha']

# === Red: one fix round with the logs, duplicates change nothing ===
fake.set_checks(third_sha, [('test', 'completed', 'failure', 501)])
fake.logs[501] = 'FAILED tests/test_a.py::test_login - AssertionError\n'
tick()
check('red CI starts a single fix turn in the same chat', len(turns) == 1 and turns[0][0] == 'chat')
fix_prompt = turns[0][1]
check(
    'the fix turn has the marker, the round number and the log',
    fix_prompt.startswith(w.FIX_MARKER) and '1/3' in fix_prompt and 'test_login' in fix_prompt,
)
check(
    'the fix prompt says to reproduce first and never skip tests',
    'tái hiện' in fix_prompt and 'KHÔNG bỏ qua' in fix_prompt,
)
before = len(posted)
tick()
tick()
check(
    'criterion 10: more ticks start no second round and post nothing new',
    len(turns) == 1 and len(posted) == before,
)
github_store._STORE = None  # simulate a restart: a new store object on the same database
tick()
check('criterion 10: after a restart the same red commit starts no second round', len(turns) == 1)

# === Criterion 13: three rounds, then stuck ===
for i in range(3):
    # Each fix turn passes its own message (with the marker), so the rounds keep counting.
    change_and_turn(10 + i, turns[-1][1])
    fail_head(600 + i)
    tick()
state = row()
check(
    'criterion 13: 3 rounds later the job is stuck',
    state['exec'] == 'stuck' and '3' in state['stuck_reason'],
)
check('criterion 13: exactly 3 fix turns ran', len(turns) == 3)
last_sid, last_text, last_ok = posted[-1]
check(
    'criterion 13: the stuck reason is posted in the same chat',
    last_sid == 'chat' and last_ok is False and '3' in last_text,
)
asyncio.run(w.after_turn('chat', BRAIN, 'thử cách khác xem'))
check('a new instruction from the person resets the rounds', row()['fix_rounds'] == 0)

# === The base branch is red too: not this chat's failure ===
base_sha = fake.branch_sha(APP, 'main')
fake.set_checks(base_sha, [('test', 'completed', 'failure')])
change_and_turn(99, 'làm lại')
fail_head(700)
turns_before = len(turns)
tick()
check(
    'with the base branch red as well there is no fix round, just stuck with the reason',
    len(turns) == turns_before and row()['exec'] == 'stuck' and 'main' in row()['stuck_reason'],
)
fake.checks.pop(base_sha, None)

# === A runner failure gets one rerun ===
change_and_turn(100, 'lại')
fail_head(801)
fake.logs[801] = 'Error: The runner has received a shutdown signal.\n'
turns_before = len(turns)
tick()
check(
    'a runner failure is rerun once instead of a fix round',
    801 in fake.reruns and len(turns) == turns_before,
)
tick()
check(
    'failing again on the same commit is real, so a fix round starts',
    len(turns) == turns_before + 1,
)

# === A red job without any log (the job never ran) ===
change_and_turn(200, 'log trống')
fail_head(901, 'Build')
fake.log_status[901] = 404
turns_before = len(turns)
tick()
check(
    'no log means the job never ran: one rerun, no fix round',
    901 in fake.reruns and len(turns) == turns_before,
)
tick()
check(
    'red again without a log: the fix round says the job never ran rather than guessing at a bug',
    len(turns) == turns_before + 1 and 'chưa hề chạy' in turns[-1][1] and 'Actions' in turns[-1][1],
)

change_and_turn(201, 'log bị chặn')
fail_head(902, 'Build')
fake.log_status[902] = 403
turns_before = len(turns)
tick()
check(
    'a log GitHub refuses means the token lacks a permission: no rerun, the round names Actions (Read)',
    902 not in fake.reruns
    and len(turns) == turns_before + 1
    and 'Actions' in turns[-1][1]
    and '403' in turns[-1][1],
)

# === A person asks for a rerun of the red CI (naota_github op=rerun) ===
turns_before, before = len(turns), len(posted)
result = asyncio.run(w.rerun_ci('chat', APP))
check(
    'rerun_ci reruns the failed Actions job at the head of the PR',
    result['rerun'] == ['Build']
    and fake.reruns[-1] == 902
    and row()['ci'] == 'running'
    and row()['exec'] == 'running',
)
check(
    'rerun_ci posts to the chat',
    len(posted) == before + 1 and posted[-1][0] == 'chat' and posted[-1][2] is True,
)
tick()
check(
    "red again after the person's rerun: a new notice and a new fix round on that commit",
    len(turns) == turns_before + 1 and any('Build' in text for _, text, _ in posted[before + 1 :]),
)
tick()
check(
    'criterion 10 holds after a rerun too: further ticks start nothing',
    len(turns) == turns_before + 1,
)

fake.rerun_status = 403
denied = rerun_error()
fake.rerun_status = None
check(
    'a rerun GitHub refuses says the token needs Actions Read and write', 'Read and write' in denied
)

fake.set_checks(row()['head_sha'], [('Build', 'completed', 'success', 903)])
nothing = rerun_error()
check(
    'with nothing red, rerun_ci refuses instead of rerunning a green job',
    bool(nothing) and 903 not in fake.reruns,
)

# === Cancelled ===
change_and_turn(101, 'lại nữa')
fake.set_checks(row()['head_sha'], [('test', 'completed', 'cancelled')])
tick()
check('cancelled CI is stuck, not green', row()['ci'] == 'cancelled' and row()['exec'] == 'stuck')

# === Criterion 9: no checks whatsoever ===
change_and_turn(102, 'tiếp')
w.NO_CI_GRACE_S = 0
tick()
state = row()
check(
    'criterion 9: no checks after the grace period is no_ci, never green',
    state['ci'] == 'no_ci' and state['integ'] == 'ready',
)
check(
    'the chat hears that Naota will not auto-merge without CI',
    any('CI' in text for _, text, _ in posted[-1:]),
)
w.NO_CI_GRACE_S = 180

# === Required checks ===
fake.required[(APP, 'main')] = ['test']
change_and_turn(103, 'tiếp nữa')
fake.set_checks(
    row()['head_sha'], [('test', 'completed', 'success'), ('optional', 'completed', 'failure')]
)
tick()
check('with branch protection only the required checks decide', row()['ci'] == 'green')
fake.required.pop((APP, 'main'))

# === A person merges or closes the PR ===
fake.pulls[APP][0].update(merged=True, state='closed', merge_commit_sha='abc123')
tick()
check('a PR merged on GitHub shows as merged here', row()['integ'] == 'merged')
fake.add_repo(LIB)
github_repos.attach('chat2', BRAIN, BRAIN, [LIB])
lib_tree = Path(github_repos.session_repos('chat2', BRAIN)[0]['worktree'])
(lib_tree / 'README.md').write_text('changed\n', encoding='utf-8')
github_repos.set_checks(BRAIN, LIB, [])
asyncio.run(w.after_turn('chat2', BRAIN, 'đổi readme'))
fake.pulls[LIB][0]['state'] = 'closed'
tick()


def lib_row():
    return github_store.store().get('chat2', LIB)


check('a PR closed without merging is stuck with the reason', lib_row()['exec'] == 'stuck')

# === No automatic turn possible (after a restart) ===
w.configure(start_turn=None)
w._start_turn = None
(lib_tree / 'README.md').write_text('changed again\n', encoding='utf-8')
github_repos.set_checks(BRAIN, LIB, [{'run': 'false'}])
asyncio.run(w.after_turn('chat2', BRAIN, 'đổi tiếp'))
check(
    'without an automatic turn the chat is asked to carry on',
    lib_row()['exec'] == 'stuck' and posted[-1][0] == 'chat2' and posted[-1][2] is False,
)

# === A busy job blocks removal ===
github_repos.set_checks(BRAIN, LIB, [])
github_store.store().update('chat2', LIB, ci='running', exec='done')
check('removing the repo from the brain is blocked while a job runs', w.busy_jobs(BRAIN, LIB) != [])

# === Icons ===
icon = github_store.icon


def job(**fields):
    base = {'exec': 'done', 'ci': 'green', 'integ': 'ready', 'head_sha': 'x', 'post_merge': ''}
    return {**base, **fields}


untouched = job(exec='idle', ci='none', integ='no_pr', head_sha='')
check(
    'icon: work in progress shows as working, with a count',
    icon([job(ci='running'), job()])
    == {'state': 'working', 'running': 1, 'sub': 'waiting_ci', 'merged_warning': False},
)
check('icon: everything ready reads ready', icon([job()])['state'] == 'ready')
check(
    'icon: one conflict is broken even beside a ready repo',
    icon([job(), job(integ='conflict')])['state'] == 'broken',
)
check(
    'icon: merged with a red post-merge check stays merged, with a warning',
    icon([job(integ='merged', post_merge='red')])
    == {'state': 'merged', 'running': 0, 'sub': '', 'merged_warning': True},
)
check('icon: no GitHub work means no icon', icon([])['state'] == '')
check(
    'icon: a merged repo beside an untouched one reads merged, not working ',
    icon([job(integ='merged'), untouched])['state'] == 'merged',
)
check('icon: only untouched repos means no icon', icon([untouched])['state'] == '')
check(
    'icon: an untouched repo still running its first gate shows as working',
    icon([job(integ='merged'), dict(untouched, exec='running')])['state'] == 'working',
)
check(
    'icon: a repo stuck at its first gate needs a person',
    icon([job(integ='merged'), dict(untouched, exec='stuck')])['state'] == 'broken',
)

fake.close()
print()
if failures:
    print(f'FAIL {len(failures)} test: ' + ', '.join(failures))
    sys.exit(1)
print('TẤT CẢ PASS')
