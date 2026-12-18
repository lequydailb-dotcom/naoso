"""GitHub in chat: a failed push is retried, never left for the person to discover.

    python tests/run.py github_push_retry      (no network: local fake GitHub and bare repos; needs git and bash)

What happened: the gate was green, then the push failed with git's raw "could not read Username
... terminal prompts disabled"; the person signed in to GitHub again and asked three times to push
and merge, and nothing ran. The gate remembered the worktree state, so every later turn counted as
"nothing changed", and the stuck reason was reset to "idle". This file replays that and checks
every way back: the next turn, the watcher, a reconnect, the button.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ghpr-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from _fake_github import FakeGitHub, GOOD_TOKEN  # noqa: E402

fake = FakeGitHub()
os.environ['NAOTA_GITHUB_API'] = fake.url

import github_repos  # noqa: E402
import github_store  # noqa: E402
import github_work as w  # noqa: E402

_failures = []
REPO = 'acme/app'


def expect(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failures.append(name)


notices = []
started_turns = []
job = {'text': 'thêm dấu chấm đỏ cho tin chưa đọc'}


async def notify(sid, text, ok):
    notices.append((sid, text, ok))


async def start_turn(sid, text):
    started_turns.append((sid, text))
    return True


w.configure(
    notify=notify,
    start_turn=start_turn,
    session_info=lambda sid: {
        'title': 'Chấm đỏ',
        'task': job['text'],
        'engine': 'anthropic-cli',
        'model': 'opus',
    },
)


def run(coro):
    return asyncio.run(coro)


BRAIN = tempfile.mkdtemp(prefix='brain-')
fake.add_repo(REPO, files={'README.md': 'app\n', 'src/a.py': 'a = 1\n'})
github_repos.connect(GOOD_TOKEN)
github_repos.attach('chat', BRAIN, BRAIN, [REPO])
worktree = Path(github_repos.session_repos('chat', BRAIN)[0]['worktree'])
gate_runs = []
github_repos.set_checks(BRAIN, REPO, [{'run': 'true'}])
real_run_gate = w.github_gate.run_gate


def counting_gate(*a, **kw):
    gate_runs.append(1)
    return real_run_gate(*a, **kw)


w.github_gate.run_gate = counting_gate
github_repos.set_auto_merge(BRAIN, REPO, False)
work_store = github_store.store


def record():
    return work_store().get('chat', REPO)


def change_code(value):
    (worktree / 'src/a.py').write_text(f'a = {value}\n', encoding='utf-8')


def remote_head(branch):
    return fake.branch_sha(REPO, branch)


# -- The push refused the way the owner saw it: git asks for a username it cannot type --
real_git = github_repos.git
push_refused = {'on': True}
PROMPT_ERROR = (
    "fatal: could not read Username for 'https://github.com': terminal prompts disabled\n"
)


def git_refusing_push(args, cwd, **kw):
    if push_refused['on'] and args and args[0] == 'push':
        return subprocess.CompletedProcess(['git'] + list(args), 128, '', PROMPT_ERROR)
    return real_git(args, cwd, **kw)


github_repos.git = git_refusing_push
change_code(2)
run(w.after_turn('chat', BRAIN, job['text']))
row = record()
expect(
    'a refused push leaves the row stuck with a pending retry',
    row['exec'] == 'stuck' and w.ship_failed(row).get('kind') == 'auth',
)
last_notice = notices[-1] if notices else None
expect(
    "the chat gets plain words, not git's prompt error",
    last_notice
    and last_notice[2] is False
    and 'could not read Username' not in last_notice[1]
    and ('Kết nối' in last_notice[1] or 'Connections' in last_notice[1]),
)
expect('nothing reached GitHub', not fake.pulls.get(REPO) and row['branch'])
branch = row['branch']
title = row['title']
gate_runs_before = len(gate_runs)

# -- The person reconnects and asks to push (the turn that used to do nothing) --
job['text'] = 'ok đẩy lên github rồi merge giúp anh luôn nhé'
notices_before = len(notices)
run(w.after_turn('chat', BRAIN, job['text']))
row = record()
expect(
    'still refused: the retry ran and kept the failure showing (never a silent idle)',
    row['exec'] == 'stuck' and row['stuck_reason'] and w.ship_failed(row).get('tries') == 2,
)
expect(
    'the same failure on the same commit is not announced twice',
    len(notices) == notices_before,
)
expect(
    'the retry did not rerun the local checks for unchanged code',
    len(gate_runs) == gate_runs_before,
)
prompt = github_repos.prompt_block('chat', BRAIN)
expect(
    'the prompt tells the model the real state and not to refuse',
    'CHƯA lên GitHub' in prompt and 'KHÔNG nói là mình không được làm' in prompt,
)

# -- The watcher waits out the backoff, then retries by itself --
expect(
    'the watcher lists the row',
    [item['full_name'] for item in work_store().ship_pending()] == [REPO],
)
expect('the watcher does not retry before the wait is over', run(w.retry_due()) == 0)
push_refused['on'] = False
expect('a reconnect retries right away, whatever the wait', run(w.retry_due(force=True)) == 1)
row = record()
pulls = fake.pulls[REPO]
expect(
    'pushed: PR open, CI pending, nothing owed any more',
    row['exec'] == 'done'
    and row['integ'] == 'pr_open'
    and row['ci'] == 'pending'
    and not w.ship_failed(row)
    and len(pulls) == 1
    and remote_head(branch) == row['head_sha'],
)
expect(
    "the PR keeps the branch and the name of the original job, not the 'push it' message",
    row['branch'] == branch
    and row['title'] == title
    and pulls[0]['title'] == title
    and 'dấu chấm đỏ' in pulls[0]['body']
    and 'merge giúp' not in pulls[0]['body'],
)
expect(
    'the chat hears it went through',
    any('PR #1' in text and ok for _, text, ok in notices[notices_before:]),
)
expect('nothing left to retry', work_store().ship_pending() == [])

# -- The button: a person retries and is told why when it still fails --
change_code(3)
push_refused['on'] = True
job['text'] = 'đổi thành 3'
run(w.after_turn('chat', BRAIN, job['text']))
expect("a second job's refused push is owed again", w.ship_failed(record()).get('kind') == 'auth')
try:
    run(w.retry_ship('chat', REPO, by_person=True))
    button_error = ''
except github_repos.RepoError as error:
    button_error = str(error)
expect('the button reports why it is still refused', 'GitHub' in button_error)
push_refused['on'] = False
row = run(w.retry_ship('chat', REPO, by_person=True))
expect(
    'the button pushes once GitHub accepts',
    not w.ship_failed(row)
    and row['head_sha'] == remote_head(branch)
    and len(fake.pulls[REPO]) == 1,
)

# -- No token at all: refused before git runs, with the same wording --
github_repos.git = real_git
change_code(4)
github_repos.disconnect()
run(w.after_turn('chat', BRAIN, 'đổi thành 4'))
expect(
    'not connected: the push is owed with the sign-in reason',
    w.ship_failed(record()).get('kind') == 'auth',
)
expect('the watcher does nothing while GitHub is not connected', run(w.retry_due(force=True)) == 0)
github_repos.connect(GOOD_TOKEN)


async def reconnect_hook():
    w.on_connected()  # what the Connections routes call after a successful connect or sign-in
    await asyncio.gather(*list(w._BG_TASKS))


run(reconnect_hook())
expect(
    'connected again: the reconnect hook pushes the owed commit',
    not w.ship_failed(record()) and record()['head_sha'] == remote_head(branch),
)


# -- How each git failure is classified --
def failure_kind(output):
    return w.push_error(output, 'x', 'a/b').kind


PUSH_FAILURES = (
    ('401 reads as sign-in', "fatal: Authentication failed for 'https://github.com/a/b'", 'auth'),
    (
        '403 reads as permission',
        'remote: Permission to a/b.git denied to bot.\nfatal: unable to access: '
        'The requested URL returned error: 403',
        'perm',
    ),
    (
        'non-fast-forward is never overwritten',
        ' ! [rejected] HEAD -> x (fetch first)',
        'diverged',
    ),
    (
        'anything else is retried later',
        'fatal: unable to access: Could not resolve host',
        'other',
    ),
)
for label, output, wanted in PUSH_FAILURES:
    expect(label, failure_kind(output) == wanted)
expect(
    'the backoff grows',
    w.SHIP_RETRY_S == tuple(sorted(w.SHIP_RETRY_S)) and w.SHIP_RETRY_S[0] >= 60,
)

# -- A red gate drops the owed push: the code has to be fixed first --
gate = dict(record()['gate'])
gate['ship_failed'] = {'kind': 'other', 'tries': 1, 'at': time.time(), 'next_at': 0, 'task': 'x'}
work_store().update('chat', REPO, gate=gate, exec='stuck')
github_repos.set_checks(BRAIN, REPO, [{'run': 'false'}])
change_code(5)
run(w.after_turn('chat', BRAIN, 'đổi thành 5'))
expect(
    'red local checks: no push is owed, the watcher stops',
    not w.ship_failed(record()) and work_store().ship_pending() == [],
)

fake.close()
print()
if _failures:
    print(f'FAIL {len(_failures)} test: ' + ', '.join(_failures))
    sys.exit(1)
print('TẤT CẢ PASS')
