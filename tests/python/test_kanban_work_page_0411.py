"""Work page overhaul: a leaner board, follow-up notes, re-checking a finished
job, hints for jobs asked for again and again, routing to an assistant, and a
light mode for small jobs.

    python tests/python/test_kanban_work_page_0411.py

Why: owners found the Work page of little use and often broken. Looking into it
showed the board re-sent every job's full report every 3 seconds, listed the
OLDEST finished jobs under History, and stopped showing new jobs once 500 old
ones had piled up. A job that stopped or finished could only be retried exactly
as it was, with no way to add a word.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import time
from pathlib import Path

import aux_engine
from task_store import TaskStore
from tasks import TasksDeps
from tasks import TasksFeature


def _write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


async def _empty_workflow_stream(*_args, **_kwargs):
    if False:
        yield {}


async def _accept_report(*_args, **_kwargs):
    return True


def build_feature(tmp_path, roster=None, persona=None):
    brain = tmp_path / 'brain'
    brain.mkdir(parents=True, exist_ok=True)
    deps = TasksDeps(
        brain_root=lambda vault: str(brain),
        atomic_write_text=_write_file,
        execute_workflow=_empty_workflow_stream,
        workflows_dir=lambda name: Path(brain) / 'workflows',
        build_system_prompt=lambda name: 'system',
        aux_model=lambda: None,
        safe_tools=['Read', 'Write'],
        state_dir=tmp_path / 'state',
        scheduler_brains=lambda: [str(brain)],
        report=_accept_report,
        agent_roster=roster,
        agent_persona=persona,
    )
    return TasksFeature(deps), str(brain)


def setup_board(tmp_path):
    """Feature, brain path, the brain's store root and the store itself."""
    feature, brain = build_feature(tmp_path)
    return feature, brain, feature._ensure(brain), feature.store


def add_job(store, root, title, **options):
    options.setdefault('capability', 'files')
    options.setdefault('status', 'ready')
    return store.enqueue(root, title, 'x', **options)


def settle(store, task_id, status='done', result='ok', metadata=None):
    """Move a job straight to a final state, as a worker would leave it."""
    assert store.claim(task_id, 'w')
    if status == 'done':
        return store.complete(task_id, 'w', result, metadata=metadata or {})
    return store.block(task_id, 'w', 'transient', 'boom', result=result)


# Board ----------------------------------------------------------------------


def test_history_is_newest_first_and_new_jobs_are_never_hidden(tmp_path):
    feature, brain, root, store = setup_board(tmp_path)
    for number in range(25):
        settle(store, add_job(store, root, f'old {number}', dedupe_title=False))
    time.sleep(0.01)
    newest_done = add_job(store, root, 'newest done')
    settle(store, newest_done)
    waiting = add_job(store, root, 'fresh in queue', priority=3)

    view = feature.board_view(brain)
    history = view['operations']['history']
    assert history[0]['id'] == newest_done, [card['title'] for card in history[:3]]
    # History is paged at 20, but the total count still sees every finished job.
    assert len(history) == 20 and view['history_more'] is True
    assert view['counts']['done'] == 26
    assert any(card['id'] == waiting for card in view['operations']['queue'])

    longer = feature.board_view(brain, history_limit=40)
    assert len(longer['operations']['history']) == 26 and longer['history_more'] is False
    store.close()


def test_open_jobs_are_not_crowded_out_by_old_finished_ones(tmp_path):
    _feature, _brain, root, store = setup_board(tmp_path)
    for number in range(8):
        settle(store, add_job(store, root, f'done {number}', priority=1, dedupe_title=False))
    late_arrival = add_job(store, root, 'late low priority', priority=3)

    lists = store.board_lists(root, history_limit=3, cap=5)
    assert [card['id'] for card in lists['open']] == [late_arrival]
    store.close()


def test_card_is_slim_and_unchanged_board_answers_unchanged(tmp_path):
    feature, brain, root, store = setup_board(tmp_path)
    task_id = add_job(store, root, 'Long report')
    bulky_meta = {'tool_calls': ['Read'] * 100, 'acceptance': ['a'], 'acceptance_check': 'ai'}
    settle(store, task_id, result='x' * 5000, metadata=bulky_meta)

    view = feature.board_view(brain)
    card = view['operations']['history'][0]
    # Long results are cut for the card and the tool trace is left off.
    assert len(card['result']) == TasksFeature.CARD_RESULT_CHARS and card['result_more'] is True
    assert 'tool_calls' not in card['metadata'] and card['metadata']['acceptance_check'] == 'ai'

    # Polling with the current revision gets a tiny "nothing new" answer.
    same = feature.board_view(brain, rev=view['rev'])
    assert same == {'schema': 2, 'unchanged': True, 'rev': view['rev']}

    add_job(store, root, 'Another')
    after_new_job = feature.board_view(brain, rev=view['rev'])
    assert not after_new_job.get('unchanged') and after_new_job['rev'] != view['rev']
    # Switching orchestration also counts as a change.
    store.set_orchestration(root, 'auto')
    assert not feature.board_view(brain, rev=after_new_job['rev']).get('unchanged')
    store.close()


# Follow-up notes ------------------------------------------------------------


def test_followup_on_a_done_job_requeues_it_with_the_note_and_last_report(tmp_path):
    feature, brain, root, store = setup_board(tmp_path)
    task_id = store.enqueue(root, 'Article', 'write it', capability='files', status='ready')
    settle(
        store,
        task_id,
        result='Wrote article.md with 3 paragraphs.',
        metadata={'acceptance': ['article.md exists'], 'acceptance_check': 'unverified'},
    )

    outcome = asyncio.run(feature.followup(task_id, 'Make paragraph 2 shorter', brain=brain))
    assert outcome['ok'] and outcome['status'] == 'ready', outcome

    task = store.get_task(task_id)
    meta = task['metadata']
    assert task['attempts'] == 0 and task['block_kind'] == ''
    note = meta['qa'][-1]
    assert note['kind'] == 'followup' and note['a'] == 'Make paragraph 2 shorter'
    assert '3 paragraphs' in note['progress']
    # The old verdict is dropped; the criteria themselves stay for the next check.
    assert 'acceptance_check' not in meta and meta['acceptance'] == ['article.md exists']
    prompt_block = TasksFeature._hoi_dap(task)
    expected_parts = ('Chủ dặn thêm', 'Make paragraph 2 shorter', '3 paragraphs')
    assert all(part in prompt_block for part in expected_parts)
    store.close()


def test_followup_refuses_running_and_waiting_jobs(tmp_path):
    feature, brain, root, store = setup_board(tmp_path)

    def follow_up(task_id, text):
        return asyncio.run(feature.followup(task_id, text, brain=brain))

    running = add_job(store, root, 'Running')
    assert store.claim(running, 'w')
    assert not follow_up(running, 'note')['ok']
    assert store.get_task(running)['status'] == 'running'

    # A job already waiting on a question must be answered, not followed up.
    asking = add_job(store, root, 'Waiting')
    assert store.claim(asking, 'w2')
    store.ask(asking, 'w2', 'Which file?')
    outcome = follow_up(asking, 'note')
    assert not outcome['ok'] and store.get_task(asking)['block_kind'] == 'needs_input'
    assert not follow_up(asking, '   ')['ok']
    store.close()


def test_followup_on_a_blocked_job_runs_it_again(tmp_path):
    feature, brain, root, store = setup_board(tmp_path)
    task_id = add_job(store, root, 'Broken', max_attempts=1)
    settle(store, task_id, status='blocked')
    assert store.get_task(task_id)['status'] == 'blocked'
    assert asyncio.run(feature.followup(task_id, 'Use the other folder', brain=brain))['ok']
    assert store.get_task(task_id)['status'] == 'ready'
    store.close()


# Checking a finished job again ----------------------------------------------


def run_verify(feature, brain, task_id, verdict):
    """Start a re-check whose checker returns `verdict`, and wait for it to finish."""

    async def fixed_verdict(task, result):
        return verdict

    feature._check_acceptance = fixed_verdict

    async def verify_and_wait():
        outcome = await feature.verify(task_id, brain=brain)
        for _ in range(50):
            if task_id not in feature._verifying:
                break
            await asyncio.sleep(0.01)
        return outcome

    return asyncio.run(verify_and_wait())


def test_verify_marks_checked_or_sends_the_job_back_with_the_reason(tmp_path):
    feature, brain, root, store = setup_board(tmp_path)
    unchecked = {'acceptance': ['file a.md has 3 sections'], 'acceptance_check': 'unverified'}

    passing = add_job(store, root, 'Good')
    settle(store, passing, metadata=dict(unchecked))
    assert run_verify(feature, brain, passing, (True, '', 'ai'))['started']
    assert store.get_task(passing)['metadata']['acceptance_check'] == 'ai'
    assert store.get_task(passing)['status'] == 'done'

    failing = add_job(store, root, 'Bad')
    settle(store, failing, metadata=dict(unchecked))
    run_verify(feature, brain, failing, (False, 'Only 2 sections in a.md', 'ai'))
    task = store.get_task(failing)
    # A failed re-check is not a question. The owner asked for it, so the job
    # waits for their choice (fix and rerun, or accept) with no empty reply box.
    assert task['status'] == 'blocked' and task['block_kind'] == 'acceptance_failed'
    assert 'Only 2 sections' in task['block_reason'] and (
        task['metadata']['acceptance_check'] == 'failed'
    )
    assert TasksFeature._cau_hoi_dang_cho(task) == ''
    resolved, error = store.resolve_acceptance(failing, 'fix')
    assert resolved and resolved['status'] == 'ready', error
    store.close()


def test_a_check_cut_short_by_a_restart_can_run_again(tmp_path):
    # 'checking' left behind by a restart must not lock the job out of a new check.
    feature, brain, root, store = setup_board(tmp_path)
    task_id = add_job(store, root, 'Stuck')
    settle(store, task_id, metadata={'acceptance': ['a'], 'acceptance_check': 'checking'})
    assert run_verify(feature, brain, task_id, (True, '', 'ai'))['started']
    assert store.get_task(task_id)['metadata']['acceptance_check'] == 'ai'
    store.close()


def test_verify_needs_a_finished_job_with_criteria(tmp_path):
    feature, brain, root, store = setup_board(tmp_path)
    still_queued = add_job(store, root, 'Queued')
    assert not asyncio.run(feature.verify(still_queued, brain=brain))['ok']
    no_criteria = add_job(store, root, 'No criteria')
    settle(store, no_criteria)
    assert not asyncio.run(feature.verify(no_criteria, brain=brain))['ok']
    store.close()


# Hints for repeated jobs ----------------------------------------------------


def test_a_job_asked_for_three_times_becomes_a_hint_until_dismissed(tmp_path):
    feature, brain, root, store = setup_board(tmp_path)
    for day in ('28/10', '29/10', '30/10'):
        task_id = store.enqueue(
            root,
            f'Báo cáo doanh thu ngày {day}',
            'Tổng hợp doanh thu POS',
            capability='files',
            status='ready',
            created_by='chat',
        )
        settle(store, task_id)
    # Jobs an agent queued are not the owner repeating themselves; they must not count.
    for number in range(3):
        store.enqueue(
            root,
            f'Agent job {number} báo cáo doanh thu',
            'x',
            status='ready',
            created_by='agent:x',
            dedupe_title=False,
        )

    hints = feature.board_view(brain)['hints']
    assert len(hints) == 1 and hints[0]['count'] == 3, hints
    assert 'doanh thu' in hints[0]['title']
    store.dismiss_hint(root, hints[0]['key'])
    assert feature.board_view(brain)['hints'] == []
    store.close()


def test_two_similar_jobs_are_not_a_hint(tmp_path):
    feature, brain, root, store = setup_board(tmp_path)
    titles = ('Viết bài Facebook về nước mắm', 'Viết bài Facebook về nước mắm 2', 'Dọn thư mục ảnh')
    for title in titles:
        store.enqueue(root, title, 'x', status='ready', created_by='user', dedupe_title=False)
    assert feature.board_view(brain)['hints'] == []
    store.close()


# Routing to an assistant and light runs -------------------------------------

ROSTER = [{'slug': 'viet-email', 'name': 'Viết email', 'role': 'Viết email bán hàng', 'key': 'k1'}]


class CannedSpecCli:
    """A specifier CLI that answers every prompt with one fixed JSON text."""

    def __init__(self, reply_text):
        self.reply_text = reply_text

    def is_available(self):
        return True

    async def query(self, _prompt):
        yield {'type': 'final', 'content': self.reply_text}


def run_specifier(tmp_path, monkeypatch, reply_text, roster):
    """Return the spec the specifier produced and the prompt it was given."""
    seen_prompt = {}
    feature, brain = build_feature(tmp_path, roster=lambda root: roster)
    monkeypatch.setattr(aux_engine, 'read_spec', lambda *a, **k: {'provider': 'anthropic-cli'})
    feature._base_cli = lambda task, *a, **k: CannedSpecCli(reply_text)
    real_query = feature._query

    async def capture_prompt(cli, prompt):
        seen_prompt['text'] = prompt
        return await real_query(cli, prompt)

    feature._query = capture_prompt
    task = {
        'id': 't1',
        'brain_root': feature._ensure(brain),
        'title': 'Viết email chào hàng',
        'intent': 'viết email',
        'idempotency_key': '',
    }
    spec, _error = asyncio.run(feature._specify(task))
    feature.store.close()
    return spec, seen_prompt.get('text', '')


def spec_json(capability='files', effort=None, agent=None):
    fields = [
        '"intent":"x"',
        f'"capability":"{capability}"',
        '"execution_mode":"auto"',
        '"acceptance":[]',
    ]
    if effort:
        fields.append(f'"effort":"{effort}"')
    if agent:
        fields.append(f'"agent":"{agent}"')
    return '{' + ','.join(fields) + '}'


def test_specifier_routes_to_a_listed_assistant_only(tmp_path, monkeypatch):
    reply = spec_json(effort='normal', agent='viet-email')
    spec, prompt = run_specifier(tmp_path, monkeypatch, reply, ROSTER)
    assert spec['agent'] == {'slug': 'viet-email', 'name': 'Viết email', 'key': 'k1'}
    assert 'viet-email: Viết email (Viết email bán hàng)' in prompt

    # An assistant the roster does not know is dropped rather than invented.
    spec, _ = run_specifier(tmp_path / 'b', monkeypatch, spec_json(agent='made-up'), ROSTER)
    assert spec['agent'] is None


def test_light_effort_only_for_jobs_that_stay_in_the_brain(tmp_path, monkeypatch):
    def effort_for(subdir, capability):
        reply = spec_json(capability=capability, effort='light')
        return run_specifier(tmp_path / subdir, monkeypatch, reply, [])[0]['effort']

    assert effort_for('', 'files') == 'light'
    # Anything touching the outside world or code keeps full effort.
    assert effort_for('b', 'external-write') == 'normal'
    assert effort_for('c', 'code') == 'normal'


def test_lighten_only_lowers_effort():
    class BareCli:
        pass

    expected = {'high': 'low', 'medium': 'low', 'low': 'low', 'off': 'off', None: None}
    for before, after in expected.items():
        cli = BareCli()
        if before is not None:
            cli.effort = before
        TasksFeature._lighten(cli)
        assert getattr(cli, 'effort', None) == after, (before, getattr(cli, 'effort', None))


def test_routed_job_runs_with_the_assistants_persona(tmp_path):
    persona_requests = []

    def load_persona(root, slug, key):
        persona_requests.append((slug, key))
        return '# VAI'

    feature, brain = build_feature(tmp_path, persona=load_persona)
    root = feature._ensure(brain)
    routed = {
        'brain_root': root,
        'idempotency_key': '',
        'metadata': {'agent': {'slug': 'viet-email', 'name': 'Viết email', 'key': 'k1'}},
    }
    assert feature._persona(routed, root) == '# VAI' and persona_requests == [('viet-email', 'k1')]
    assert feature._persona({'brain_root': root, 'metadata': {}}, root) == ''
    feature.store.close()


def test_a_finished_run_records_how_long_it_took(tmp_path):
    feature, brain = build_feature(tmp_path)
    root = feature._ensure(brain)

    async def quick_worker(task):
        await asyncio.sleep(0.01)
        return 'Done.', '', False, {}

    feature._execute = quick_worker

    async def run_one_job():
        task_id = feature.store.enqueue(root, 'Quick', 'x', capability='files', status='ready')
        assert await feature._claim_and_spawn(task_id)
        await feature._workers[task_id]
        return feature.store.get_task(task_id)

    task = asyncio.run(run_one_job())
    assert task['status'] == 'done' and task['metadata']['run_seconds'] == 0
    assert TasksFeature._card(task)['metadata']['run_seconds'] == 0
    feature.store.close()


# "Naota is asking you" versus "Naota is handling it" -------------------------
# Owners who are not technical were worried by a "Needs you" label on stopped
# jobs they could not fix and did not need to; only real decisions ask now.

STOP_REASONS = ('question', 'permission', 'review', 'technical', 'limit')


def board_with_stopped_jobs(tmp_path):
    feature, brain, root, store = setup_board(tmp_path)
    job_ids = {}
    for label in STOP_REASONS:
        job_ids[label] = add_job(store, root, label, max_attempts=1)
        assert store.claim(job_ids[label], 'w')
    store.ask(job_ids['question'], 'w', 'Which file?')
    store.block(job_ids['permission'], 'w', 'capability', 'needs to send for real')
    store.complete(job_ids['review'], 'w', 'draft', needs_approval=True)
    store.block(
        job_ids['technical'], 'w', 'transient', 'ConnectionResetError: [Errno 104] peer reset'
    )
    store.block(
        job_ids['limit'], 'w', 'limit', 'Gói Claude hết lượt, mốc mở lại quá xa để tự đợi (Nov 3).'
    )
    return feature, brain, root, job_ids


def test_only_what_the_owner_alone_can_move_on_asks_for_them(tmp_path):
    feature, brain, _root, _ids = board_with_stopped_jobs(tmp_path)
    operations = feature.board_view(brain)['operations']
    asking_titles = {card['title'] for card in operations['attention']}
    handled_by_title = {card['title']: card for card in operations['handled']}

    assert asking_titles == {'question', 'permission', 'review'}, asking_titles
    assert set(handled_by_title) == {'technical', 'limit'}, set(handled_by_title)
    # The handled cards carry a calm line; raw error text stays in block_reason only.
    technical_line = handled_by_title['technical']['calm']
    assert 'không cần làm gì' in technical_line and 'ConnectionResetError' not in technical_line
    assert handled_by_title['limit']['calm'].startswith('Gói Claude hết lượt')
    assert all(card['waits_for_owner'] for card in operations['attention'])
    assert 'ConnectionResetError' in handled_by_title['technical']['block_reason']
    feature.store.close()


def test_wiping_one_area_leaves_the_other(tmp_path):
    feature, brain, root, _ids = board_with_stopped_jobs(tmp_path)
    assert feature.store.archive_attention(root, owner=False) == 2
    operations = feature.board_view(brain)['operations']
    assert operations['handled'] == [] and len(operations['attention']) == 3
    assert feature.store.archive_attention(root, owner=True) == 3
    assert feature.board_view(brain)['operations']['attention'] == []
    feature.store.close()


def test_a_technical_pause_is_reported_quietly_and_asks_nothing(tmp_path):
    import tasks as tasks_mod

    feature, brain = build_feature(tmp_path)
    sent = []

    async def capture_report(chat_id, text, quiet=False, **kw):
        sent.append({'text': text, 'quiet': quiet})
        return True

    feature.deps.report = capture_report
    # Shorten the batching window so the test does not wait seconds.
    tasks_mod.BAO_GOM_GIAY = 0.05

    def blocked_job(job_id, title, kind, reason):
        return {
            'status': 'blocked',
            'chat_id': 'web:a',
            'brain_root': brain,
            'id': job_id,
            'title': title,
            'block_kind': kind,
            'block_reason': reason,
        }

    async def report_both():
        await feature._report(
            blocked_job('a', 'Sync sheet', 'transient', 'HTTP 502 from sheets.googleapis.com')
        )
        await feature._report(
            blocked_job('b', 'Post the article', 'capability', 'needs to post for real')
        )
        await asyncio.sleep(0.3)

    asyncio.run(report_both())
    technical = [msg for msg in sent if 'Sync sheet' in msg['text']]
    permission = [msg for msg in sent if 'Post the article' in msg['text']]
    assert len(technical) == 1 and len(permission) == 1, sent

    technical_text = technical[0]['text']
    assert technical[0]['quiet'] is True and 'không cần làm gì' in technical_text
    assert '⚠' not in technical_text and 'cần bạn xem' not in technical_text
    # Reassurance comes first, the raw error after it.
    assert technical_text.index('không cần làm gì') < technical_text.index('HTTP 502')
    assert permission[0]['quiet'] is False and 'cho phép' in permission[0]['text']
    feature.store.close()


def test_store_keeps_old_boards_working(tmp_path):
    """Reopening an existing store adds the hint table without disturbing anything else."""
    db_path = tmp_path / 'q.sqlite3'
    TaskStore(db_path).close()
    store = TaskStore(db_path)
    root = str(tmp_path / 'b')
    # Dismissing the same hint twice must be harmless.
    store.dismiss_hint(root, 'a b')
    store.dismiss_hint(root, 'a b')
    assert store.repeat_hints(root) == []
    store.close()


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
