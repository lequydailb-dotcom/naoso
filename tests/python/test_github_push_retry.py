"""GitHub in chat: a failed push is retried; it is never left for the person to discover.

Run with: python tests/run.py github_push_retry
(offline: a local fake GitHub and bare repos; needs git and bash)

What happened: the gate was green, the push failed with git's raw "could not read Username ...
terminal prompts disabled", the person signed in to GitHub again and asked three times to push
and merge. Nothing happened: the gate remembered the worktree state, so every later turn counted
as "nothing changed", and the stuck reason was reset to "idle". This file replays that and
checks every way back: the next turn, the watcher, a reconnect, the button.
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
import github_work as work  # noqa: E402

failed_checks = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


chat_messages = []
started_turns = []
current_task = {'text': 'thêm dấu chấm đỏ cho tin chưa đọc'}


async def record_message(session_id, text, passed):
    chat_messages.append((session_id, text, passed))


async def record_turn(session_id, text):
    started_turns.append((session_id, text))
    return True


def describe_session(session_id):
    return {
        'title': 'Chấm đỏ',
        'task': current_task['text'],
        'engine': 'anthropic-cli',
        'model': 'opus',
    }


work.configure(notify=record_message, start_turn=record_turn, session_info=describe_session)
brain_dir = tempfile.mkdtemp(prefix='brain-')
fake.add_repo('acme/app', files={'README.md': 'app\n', 'src/a.py': 'a = 1\n'})
github_repos.connect(GOOD_TOKEN)
github_repos.attach('chat', brain_dir, brain_dir, ['acme/app'])
worktree = Path(github_repos.session_repos('chat', brain_dir)[0]['worktree'])
gate_calls = []
github_repos.set_checks(brain_dir, 'acme/app', [{'run': 'true'}])
real_run_gate = work.github_gate.run_gate


def counted_gate(*args, **kwargs):
    gate_calls.append(1)
    return real_run_gate(*args, **kwargs)


work.github_gate.run_gate = counted_gate
github_repos.set_auto_merge(brain_dir, 'acme/app', False)
jobs = github_store.store


def job_row():
    return jobs().get('chat', 'acme/app')


def edit_and_turn(value, task_text):
    (worktree / 'src/a.py').write_text(f'a = {value}\n', encoding='utf-8')
    asyncio.run(work.after_turn('chat', brain_dir, task_text))


# A push refused the way the owner saw it: git asks for a username it has no way to type.
real_git = github_repos.git
push_blocked = {'on': True}
USERNAME_PROMPT = (
    "fatal: could not read Username for 'https://github.com': terminal prompts disabled\n"
)


def git_with_blocked_push(args, cwd, **kwargs):
    if push_blocked['on'] and args and args[0] == 'push':
        return subprocess.CompletedProcess(['git'] + list(args), 128, '', USERNAME_PROMPT)
    return real_git(args, cwd, **kwargs)


github_repos.git = git_with_blocked_push
edit_and_turn(2, current_task['text'])
row = job_row()
check(
    'a refused push leaves the row stuck with a retry pending',
    row['exec'] == 'stuck' and work.ship_failed(row).get('kind') == 'auth',
)
last_text = chat_messages[-1][1] if chat_messages else ''
check(
    "the chat gets plain words, not git's prompt error",
    chat_messages
    and chat_messages[-1][2] is False
    and 'could not read Username' not in last_text
    and ('Kết nối' in last_text or 'Connections' in last_text),
)
check('nothing reached GitHub', not fake.pulls.get('acme/app') and row['branch'])
branch = row['branch']
title = row['title']
gate_calls_after_first = len(gate_calls)

# The person reconnects and asks to push (the turn that used to do nothing).
current_task['text'] = 'ok đẩy lên github rồi merge giúp anh luôn nhé'
messages_before = len(chat_messages)
asyncio.run(work.after_turn('chat', brain_dir, current_task['text']))
row = job_row()
check(
    'still refused: the retry ran and kept the failure visible (never a silent idle)',
    row['exec'] == 'stuck' and row['stuck_reason'] and work.ship_failed(row).get('tries') == 2,
)
check(
    'the same failure on the same commit is not announced twice',
    len(chat_messages) == messages_before,
)
check(
    'the retry did not rerun local checks on unchanged code',
    len(gate_calls) == gate_calls_after_first,
)
prompt = github_repos.prompt_block('chat', brain_dir)
check(
    'the prompt gives the model the real state and tells it not to refuse',
    'CHƯA lên GitHub' in prompt and 'KHÔNG nói là mình không được làm' in prompt,
)

# The watcher waits out the backoff, then retries by itself.
check(
    'the watcher lists the row',
    [pending['full_name'] for pending in jobs().ship_pending()] == ['acme/app'],
)
check('the watcher does not retry before the wait is over', asyncio.run(work.retry_due()) == 0)
push_blocked['on'] = False
check(
    'a reconnect retries at once, whatever the wait', asyncio.run(work.retry_due(force=True)) == 1
)
row = job_row()
pulls = fake.pulls['acme/app']
check(
    'pushed: PR open, CI pending, nothing owed any more',
    row['exec'] == 'done'
    and row['integ'] == 'pr_open'
    and row['ci'] == 'pending'
    and not work.ship_failed(row)
    and len(pulls) == 1
    and fake.branch_sha('acme/app', branch) == row['head_sha'],
)
check(
    "the PR keeps the original job's branch and name, not the 'push it' message",
    row['branch'] == branch
    and row['title'] == title
    and pulls[0]['title'] == title
    and 'dấu chấm đỏ' in pulls[0]['body']
    and 'merge giúp' not in pulls[0]['body'],
)
check(
    'the chat hears that it went through',
    any('PR #1' in text and passed for _sid, text, passed in chat_messages[messages_before:]),
)
check('nothing is left to retry', jobs().ship_pending() == [])

# The button: a person retries and is told the reason while it still fails.
push_blocked['on'] = True
current_task['text'] = 'đổi thành 3'
edit_and_turn(3, current_task['text'])
check(
    "a second job's refused push is owed again", work.ship_failed(job_row()).get('kind') == 'auth'
)
button_error = ''
try:
    asyncio.run(work.retry_ship('chat', 'acme/app', by_person=True))
except github_repos.RepoError as error:
    button_error = str(error)
check('the button reports why it is still refused', 'GitHub' in button_error)
push_blocked['on'] = False
row = asyncio.run(work.retry_ship('chat', 'acme/app', by_person=True))
check(
    'the button pushes once GitHub accepts',
    not work.ship_failed(row)
    and row['head_sha'] == fake.branch_sha('acme/app', branch)
    and len(fake.pulls['acme/app']) == 1,
)

# No token at all: refused before git even runs, with the same wording.
github_repos.git = real_git
github_repos.disconnect()
edit_and_turn(4, 'đổi thành 4')
check(
    'not connected: the push is owed with the sign-in reason',
    work.ship_failed(job_row()).get('kind') == 'auth',
)
check(
    'the watcher does nothing while GitHub is disconnected',
    asyncio.run(work.retry_due(force=True)) == 0,
)
github_repos.connect(GOOD_TOKEN)


async def fire_reconnect_hook():
    work.on_connected()  # what the Connections routes call after a successful connect or sign-in
    await asyncio.gather(*list(work._BG_TASKS))


asyncio.run(fire_reconnect_hook())
check(
    'connected again: the reconnect hook pushes the owed commit',
    not work.ship_failed(job_row())
    and job_row()['head_sha'] == fake.branch_sha('acme/app', branch),
)


# How each git failure is classified.
def failure_kind(stderr):
    return work.push_error(stderr, 'x', 'a/b').kind


check(
    'a 401 means sign-in',
    failure_kind("fatal: Authentication failed for 'https://github.com/a/b'") == 'auth',
)
forbidden = (
    'remote: Permission to a/b.git denied to bot.\n'
    'fatal: unable to access: The requested URL returned error: 403'
)
check('a 403 means permission', failure_kind(forbidden) == 'perm')
check(
    'a non-fast-forward is never overwritten',
    failure_kind(' ! [rejected] HEAD -> x (fetch first)') == 'diverged',
)
check(
    'anything else is retried later',
    failure_kind('fatal: unable to access: Could not resolve host') == 'other',
)
check(
    'the backoff grows',
    work.SHIP_RETRY_S == tuple(sorted(work.SHIP_RETRY_S)) and work.SHIP_RETRY_S[0] >= 60,
)

# A red gate drops the owed push: the code has to be fixed first.
gate_state = dict(job_row()['gate'])
gate_state['ship_failed'] = {
    'kind': 'other',
    'tries': 1,
    'at': time.time(),
    'next_at': 0,
    'task': 'x',
}
jobs().update('chat', 'acme/app', gate=gate_state, exec='stuck')
github_repos.set_checks(brain_dir, 'acme/app', [{'run': 'false'}])
edit_and_turn(5, 'đổi thành 5')
check(
    'red local checks: no push is owed and the watcher stops',
    not work.ship_failed(job_row()) and jobs().ship_pending() == [],
)

fake.close()
print()
if failed_checks:
    print(f'FAIL {len(failed_checks)} test: ' + ', '.join(failed_checks))
    sys.exit(1)
print('TẤT CẢ PASS')
