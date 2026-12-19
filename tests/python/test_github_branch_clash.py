"""GitHub in chat: a new job never pushes to a branch name that an older job already took (owner, 14/11/2026).

    python tests/run.py github_branch_clash      (offline: a local fake GitHub plus bare repos; git and bash required)

The incident (owner/blog): each chat request opened with "[NGỮ CẢNH GIAO DIỆN: trang=workspace]", so
each job named its branch after that line. Job one got `naota/ngu-canh-giao-dien-trang-workspace-<id>`.
The next job could not rename to the same name, fell back to `naota/<id>` (still on GitHub from an
old squashed PR), and the push halted with "has commits this machine lacks, Naota does not overwrite
them".

Pinned here: PR title and branch are built from what the person wrote, not from the bracketed
blocks; a name already used locally or on GitHub by other history gets `-2`, `-3`, and so on; and
the push then succeeds with no force.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ghbc-')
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

failures = []
REPO = 'acme/app'
REQUEST = 'thêm huy hiệu đối tác lên web'


def check(name, cond):
    print(f"{'ok  ' if cond else 'FAIL'} {name}")
    if not cond:
        failures.append(name)


def row(sid):
    return github_store.store().get(sid, REPO) or {}


def on_github(branch):
    return fake.branch_sha(REPO, branch)


# === The title is taken from the request, not from the blocks the dashboard adds ===
DASHBOARD_TASK = (
    '[NGỮ CẢNH GIAO DIỆN: trang=workspace]\n\n'
    '[File đính kèm để ĐỌC (đường dẫn):\n- /data/state/.staging/a.png\nMặc định: chỉ đọc file rồi trả lời.]\n\n'
    '📎 /data/state/.staging/b.png\n'
    '[Giờ gửi tin này: 00:34 Thứ Bảy 14/11/2026]\n'
    f'{REQUEST}\nchi tiết thêm ở dòng sau'
)
check('bracketed blocks and attachment lines are ignored', w._task_title(DASHBOARD_TASK) == REQUEST)
check(
    'a plain request keeps its first line',
    w._task_title('sửa lỗi đăng nhập\nthêm') == 'sửa lỗi đăng nhập',
)
check(
    'a request that is nothing but blocks yields nothing (so the chat title is used)',
    w._task_title('[NGỮ CẢNH: x]\n') == '',
)

posted, turns = [], []
task = {'text': DASHBOARD_TASK}


async def notify(sid, text, ok):
    posted.append((sid, text, ok))


async def start_turn(sid, text):
    turns.append((sid, text))
    return True


w.configure(
    notify=notify,
    start_turn=start_turn,
    session_info=lambda sid: {'title': 'Web', 'task': task['text'], 'engine': 'x'},
)
BRAIN = tempfile.mkdtemp(prefix='brain-')
fake.add_repo(REPO, files={'README.md': 'app\n', 'src/a.py': 'a = 1\n'})
github_repos.connect(GOOD_TOKEN)


def attach(sid):
    github_repos.attach(sid, BRAIN, BRAIN, [REPO])
    return Path(github_repos.session_repos(sid, BRAIN)[0]['worktree']), github_repos.session_branch(
        sid
    )


SID = '392bbabc07a943d3'
worktree, session_branch = attach(SID)
github_repos.set_checks(BRAIN, REPO, [{'run': 'true'}])
github_repos.set_auto_merge(BRAIN, REPO, False)
short_id = session_branch.split('/', 1)[1][:6]
slugged = f'naota/{w._slug(REQUEST)}-{short_id}'

# What the owner ran into: GitHub still holds the session branch from an old squashed PR, and the
# slugged name already exists locally from an earlier job.
fake.add_branch(REPO, session_branch, 'OLD.md', 'old squashed job\n')
fake.add_branch(REPO, slugged, 'OLD2.md', 'another old job\n')
github_repos.git(['branch', slugged], str(worktree))
# The first job of the chat, named after the dashboard block before the fix, left its branch too.
github_repos.git(['branch', f'naota/ngu-canh-giao-dien-trang-workspace-{short_id}'], str(worktree))

(worktree / 'src/a.py').write_text('a = 2\n', encoding='utf-8')
asyncio.run(w.after_turn(SID, BRAIN, task['text']))
first = row(SID)
branch = first.get('branch') or ''
head = first.get('head_sha')
check(
    "nothing stops with 'does not overwrite'",
    not any('ghi đè' in text or 'overwrite' in text for _, text, _ in posted),
)
check('the push went to a new name made from the request', branch == slugged + '-2')
check(
    'the old branches on GitHub were left alone',
    on_github(session_branch) != head and on_github(slugged) != head,
)
check(
    'GitHub has the job on the new branch and one PR is open',
    on_github(branch) == head
    and first.get('integ') == 'pr_open'
    and len(fake.pulls.get(REPO) or []) == 1,
)
check(
    'the PR title comes from the request',
    (first.get('title') or '').startswith('thêm huy hiệu đối tác'),
)

# Pushing the same job again stays on its branch (fast-forward, no new name).
(worktree / 'src/a.py').write_text('a = 3\n', encoding='utf-8')
asyncio.run(w.after_turn(SID, BRAIN, 'đổi thành 3'))
second = row(SID)
check(
    'a later push of the same job keeps the same branch',
    second.get('branch') == branch and on_github(branch) == second.get('head_sha'),
)


# === Jobs that got stuck BEFORE the fix: the stored row already names the taken branch ===
# After the fix shipped one card still showed "has commits this machine lacks" with a warning: the
# branch is chosen once and saved, so each retry and the "Push again" button aimed at the same name.
def stuck_job(sid, value, old_note, tries, rename_to=None, reason=None):
    tree, taken = attach(sid)
    fake.add_branch(REPO, taken, old_note[0], old_note[1])
    (tree / 'src/a.py').write_text(f'a = {value}\n', encoding='utf-8')
    w.commit_all(str(tree), 'huy hiệu Hostinger')
    if rename_to:
        github_repos.git(['branch', '-m', taken + rename_to], str(tree))
    store = github_store.store()
    store.ensure(sid, REPO, brain=BRAIN, worktree=str(tree), base_branch='main')
    failure = {
        'kind': 'diverged',
        'tries': tries,
        'at': 0,
        'next_at': 0,
        'task': 'huy hiệu Hostinger',
    }
    extra = {'stuck_reason': reason} if reason else {}
    store.update(
        sid,
        REPO,
        branch=taken,
        exec='stuck',
        title='huy hiệu Hostinger',
        **extra,
        gate={'ship_failed': failure},
    )
    return taken


SID2 = '51c0ffee07a943d3'
taken2 = stuck_job(
    SID2,
    20,
    ('OLD3.md', 'old squashed job of chat 2\n'),
    23,
    reason='Nhánh trên GitHub có commit mà máy này không có, Naota không ghi đè.',
)
posted.clear()
try:
    asyncio.run(w.retry_ship(SID2, REPO, by_person=True))
    raised = ''
except github_repos.RepoError as exc:
    raised = str(exc)
third = row(SID2)
check(
    'Push again succeeds on a row that got stuck before the fix',
    not raised and not w.ship_failed(third) and third.get('exec') != 'stuck',
)
check(
    '...onto a free name, never the taken one',
    third.get('branch') not in ('', taken2)
    and on_github(third.get('branch') or '') == third.get('head_sha')
    and third.get('integ') == 'pr_open',
)
check(
    '...while the taken branch on GitHub stays as it was',
    on_github(taken2) != third.get('head_sha'),
)

# Same stuck state, but someone moved the work by hand onto a new branch in the worktree (as the
# session did): the push follows the branch of the worktree, not the stored name never pushed.
SID3 = '7a1ce0de07a943d3'
taken3 = stuck_job(SID3, 30, ('OLD4.md', 'old squashed job of chat 3\n'), 3, rename_to='-r8')
asyncio.run(w.retry_due())
fourth = row(SID3)
check(
    'the retry of the watcher pushes whatever branch the worktree is on',
    fourth.get('branch') == taken3 + '-r8'
    and on_github(taken3 + '-r8') == fourth.get('head_sha')
    and not w.ship_failed(fourth),
)

fake.close()
print()
if failures:
    print(f'FAIL {len(failures)} test: ' + ', '.join(failures))
    sys.exit(1)
print('TẤT CẢ PASS')
