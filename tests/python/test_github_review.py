"""Chat-driven GitHub, phase G5: cross review, per-repo lessons, metrics, many repos and many engines.

    python tests/run.py github_review      (offline: a local fake GitHub plus bare repos; git and bash required)

Pinned down here. Criterion 11: two chats on two engines keep their engine and credentials apart (PR body,
git environment). Criterion 12: a chat holding one green and one red repo shows the worse state and never
claims it is done. Also spec 10 (a review from another engine family, findings returned to the author, a
rejection recorded, a skipped review noted on the PR), 13.1 (a real failure turns into a lesson in the
brain that the next turn reads) and 13.2 (metrics by engine and model).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib.util
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ghr-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from _fake_github import FakeGitHub, GOOD_TOKEN  # noqa: E402

hub = FakeGitHub()
os.environ['NAOTA_GITHUB_API'] = hub.url

import github_repos  # noqa: E402
import github_store  # noqa: E402
import github_work as work  # noqa: E402

failed = []
notes = []  # (session, text, ok)
started = []  # (session, prompt)
asked = []  # (provider, prompt, model) every review request
reviewer = {'text': '{"findings": []}', 'fail': False}
CLEAN = '{"findings": []}'
FINDING = '{"findings": [{"file": "src/a.py", "line": 1, "problem": "a phải là số âm", "scenario": "gọi f(2)"}]}'
ENGINE_OF = {'cc': 'anthropic-cli', 'cx': 'openai'}
ALL_REVIEWERS = ['anthropic-cli', 'openai', 'gemini']


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed.append(label)


async def _on_notify(sid, text, ok):
    notes.append((sid, text, ok))


async def _on_turn(sid, text):
    started.append((sid, text))
    return True


async def _fake_review(prompt, provider, model=''):
    asked.append((provider, prompt, model))
    if reviewer['fail']:
        raise RuntimeError('reviewer down')
    return reviewer['text']


def plain_info(sid):
    return {
        'title': f'Việc {sid}',
        'engine': ENGINE_OF.get(sid[:2], 'anthropic-cli'),
        'model': 'm-' + sid[:2],
    }


work.configure(
    notify=_on_notify,
    start_turn=_on_turn,
    review=_fake_review,
    reviewers=lambda: list(ALL_REVIEWERS),
    session_info=plain_info,
)
brain_dir = tempfile.mkdtemp(prefix='brain-')
github_repos.connect(GOOD_TOKEN)
rows = github_store.store
environ_at_start = dict(os.environ)


def drive(coro):
    return asyncio.run(coro)


def tick():
    drive(work.tick())


def open_chat(sid, repos):
    for name in repos:
        if name not in hub.repos:
            hub.add_repo(name, files={'README.md': 'x\n', 'src/a.py': 'a = 1\n'})
    github_repos.attach(sid, brain_dir, brain_dir, repos)
    for name in repos:
        github_repos.set_checks(brain_dir, name, [])
    return {
        item['full_name']: Path(item['worktree'])
        for item in github_repos.session_repos(sid, brain_dir)
    }


def write_turn(sid, tree, rel, body, msg='đổi'):
    (tree / rel).write_text(body, encoding='utf-8')
    drive(work.after_turn(sid, brain_dir, msg))


def one_repo(sid, repo, body, review_on=False, auto=True):
    """Open a single-repo chat, set its switches, write src/a.py and return the worktree."""
    tree = open_chat(sid, [repo])[repo]
    if review_on:
        github_repos.set_review(brain_dir, repo, True)
    if not auto:
        github_repos.set_auto_merge(brain_dir, repo, False)
    write_turn(sid, tree, 'src/a.py', body)
    return tree


def ci(sid, repo, *runs):
    hub.set_checks(rows().get(sid, repo)['head_sha'], list(runs))


def pass_ci(sid, repo):
    ci(sid, repo, ('test', 'completed', 'success'))


def integ(sid, repo):
    return rows().get(sid, repo)['integ']


def said(sid, *parts):
    return any(s == sid and all(p in text for p in parts) for s, text, _ in notes)


async def _wait_person_review(sid, repo, provider=''):
    out = work.review_now(sid, repo, provider)
    pending = work._PERSON_REVIEWS.get(work._person_key(sid, repo))
    if pending is not None:
        await pending
    return out


def review_now(sid, repo, provider=''):
    return drive(_wait_person_review(sid, repo, provider))


def refusal(fn, *args):
    try:
        fn(*args)
    except github_repos.RepoError as err:
        return str(err)
    return ''


def parsing():
    found = work.parse_findings('Here: {"findings":[{"file":"a.py","line":3,"problem":"x"}]}')
    expect('a JSON object buried in prose is still parsed', found[0]['line'] == 3)
    expect(
        "an answer that cannot be read gives None rather than 'no findings'",
        work.parse_findings('looks fine to me') is None,
    )
    expect('an empty findings list means nothing was found', work.parse_findings(CLEAN) == [])


def default_off():
    one_repo('cc0', 'acme/off', 'a = 10\n')
    pass_ci('cc0', 'acme/off')
    before = len(asked)
    tick()
    expect(
        'by default there is no cross review and a green CI merges',
        len(asked) == before and integ('cc0', 'acme/off') == 'merged',
    )
    settings = github_repos.review_settings(github_repos.find(brain_dir, 'acme/off'))
    expect('the per-repo switch starts out off', settings['on'] is False)


def switch_on_findings():
    one_repo('cc1', 'acme/app', 'a = 2\n', review_on=True)
    reviewer['text'] = FINDING
    pass_ci('cc1', 'acme/app')
    turns_before = len(started)
    tick()
    job = rows().get('cc1', 'acme/app')
    expect('with the switch on the diff gets reviewed', asked and 'a = 2' in asked[-1][1])
    expect(
        'unless told otherwise the chat engine and model do the review',
        asked[-1][0] == 'anthropic-cli' and asked[-1][2] == 'm-cc',
    )
    expect(
        'a finding keeps the PR from merging',
        job['integ'] != 'merged' and not hub.pulls['acme/app'][0]['merged'],
    )
    expect('the findings are NOT pushed to the author by themselves', len(started) == turns_before)
    expect(
        'the chat shows the findings plus both choices', said('cc1', 'a phải là số âm', 'Bỏ qua')
    )
    panel = work.session_state('cc1')['repos'][0]['review_open']
    expect('the panel shows the findings still open', panel[0]['problem'] == 'a phải là số âm')
    tick()
    expect('one head is reviewed a single time', sum(1 for x in asked if 'a = 2' in x[1]) == 1)
    drive(work.review_fix('cc1', 'acme/app'))
    expect(
        "'Fix them' starts a single fix round carrying the findings",
        len(started) == turns_before + 1
        and started[-1][1].startswith(work.FIX_MARKER + ' Review chéo')
        and 'a phải là số âm' in started[-1][1],
    )
    drive(work.after_turn('cc1', brain_dir, started[-1][1]))  # author checked and changed nothing
    expect(
        'when the author rejects the findings they are released',
        not work.open_findings(rows().get('cc1', 'acme/app')),
    )
    tick()
    expect('after that the PR merges', integ('cc1', 'acme/app') == 'merged')


def skip_and_newer_commit():
    one_repo('cc2', 'acme/two', 'a = 3\n', review_on=True)
    pass_ci('cc2', 'acme/two')
    tick()
    expect(
        'a finding is holding it',
        integ('cc2', 'acme/two') == 'ready' and work.open_findings(rows().get('cc2', 'acme/two')),
    )
    drive(work.review_skip('cc2', 'acme/two'))
    expect("'Skip and merge' merges right away", integ('cc2', 'acme/two') == 'merged')

    tree = one_repo('cc8', 'acme/newer', 'a = 30\n', auto=False)
    pass_ci('cc8', 'acme/newer')
    tick()
    review_now('cc8', 'acme/newer')
    expect(
        'a review asked by a person stores findings',
        work.open_findings(rows().get('cc8', 'acme/newer')),
    )
    reviewer['text'] = CLEAN
    write_turn('cc8', tree, 'src/a.py', 'a = -30\n')
    expect(
        'after a newer commit the old findings stop holding the merge',
        not work.open_findings(rows().get('cc8', 'acme/newer')),
    )


async def _slow_review_over_green():
    release = asyncio.Event()
    real = work._review

    async def waiting(prompt, provider, model=''):
        await release.wait()  # CI goes green while this review is still going
        return await real(prompt, provider, model)

    work.configure(review=waiting)
    out = work.review_now('cc3', 'acme/manual', 'gemini')
    pending = work._PERSON_REVIEWS[work._person_key('cc3', 'acme/manual')]
    pass_ci('cc3', 'acme/manual')
    await work.tick()  # green CI while the review runs must not merge past it
    during = integ('cc3', 'acme/manual')
    release.set()
    await pending
    work.configure(review=real)
    return out, during


def person_review_switch_off():
    one_repo('cc3', 'acme/manual', 'a = 4\n')
    reviewer['text'] = FINDING
    out, during = drive(_slow_review_over_green())
    expect(
        'Review now uses the engine the person chose',
        out['reviewer'].startswith('gemini') and asked[-1][0] == 'gemini',
    )
    expect("green CI in the middle of a person's review does not merge past it", during != 'merged')
    tick()
    expect('then its findings hold the merge', integ('cc3', 'acme/manual') != 'merged')
    expect(
        'a plan that runs through a CLI cannot be chosen as reviewer',
        'openai-oauth' in refusal(review_now, 'cc3', 'acme/manual', 'openai-oauth'),
    )
    drive(work.review_skip('cc3', 'acme/manual'))
    expect("skipping after a person's review merges", integ('cc3', 'acme/manual') == 'merged')
    expect(
        'once merged there is nothing left to review',
        bool(refusal(review_now, 'cc3', 'acme/manual')),
    )
    reviewer['text'] = CLEAN


def pinned_and_task_request():
    tree = open_chat('cc4', ['acme/pin'])['acme/pin']
    github_repos.set_review(brain_dir, 'acme/pin', True, 'openai')
    write_turn('cc4', tree, 'src/a.py', 'a = 5\n')
    pass_ci('cc4', 'acme/pin')
    tick()
    expect(
        'the reviewer pinned on the repo does the review',
        asked[-1][0] == 'openai' and integ('cc4', 'acme/pin') == 'merged',
    )
    expect(
        'the chat is told the review came back clean',
        any(s == 'cc4' and 'review' in text.lower() for s, text, _ in notes),
    )

    requests = {'cc7': 'Đổi lời chào thành tiếng Anh'}
    work.configure(
        session_info=lambda sid: {
            'title': 'Tiêu đề cũ của cuộc trò chuyện',
            'task': requests.get(sid, ''),
            'engine': ENGINE_OF.get(sid[:2], 'anthropic-cli'),
            'model': 'm-' + sid[:2],
        }
    )
    one_repo('cc7', 'acme/task', 'a = 11\n', review_on=True)
    expect(
        "the PR takes its title from the job's own request, not from the chat title",
        hub.pulls['acme/task'][0]['title'] == 'Đổi lời chào thành tiếng Anh',
    )
    before = len(asked)
    pass_ci('cc7', 'acme/task')
    tick()
    expect(
        'the reviewer is handed the latest request to measure against',
        len(asked) == before + 1 and 'Đổi lời chào thành tiếng Anh' in asked[-1][1],
    )
    work.configure(session_info=plain_info)


def no_or_broken_reviewer():
    work.configure(reviewers=lambda: [])
    one_repo('cc5', 'acme/solo', 'a = 12\n', review_on=True)
    pass_ci('cc5', 'acme/solo')
    tick()
    expect('with no reviewer the merge is not held up', integ('cc5', 'acme/solo') == 'merged')
    expect(
        'with no reviewer the chat explains why and what could review',
        said('cc5', 'API', 'ChatGPT'),
    )
    work.configure(reviewers=lambda: list(ALL_REVIEWERS))

    reviewer['fail'] = True
    one_repo('ccD', 'acme/down', 'a = 13\n', review_on=True)
    pass_ci('ccD', 'acme/down')
    tick()
    expect(
        'a reviewer that breaks is skipped with a notice and the PR merges',
        integ('ccD', 'acme/down') == 'merged',
    )
    down = [text for s, text, _ in notes if s == 'ccD' and 'reviewer down' in text]
    expect(
        'with every reviewer down the notice lists who was tried and why',
        bool(down) and 'anthropic-cli' in down[-1] and 'openai' in down[-1],
    )
    reviewer['fail'] = False


async def _claude_down(prompt, provider, model=''):
    asked.append((provider, prompt, model))
    if provider == 'anthropic-cli':
        raise RuntimeError('claude down')
    return CLEAN


def fallback_reviewer():
    real = work._review
    work.configure(review=_claude_down)
    start = len(asked)
    one_repo('cc9', 'acme/next', 'a = 14\n', review_on=True)
    pass_ci('cc9', 'acme/next')
    tick()
    expect(
        'when a reviewer cannot run the next one takes over',
        [x[0] for x in asked[start:]] == ['anthropic-cli', 'openai'],
    )
    job = rows().get('cc9', 'acme/next')
    expect(
        'a clean review from the fallback reviewer lets the PR merge',
        job['integ'] == 'merged' and (job['gate'] or {}).get('reviewer') == 'openai',
    )
    expect(
        "since the fallback ran there is no 'did not run' notice",
        not any(
            s == 'cc9' and ('did not run' in text or 'không chạy được' in text)
            for s, text, _ in notes
        ),
    )
    work.configure(review=real)


def restart_clears_flag():
    job = rows().get('cc8', 'acme/newer')
    rows().update('cc8', 'acme/newer', gate=dict(job.get('gate') or {}, review_running=True))
    work.reconcile_on_start()
    expect(
        "a restart wipes an old 'review running' flag",
        not (rows().get('cc8', 'acme/newer')['gate'] or {}).get('review_running'),
    )


def lessons():
    tree = one_repo('cc5', 'acme/learn', 'a = 6\n', auto=False)
    ci('cc5', 'acme/learn', ('unit-tests', 'completed', 'failure', 901))
    tick()
    write_turn('cc5', tree, 'src/a.py', 'a = 7\n', msg=started[-1][1])
    ci('cc5', 'acme/learn', ('unit-tests', 'completed', 'success'))
    tick()
    expect(
        '13.1: a CI failure that later got fixed turns into a lesson',
        any('unit-tests' in x for x in work.read_lessons(brain_dir, 'acme/learn')),
    )
    where = work.lessons_path(brain_dir, 'acme/learn')
    expect(
        '13.1: lessons are kept in the brain and not in the repo',
        where.is_file() and str(where).startswith(brain_dir) and not (tree / 'Naota').exists(),
    )
    expect(
        '13.1: the prompt of the next turn includes the lesson',
        'unit-tests' in github_repos.prompt_block('cc5', brain_dir),
    )
    for i in range(40):
        work.add_lesson(brain_dir, 'acme/learn', f'bài học {i}')
    expect(
        '13.1: the number of lessons is capped',
        len(work.read_lessons(brain_dir, 'acme/learn')) == work.LESSONS_MAX,
    )
    expect(
        '13.1: a lesson already present is not added again',
        work.add_lesson(brain_dir, 'acme/learn', 'bài học 39') is False,
    )


def metrics():
    table = {(m['engine'], m['model']): m for m in work.metrics_summary()}
    key = ('anthropic-cli', 'm-cc')
    expect('13.2: metrics are split by engine and model', key in table and table[key]['jobs'] >= 3)
    expect(
        '13.2: the green-on-first-push share and the review findings are counted',
        0 <= table[key]['first_push_green_pct'] <= 100 and table[key]['review_findings'] >= 1,
    )


def two_repos_one_chat():
    trees = open_chat('cc6', ['acme/g', 'acme/r'])
    write_turn('cc6', trees['acme/g'], 'src/a.py', 'a = 8\n')
    write_turn('cc6', trees['acme/r'], 'src/a.py', 'a = 9\n')
    ci('cc6', 'acme/g', ('test', 'completed', 'success'))
    ci('cc6', 'acme/r', ('test', 'completed', 'failure', 950))
    tick()
    chat_rows = rows().for_session('cc6')
    expect(
        'every repo holds its own state',
        {row['full_name']: row['integ'] for row in chat_rows}
        == {'acme/g': 'merged', 'acme/r': 'pr_open'},
    )
    expect(
        "criterion 12: a single merged repo does not turn the chat 'merged'",
        github_store.icon(chat_rows)['state'] != 'merged',
    )
    rows().update('cc6', 'acme/r', exec='stuck', stuck_reason='x')
    expect(
        "criterion 12: one stuck repo puts the chat on 'needs attention'",
        github_store.icon(rows().for_session('cc6'))['state'] == 'broken',
    )
    expect(
        'criterion 12: follow-up work waits on every repo in the chat',
        drive(work.maybe_next('cc6')) is False,
    )


def two_engines():
    left = open_chat('cxA', ['acme/eng'])['acme/eng']
    right = open_chat('ccB', ['acme/eng'])['acme/eng']
    write_turn('cxA', left, 'x.txt', 'a\n')
    write_turn('ccB', right, 'y.txt', 'b\n')

    def pr_of(sid):
        branch = rows().get(sid, 'acme/eng')['branch']
        return next(p for p in hub.pulls['acme/eng'] if p['head']['ref'] == branch)

    expect(
        'criterion 11: every PR names the engine of its own chat',
        'openai m-cx' in pr_of('cxA')['body'] and 'anthropic-cli m-cc' in pr_of('ccB')['body'],
    )
    expect(
        'criterion 11: the metrics row of each chat keeps that engine',
        rows().get('cxA', 'acme/eng')['engine'] == 'openai'
        and rows().get('ccB', 'acme/eng')['engine'] == 'anthropic-cli',
    )

    def git_vars(env):
        return {k: v for k, v in env.items() if k.startswith('GIT_')}

    expect(
        'criterion 11: no credential or identity ends up in the process environment',
        git_vars(os.environ) == git_vars(environ_at_start)
        and GOOD_TOKEN not in ''.join(os.environ.values()),
    )


class Ctx:
    vault_root = None


def tool_from_chat():
    spec = importlib.util.spec_from_file_location(
        'naota_github_plugin', ROOT / 'system/plugins/naota-github/plugin.py'
    )
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)

    async def _call(args):
        out = plugin._chay(args, Ctx())
        if asyncio.iscoroutine(out):
            out = await out
        pending = work._PERSON_REVIEWS.get(work._person_key('ccT', 'acme/tool'))
        if pending is not None:
            await pending
        return out

    def call(**args):
        return drive(_call(dict(args, chat_id='web:ccT')))

    one_repo('ccT', 'acme/tool', 'a = 21\n', auto=False)
    reviewer['text'] = FINDING
    before = len(asked)
    out = call(op='review')
    expect(
        "review from the tool starts reviewing the chat's single PR",
        'Đã bắt đầu review' in out and len(asked) == before + 1,
    )
    expect(
        'status from the tool shows the findings waiting on the person',
        'a phải là số âm' in call(op='status'),
    )
    out = call(op='review', provider='grok-cli')
    expect(
        'review from the tool turns down an engine that cannot review',
        out.startswith('ERROR') and 'grok-cli' in out,
    )
    expect(
        'review from the tool reports a repo with no PR in this chat',
        call(op='review', repo='acme/none').startswith('ERROR'),
    )
    ci('ccT', 'acme/tool', ('Build', 'completed', 'failure', 9901))
    out = call(op='rerun')
    expect(
        "rerun from the tool reruns the red CI of the chat's single PR",
        'Đã chạy lại CI' in out and 9901 in hub.reruns,
    )
    pass_ci('ccT', 'acme/tool')
    tick()
    out = call(op='review_skip')
    expect(
        'review_skip from the tool drops the findings and merges',
        'merge' in out and integ('ccT', 'acme/tool') == 'merged',
    )
    reviewer['text'] = CLEAN


parsing()
default_off()
switch_on_findings()
skip_and_newer_commit()
person_review_switch_off()
pinned_and_task_request()
no_or_broken_reviewer()
fallback_reviewer()
restart_clears_flag()
lessons()
metrics()
two_repos_one_chat()
two_engines()
tool_from_chat()

hub.close()
print()
if failed:
    print(f'FAIL {len(failed)} test: ' + ', '.join(failed))
    sys.exit(1)
print('TẤT CẢ PASS')
