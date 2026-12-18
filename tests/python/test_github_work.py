"""What github_work.after_turn does once a chat turn ends.

    python tests/run.py github_work      (offline: a local fake GitHub plus bare repos; needs git and bash)

Phase G2 rules: when a turn changed an attached repo, the quality gate runs and its result is
posted back into that chat; an unchanged turn runs nothing; a failing check is reported as a
failure; and a chat with no repos costs nothing at all.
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

_failures = []


def expect(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failures.append(name)


REPO = 'acme/app'
CHECK_COMMAND = 'bash check.sh'
# check.sh only passes once src/a.py says a = 2.
REPO_FILES = {
    'README.md': 'app\n',
    'src/a.py': 'a = 1\n',
    'check.sh': "grep -q 'a = 2' src/a.py\n",
}

chat_posts = []  # (session id, text, ok)


async def record_post(sid, text, ok):
    chat_posts.append((sid, text, ok))


github_work.configure(notify=record_post)
BRAIN = tempfile.mkdtemp(prefix='brain-')
fake.add_repo(REPO, files=REPO_FILES)
github_repos.connect(GOOD_TOKEN)
attached = github_repos.attach('chat', BRAIN, BRAIN, [REPO])
worktree = Path(attached['repos'][0]['worktree'])
github_repos.set_checks(BRAIN, REPO, [{'run': CHECK_COMMAND}])


def end_turn(session='chat'):
    return asyncio.run(github_work.after_turn(session, BRAIN))


def set_value(value):
    (worktree / 'src/a.py').write_text(f'a = {value}\n', encoding='utf-8')


expect('a turn that changed nothing runs no gate', end_turn() == [] and chat_posts == [])

set_value(3)
reports = end_turn()
expect(
    'a changed repo is gated after the turn', len(reports) == 1 and reports[0]['full_name'] == REPO
)
last_sid, last_text, last_ok = chat_posts[-1]
expect(
    'criterion 5: the failing check is reported as a failure',
    reports[0]['ok'] is False and last_ok is False,
)
expect(
    'the chat message names the repo and the failing command',
    last_sid == 'chat' and REPO in last_text and CHECK_COMMAND in last_text,
)
posts_so_far = len(chat_posts)
expect('the same state is not gated twice', end_turn() == [] and len(chat_posts) == posts_so_far)

# After a restart the memory of gated states is gone, so the same red state is gated again. Its
# fix was already requested, so no new turn starts and the row must not be left "running"
# (that left the chat icon pulsing orange forever).
github_work._last_gate.clear()
end_turn()
expect(
    'a re-gated red state whose fix was already asked for is not left running',
    github_work.st().get('chat', REPO)['exec'] == 'stuck',
)

set_value(2)
reports = end_turn()
expect(
    'after the fix the gate passes',
    reports and reports[0]['ok'] is True and chat_posts[-1][2] is True,
)
expect('a chat without repos does nothing', end_turn('other-chat') == [])

expect(
    'saved checks are used instead of suggestions',
    github_repos.get_checks(BRAIN, REPO)['custom'] is True,
)
github_repos.set_checks(BRAIN, REPO, None)
expect(
    'reset goes back to the suggested checks',
    github_repos.get_checks(BRAIN, REPO)['custom'] is False,
)

prompt = github_repos.prompt_block('chat', BRAIN)
expect(
    'the prompt asks for a reproducing test and forbids skipping tests',
    'TÁI HIỆN' in prompt and 'KHÔNG bỏ qua' in prompt,
)
(worktree / 'AGENTS.md').write_text('Always run make lint.\n', encoding='utf-8')
prompt = github_repos.prompt_block('chat', BRAIN)
expect(
    "spec 7.1: the repo's AGENTS.md reaches the prompt of every engine",
    'Always run make lint.' in prompt,
)

fake.close()
print()
if _failures:
    print(f'FAIL {len(_failures)} test: ' + ', '.join(_failures))
    sys.exit(1)
print('TẤT CẢ PASS')
