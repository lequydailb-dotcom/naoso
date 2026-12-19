"""Chat-driven GitHub, phase G4: when Naota merges, the merge queue, checks after a merge, queued follow-up work, the naota_github tool.

    python tests/run.py github_merge      (offline: a local fake GitHub plus bare repos; git and bash required)

What is pinned down here. Green CI merges by itself unless the repo switch is off. Criterion 14: a merged
PR whose check after the merge goes red is still "merged", only with a warning. Criterion 15: queued work
waits until its dependency holds (merged, then green after the merge) and is exactly the work asked for.
Also covered: the switch off, a flagged change or a repo without CI never merges by itself; a person may
merge; only the merge methods the repo allows are tried; a branch behind its base gets updated first; a
conflict turns into a fix round; one repo merges one PR at a time; after a merge new work goes to a fresh
branch and a fresh PR.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib.util
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ghm-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from _fake_github import FakeGitHub, GOOD_TOKEN, git  # noqa: E402

hub = FakeGitHub()
os.environ['NAOTA_GITHUB_API'] = hub.url

import github_repos  # noqa: E402
import github_store  # noqa: E402
import github_work as work  # noqa: E402

failed = []
notes = []  # (session, text, ok) pushed to a chat
started = []  # (session, prompt) turns Naota started on its own


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed.append(label)


async def _on_notify(sid, text, ok):
    notes.append((sid, text, ok))


async def _on_turn(sid, text):
    started.append((sid, text))
    return True


work.configure(
    notify=_on_notify,
    start_turn=_on_turn,
    session_info=lambda sid: {'title': f'Việc {sid}', 'engine': 'x'},
)
brain_dir = tempfile.mkdtemp(prefix='brain-')
github_repos.connect(GOOD_TOKEN)
rows = github_store.store


def drive(coro):
    return asyncio.run(coro)


def tick(times=1):
    for _ in range(times):
        drive(work.tick())


def open_chat(sid, repo, files=None):
    """Attach a repo (created on first use) to a chat with no required checks; return the worktree."""
    if repo not in hub.repos:
        hub.add_repo(repo, files=files or {'README.md': 'x\n', 'src/a.py': 'a = 1\n'})
    github_repos.attach(sid, brain_dir, brain_dir, [repo])
    github_repos.set_checks(brain_dir, repo, [])
    return Path(github_repos.session_repos(sid, brain_dir)[0]['worktree'])


def edit_and_push(sid, repo, tree, rel, body):
    target = tree / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding='utf-8')
    drive(work.after_turn(sid, brain_dir, f'đổi {rel}'))
    return rows().get(sid, repo)


def pass_ci(sha, name='test'):
    hub.set_checks(sha, [(name, 'completed', 'success')])


def merge_puts(repo, number):
    path = f'/repos/{repo}/pulls/{number}/merge'
    return [c for c in hub.calls if c[0] == 'PUT' and c[1] == path]


def head_subject(repo):
    return git(['log', '-1', '--format=%s', 'main'], hub.repos[repo]['bare']).stdout


def without_ci(sid, repo, body):
    """Push a change to a repo with no CI and let the grace period run out at once."""
    tree = open_chat(sid, repo)
    edit_and_push(sid, repo, tree, 'src/a.py', body)
    work.NO_CI_GRACE_S = 0
    tick()
    work.NO_CI_GRACE_S = 180
    return tree, rows().get(sid, repo)


def auto_merge_and_follow_up():
    tree = open_chat('c1', 'acme/app')
    job = edit_and_push('c1', 'acme/app', tree, 'src/a.py', 'a = 2\n')
    queued = work.queue_next('c1', 'Thêm trang đăng ký')
    expect(
        'follow-up work can be queued on the chat',
        queued['id'] > 0 and queued['queue'][0]['text'] == 'Thêm trang đăng ký',
    )
    expect('criterion 15: while the PR is unmerged nothing starts', started == [])
    pass_ci(job['head_sha'])
    tick()
    job = rows().get('c1', 'acme/app')
    expect(
        'out of the box a green CI merges by itself',
        job['integ'] == 'merged' and hub.pulls['acme/app'][0]['merged'],
    )
    expect(
        'squash, the first method the repo allows, is the one used',
        '(#1)' in head_subject('acme/app'),
    )
    expect('the checks after the merge are being waited for', job['post_merge'] == 'pending')
    expect('criterion 15: follow-up work keeps waiting on those checks', started == [])
    pass_ci(job['merged_sha'])
    tick()
    expect(
        'after the merge the checks are green',
        rows().get('c1', 'acme/app')['post_merge'] == 'green',
    )
    expect(
        'criterion 15: the follow-up starts exactly once and is the work that was asked for',
        len(started) == 1
        and 'Thêm trang đăng ký' in started[0][1]
        and started[0][1].startswith(work.FIX_MARKER),
    )
    tick()
    expect(
        'the follow-up is not handed out a second time',
        len(started) == 1 and work.session_state('c1')['queue'] == [],
    )
    before = len(merge_puts('acme/app', 1))
    github_store._STORE = None  # simulate a restart: state comes back from disk
    tick(3)
    drive(work.after_turn('c1', brain_dir, 'không đổi gì'))
    expect(
        'criterion 10: more ticks plus a restart after the merge add no PR, merge or follow-up',
        before == 1
        and len(merge_puts('acme/app', 1)) == 1
        and len(hub.pulls['acme/app']) == 1
        and len(started) == 1,
    )
    on_branch = git(['rev-parse', '--abbrev-ref', 'HEAD'], tree).stdout.strip()
    based = git(['merge-base', '--is-ancestor', 'origin/main', 'HEAD'], tree, check=False)
    expect(
        'once merged, the worktree sits on a fresh branch cut from the new base',
        on_branch == 'naota/c1-r2' and based.returncode == 0,
    )
    second = edit_and_push('c1', 'acme/app', tree, 'src/b.py', 'b = 1\n')
    expect(
        'work after the merge opens a second PR from the fresh branch',
        second['pr_number'] == 2
        and second['branch'] == 'naota/c1-r2'
        and second['integ'] == 'pr_open'
        and second['ci'] == 'pending',
    )
    return second


def red_after_merge(second):
    work.queue_next('c1', 'Việc thứ ba')
    pass_ci(second['head_sha'])
    tick()
    merged = rows().get('c1', 'acme/app')
    hub.set_checks(merged['merged_sha'], [('test', 'completed', 'failure')])
    seen = len(started)
    tick()
    merged = rows().get('c1', 'acme/app')
    expect(
        'criterion 14: a red check after the merge leaves the PR merged',
        merged['integ'] == 'merged' and merged['post_merge'] == 'red',
    )
    badge = github_store.icon(rows().for_session('c1'))
    expect(
        'criterion 14: the icon reads merged and carries the warning',
        badge['state'] == 'merged' and badge['merged_warning'] is True,
    )
    expect(
        'criterion 15: a base that went red after the merge holds the follow-up',
        len(started) == seen,
    )
    expect(
        'the chat is told the check after the merge went red',
        any('sau merge' in text or 'after the merge' in text for _, text, _ in notes),
    )


def switch_off_then_person():
    tree = open_chat('c3', 'acme/off')
    github_repos.set_auto_merge(brain_dir, 'acme/off', False)
    job = edit_and_push('c3', 'acme/off', tree, 'src/a.py', 'a = 5\n')
    pass_ci(job['head_sha'])
    tick()
    job = rows().get('c3', 'acme/off')
    expect(
        'with the switch off the PR is ready but unmerged',
        job['integ'] == 'ready' and not hub.pulls['acme/off'][0]['merged'],
    )
    expect(
        'the chat learns why Naota held back',
        any('acme/off' in text and ('tắt' in text or 'off' in text) for _, text, _ in notes),
    )
    res = drive(work.merge_by_person('c3', 'acme/off'))
    expect(
        'a person is able to merge a ready PR',
        res['row']['integ'] == 'merged' and hub.pulls['acme/off'][0]['merged'],
    )


async def _abandoned_click():
    first = asyncio.ensure_future(work.merge_by_person('c9', 'acme/drop'))
    second = asyncio.ensure_future(work.merge_by_person('c9', 'acme/drop'))
    await asyncio.sleep(0)
    busy = (
        work.merging('c9', 'acme/drop') and work.session_state('c9')['repos'][0]['merging'] is True
    )
    first.cancel()  # the browser left in the middle of the merge
    try:
        await first
    except asyncio.CancelledError:
        pass
    joined = await second
    while work.merging('c9', 'acme/drop'):
        await asyncio.sleep(0.02)
    return busy, joined


def merge_survives_closed_tab():
    tree = open_chat('c9', 'acme/drop')
    github_repos.set_auto_merge(brain_dir, 'acme/drop', False)
    job = edit_and_push('c9', 'acme/drop', tree, 'src/a.py', 'a = 9\n')
    pass_ci(job['head_sha'])
    tick()
    expect(
        'switch off: the PR sits waiting for a person',
        rows().get('c9', 'acme/drop')['integ'] == 'ready',
    )
    busy, joined = drive(_abandoned_click())
    expect('the panel reports a merge underway', busy)
    expect(
        'a request that went away does not stop the merge',
        rows().get('c9', 'acme/drop')['integ'] == 'merged'
        and hub.pulls['acme/drop'][0]['merged']
        and joined['row']['integ'] == 'merged',
    )
    expect(
        'a second Merge click joins the one running: a single merge call',
        len(merge_puts('acme/drop', job['pr_number'])) == 1,
    )
    expect(
        'no row is left flagged as merging',
        not work.merging('c9', 'acme/drop')
        and work.session_state('c9')['repos'][0]['merging'] is False,
    )


def flagged_and_no_ci():
    seed = {'README.md': 'x\n', 'tests/test_a.py': 'def test_a():\n    assert 1\n'}
    tree = open_chat('c4', 'acme/flag', files=seed)
    skipped = 'import pytest\n@pytest.mark.skip\ndef test_a():\n    assert 1\n'
    job = edit_and_push('c4', 'acme/flag', tree, 'tests/test_a.py', skipped)
    expect(
        'the job records the skipped test',
        any(item['kind'] == 'test skipped' for item in job['merge_block']),
    )
    pass_ci(job['head_sha'])
    tick()
    expect(
        'criterion 7: a skipped test stops the merge from happening by itself',
        rows().get('c4', 'acme/flag')['integ'] == 'ready'
        and not hub.pulls['acme/flag'][0]['merged'],
    )
    tree = open_chat('c5', 'acme/noci')
    edit_and_push('c5', 'acme/noci', tree, 'src/a.py', 'a = 6\n')
    work.NO_CI_GRACE_S = 0
    tick()
    work.NO_CI_GRACE_S = 180
    expect(
        'without CI the PR waits for a person and Naota never merges it',
        rows().get('c5', 'acme/noci')['integ'] == 'ready'
        and not hub.pulls['acme/noci'][0]['merged'],
    )


def draft_without_ci():
    _, job = without_ci('c10', 'acme/draft', 'a = 10\n')
    pr = hub.pulls['acme/draft'][0]
    expect(
        'without CI the PR is kept a draft and left for a person',
        job['integ'] == 'ready' and job['ci'] == 'no_ci' and pr['draft'],
    )
    res = drive(work.merge_by_person('c10', 'acme/draft'))
    expect(
        'a person pressing Merge marks the draft ready on the same head and merges it',
        res['row']['integ'] == 'merged' and pr['merged'] and not pr['draft'],
    )

    _, job = without_ci('c11', 'acme/stuck', 'a = 11\n')
    pr = hub.pulls['acme/stuck'][0]
    hub.ready_status = 403  # the token cannot mark it ready, so GitHub refuses the draft
    res = drive(work.merge_by_person('c11', 'acme/stuck'))
    expect(
        'a draft that GitHub will not merge ends as merge_failed, never merged',
        res['row']['integ'] == 'merge_failed'
        and not pr['merged']
        and 'draft' in res['row']['stuck_reason'],
    )
    tried = len(merge_puts('acme/stuck', job['pr_number']))
    res = drive(work.review_skip('c11', 'acme/stuck'))
    expect(
        'retrying while the PR is still a draft leaves it unmerged',
        res['row']['integ'] == 'merge_failed'
        and not pr['merged']
        and len(merge_puts('acme/stuck', job['pr_number'])) > tried,
    )
    hub.ready_status = None
    pr['draft'] = False  # someone marked it ready on GitHub; same head
    tick(2)
    expect(
        'the watcher leaves it alone: without CI the merge is up to a person',
        rows().get('c11', 'acme/stuck')['integ'] == 'merge_failed' and not pr['merged'],
    )
    mark = len(notes)
    res = drive(work.review_skip('c11', 'acme/stuck'))
    expect(
        'approving again after merge_failed merges the PR on the unchanged head',
        res['row']['integ'] == 'merged'
        and pr['merged']
        and res['row']['head_sha'] == job['head_sha'],
    )
    expect(
        'a retry that had no findings does not say findings were skipped',
        not any('phát hiện' in text or 'findings' in text for _, text, _ in notes[mark:]),
    )

    tree, job = without_ci('c12', 'acme/moved', 'a = 12\n')
    pr = hub.pulls['acme/moved'][0]
    hub.ready_status = 403
    drive(work.merge_by_person('c12', 'acme/moved'))
    hub.ready_status = None
    expect(
        'precondition: GitHub refused the first merge',
        rows().get('c12', 'acme/moved')['integ'] == 'merge_failed',
    )
    pr['draft'] = False
    (tree / 'src/a.py').write_text('a = 13\n', encoding='utf-8')
    git(['commit', '-qam', 'newer'], tree)
    git(['push', '-q', 'origin', f'HEAD:{job["branch"]}'], tree)
    res = drive(work.review_skip('c12', 'acme/moved'))
    now = hub.branch_sha('acme/moved', job['branch'])
    expect(
        'retrying after the head moved returns to CI on the new head rather than merging',
        res['row']['integ'] == 'pr_open'
        and res['row']['ci'] == 'pending'
        and not pr['merged']
        and res['row']['head_sha'] == now != job['head_sha'],
    )


def method_behind_conflict_queue():
    tree = open_chat('c6', 'acme/meth')
    hub.repos['acme/meth']['disallowed_methods'] = ['squash']
    job = edit_and_push('c6', 'acme/meth', tree, 'src/a.py', 'a = 7\n')
    pass_ci(job['head_sha'])
    tick()
    expect(
        'when a merge method is refused the next allowed one is tried',
        rows().get('c6', 'acme/meth')['integ'] == 'merged'
        and 'Merge #' in head_subject('acme/meth'),
    )

    tree = open_chat('c7', 'acme/behind')
    job = edit_and_push('c7', 'acme/behind', tree, 'src/a.py', 'a = 8\n')
    hub.push_to_default('acme/behind', 'other.txt', 'o\n')
    hub.pulls['acme/behind'][0]['mergeable_state'] = 'behind'
    pass_ci(job['head_sha'])
    tick()
    updated = rows().get('c7', 'acme/behind')
    expect(
        'a branch that fell behind its base is brought up to date instead of merged stale',
        not hub.pulls['acme/behind'][0]['merged']
        and updated['ci'] == 'pending'
        and hub.branch_sha('acme/behind', updated['branch']) != job['head_sha'],
    )
    tick()
    head = rows().get('c7', 'acme/behind')['head_sha']
    expect(
        'Naota tracks the updated head', head == hub.branch_sha('acme/behind', updated['branch'])
    )
    pass_ci(head)
    tick()
    expect(
        'green on the updated head, it merges', rows().get('c7', 'acme/behind')['integ'] == 'merged'
    )

    tree = open_chat('c8', 'acme/conf')
    job = edit_and_push('c8', 'acme/conf', tree, 'src/a.py', 'a = 9\n')
    hub.pulls['acme/conf'][0]['mergeable'] = False
    pass_ci(job['head_sha'])
    seen = len(started)
    tick()
    expect(
        'a conflict marks the job broken and starts a single fix round that merges the base in',
        rows().get('c8', 'acme/conf')['integ'] == 'conflict'
        and len(started) == seen + 1
        and 'git merge origin/main' in started[-1][1],
    )
    expect(
        "a conflict shows the 'broken' icon",
        github_store.icon(rows().for_session('c8'))['state'] == 'broken',
    )

    left = open_chat('ca', 'acme/q')
    right = open_chat('cb', 'acme/q')
    job_a = edit_and_push('ca', 'acme/q', left, 'a.txt', 'a\n')
    job_b = edit_and_push('cb', 'acme/q', right, 'b.txt', 'b\n')
    pass_ci(job_a['head_sha'])
    pass_ci(job_b['head_sha'])
    tick()
    expect(
        'two ready PRs on one repo merge one after another, both of them',
        rows().get('ca', 'acme/q')['integ'] == 'merged'
        and rows().get('cb', 'acme/q')['integ'] == 'merged'
        and sum(1 for p in hub.pulls['acme/q'] if p['merged']) == 2,
    )


class Ctx:
    vault_root = None


def load_tool():
    spec = importlib.util.spec_from_file_location(
        'naota_github_plugin', ROOT / 'system/plugins/naota-github/plugin.py'
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def tool_ops(tool):
    def call(**args):
        return tool._chay(args, Ctx())

    text = call(op='status', chat_id='web:c3')
    expect(
        'status from the tool names the repo, CI and merge state',
        'acme/off' in text and 'đã merge' in text,
    )
    text = call(op='next', chat_id='web:c3', text='Viết tài liệu')
    expect(
        'next from the tool queues the work and warns the model against promising reports',
        'Đã xếp' in text and 'đừng hứa' in text,
    )
    qid = work.session_state('c3')['queue'][0]['id']
    expect(
        'cancel from the tool removes it',
        'Đã bỏ' in call(op='cancel', chat_id='web:c3', id=qid)
        and work.session_state('c3')['queue'] == [],
    )
    expect('the tool refuses when not in a web chat', call(op='status').startswith('ERROR'))
    expect(
        'queuing follow-up work needs a repo attached',
        call(op='next', chat_id='web:nope', text='x').startswith('ERROR'),
    )


def stale_ci_mark(tool):
    # Seen for real: the token dropped mid-CI, a person merged, Naota saw it after reconnecting,
    # and the chat was stuck on the "working / waiting for CI" icon with no way out.
    rows().ensure('c9', 'acme/stale', brain=brain_dir, worktree='')
    rows().update(
        'c9',
        'acme/stale',
        branch='naota/c9',
        head_sha='abc123',
        pr_number=7,
        ci='pending',
        integ='merged',
        post_merge='green',
        exec='done',
    )
    badge = github_store.icon(rows().for_session('c9'))
    expect(
        "a merged PR still marked CI 'pending' reads as merged, not working",
        badge['state'] == 'merged' and badge['running'] == 0 and badge['sub'] == '',
    )
    expect(
        'the watcher no longer polls a merged row with an old CI mark',
        all(row['sid'] != 'c9' for row in rows().active()),
    )
    expect(
        'a merged row with an old CI mark does not stop the repo being removed',
        work.busy_jobs(brain_dir, 'acme/stale') == [],
    )
    text = tool._chay({'op': 'status', 'chat_id': 'web:c9'}, Ctx())
    expect(
        "the tool status for that row says merged, not 'chờ CI'",
        'đã merge' in text and 'chờ CI' not in text,
    )


red_after_merge(auto_merge_and_follow_up())
switch_off_then_person()
merge_survives_closed_tab()
flagged_and_no_ci()
draft_without_ci()
method_behind_conflict_queue()
plugin = load_tool()
tool_ops(plugin)
stale_ci_mark(plugin)

hub.close()
print()
if failed:
    print(f'FAIL {len(failed)} test: ' + ', '.join(failed))
    sys.exit(1)
print('TẤT CẢ PASS')
