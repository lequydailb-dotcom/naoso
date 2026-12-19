"""What github_work.after_turn does once a chat turn has finished.

Run with: python tests/run.py github_work
(offline: a local fake GitHub and bare repos; git and bash must be installed)

Phase G2 rules: when a turn changed an attached repo, the quality gate runs and its verdict is
posted into that chat; a turn with no changes runs nothing; a red check is reported as red; and a
chat with no repos attached costs nothing at all.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ghw-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from _fake_github import FakeGitHub, GOOD_TOKEN  # noqa: E402

fake = FakeGitHub()
os.environ['NAOTA_GITHUB_API'] = fake.url

import github_repos  # noqa: E402
import github_work  # noqa: E402

failed_checks = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


REPO = 'acme/app'
CHECK_COMMAND = 'bash check.sh'
messages = []  # (session id, text, passed) for every verdict posted into a chat


async def record_message(session_id, text, passed):
    messages.append((session_id, text, passed))


github_work.configure(notify=record_message)
brain_dir = tempfile.mkdtemp(prefix='brain-')
fake.add_repo(
    REPO,
    files={
        'README.md': 'app\n',
        'src/a.py': 'a = 1\n',
        'check.sh': "grep -q 'a = 2' src/a.py\n",
    },
)
github_repos.connect(GOOD_TOKEN)
attached = github_repos.attach('chat', brain_dir, brain_dir, [REPO])
worktree = Path(attached['repos'][0]['worktree'])
github_repos.set_checks(brain_dir, REPO, [{'run': CHECK_COMMAND}])


def finish_turn(session='chat'):
    return asyncio.run(github_work.after_turn(session, brain_dir))


def edit_source(value):
    (worktree / 'src/a.py').write_text(f'a = {value}\n', encoding='utf-8')


def last_message():
    return messages[-1]


check('no gate runs after a turn that changed nothing', finish_turn() == [] and messages == [])

edit_source(3)
reports = finish_turn()
check(
    'the changed repo is gated when the turn ends',
    len(reports) == 1 and reports[0]['full_name'] == REPO,
)
check(
    'criterion 5: a failing check comes back as a failure',
    reports[0]['ok'] is False and last_message()[2] is False,
)
session_id, text, _ = last_message()
check(
    'the chat message names both the repo and the failing command',
    session_id == 'chat' and REPO in text and CHECK_COMMAND in text,
)
count_before = len(messages)
check(
    'an unchanged state is never gated a second time',
    finish_turn() == [] and len(messages) == count_before,
)

# After a restart the memory of gated states is gone, so the same red state gets gated again. Its
# fix was already requested, so no new turn is started; the row must not be left "running" (that
# made the chat icon pulse orange forever).
github_work._last_gate.clear()
finish_turn()
check(
    'a red state gated again after its fix was requested is not left running',
    github_work.st().get('chat', REPO)['exec'] == 'stuck',
)

edit_source(2)
reports = finish_turn()
check(
    'once fixed, the gate passes',
    reports and reports[0]['ok'] is True and last_message()[2] is True,
)
check('a chat with no repos attached does nothing', finish_turn('other-chat') == [])
check(
    'saved checks win over suggested ones',
    github_repos.get_checks(brain_dir, REPO)['custom'] is True,
)
github_repos.set_checks(brain_dir, REPO, None)
check(
    'clearing the checks returns to the suggestions',
    github_repos.get_checks(brain_dir, REPO)['custom'] is False,
)

prompt = github_repos.prompt_block('chat', brain_dir)
check(
    'the prompt demands a reproducing test and bans skipping tests',
    'TÁI HIỆN' in prompt and 'KHÔNG bỏ qua' in prompt,
)
(worktree / 'AGENTS.md').write_text('Always run make lint.\n', encoding='utf-8')
prompt = github_repos.prompt_block('chat', brain_dir)
check(
    "spec 7.1: the repo's AGENTS.md is part of every engine's prompt",
    'Always run make lint.' in prompt,
)

fake.close()
print()
if failed_checks:
    print(f'FAIL {len(failed_checks)} test: ' + ', '.join(failed_checks))
    sys.exit(1)
print('TẤT CẢ PASS')
