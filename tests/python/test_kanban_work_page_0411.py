"""The Work page rebuild: a lighter board, follow-up notes, a second check of a finished job, hints
for jobs the owner keeps asking for, routing to an assistant, and a light run for small jobs.

    python tests/python/test_kanban_work_page_0411.py

Background: owners said the Work page was not much help and often broken. On inspection the board
re-sent the full report of every job every 3 seconds, showed the OLDEST finished jobs under History,
and stopped listing new jobs once 500 old ones had piled up. A stopped or finished job could only be
retried exactly as it was; there was no way to add a word to it.
"""

import _paths  # noqa: F401  (puts server/ on sys.path before the server imports below)
import asyncio
import contextlib
import importlib.util
import time
from pathlib import Path
from types import SimpleNamespace

import aux_engine
import tasks
from task_store import TaskStore
from tasks import TasksDeps
from tasks import TasksFeature


def write_text_file(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


async def no_workflow_events(*_args, **_kwargs):
    for event in ():
        yield event


async def accept_any_report(*_args, **_kwargs):
    return True


def build_feature(tmp_path, roster=None, persona=None):
    brain = tmp_path / 'brain'
    brain.mkdir(parents=True, exist_ok=True)
    brain_dir = str(brain)
    feature = TasksFeature(
        TasksDeps(
            brain_root=lambda _vault: brain_dir,
            atomic_write_text=write_text_file,
            execute_workflow=no_workflow_events,
            workflows_dir=lambda _name: brain / 'workflows',
            build_system_prompt=lambda _name: 'system',
            aux_model=lambda: None,
            safe_tools=['Read', 'Write'],
            state_dir=tmp_path / 'state',
            scheduler_brains=lambda: [brain_dir],
            report=accept_any_report,
            agent_roster=roster,
            agent_persona=persona,
        )
    )
    return feature, brain_dir


@contextlib.contextmanager
def open_board(tmp_path):
    """Yield (feature, brain path, the brain's root key in the store, the store); the store is
    closed again afterwards."""
    feature, brain = build_feature(tmp_path)
    store = feature.store
    try:
        yield feature, brain, feature._ensure(brain), store
    finally:
        store.close()


def add_job(store, root, title, **options):
    options.setdefault('capability', 'files')
    options.setdefault('status', 'ready')
    return store.enqueue(root, title, 'x', **options)


def settle(store, task_id, status='done', result='ok', metadata=None):
    """Take a job straight to an end state, the way a worker would leave it."""
    assert store.claim(task_id, 'w')
    if status != 'done':
        return store.block(task_id, 'w', 'transient', 'boom', result=result)
    return store.complete(task_id, 'w', result, metadata=metadata or {})


# The board ------------------------------------------------------------------


def test_history_shows_the_newest_first_and_never_hides_new_jobs(tmp_path):
    with open_board(tmp_path) as (feature, brain, root, store):
        for number in range(25):
            settle(store, add_job(store, root, f'old {number}', dedupe_title=False))
        time.sleep(0.01)
        newest_done = add_job(store, root, 'newest done')
        settle(store, newest_done)
        queued = add_job(store, root, 'fresh in queue', priority=3)

        view = feature.board_view(brain)
        history = view['operations']['history']
        assert history[0]['id'] == newest_done, [card['title'] for card in history[:3]]
        # History comes in pages of 20, yet the total still counts every finished job.
        assert len(history) == 20 and view['history_more'] is True
        assert view['counts']['done'] == 26
        assert any(card['id'] == queued for card in view['operations']['queue'])

        wider = feature.board_view(brain, history_limit=40)
        assert len(wider['operations']['history']) == 26 and wider['history_more'] is False


def test_old_finished_jobs_do_not_push_open_ones_off_the_board(tmp_path):
    with open_board(tmp_path) as (_feature, _brain, root, store):
        for number in range(8):
            settle(store, add_job(store, root, f'done {number}', priority=1, dedupe_title=False))
        latecomer = add_job(store, root, 'late low priority', priority=3)

        lists = store.board_lists(root, history_limit=3, cap=5)
        assert [card['id'] for card in lists['open']] == [latecomer]


def test_cards_are_slim_and_an_unchanged_board_says_so_briefly(tmp_path):
    with open_board(tmp_path) as (feature, brain, root, store):
        task_id = add_job(store, root, 'Long report')
        heavy_metadata = {
            'tool_calls': ['Read'] * 100,
            'acceptance': ['a'],
            'acceptance_check': 'ai',
        }
        settle(store, task_id, result='x' * 5000, metadata=heavy_metadata)

        view = feature.board_view(brain)
        card = view['operations']['history'][0]
        # A long result is trimmed on the card, and the tool trace is left out.
        assert len(card['result']) == TasksFeature.CARD_RESULT_CHARS and card['result_more'] is True
        assert 'tool_calls' not in card['metadata'] and card['metadata']['acceptance_check'] == 'ai'

        # A poll that sends the current revision gets a tiny "nothing new" reply.
        repeat_poll = feature.board_view(brain, rev=view['rev'])
        assert repeat_poll == {'schema': 2, 'unchanged': True, 'rev': view['rev']}

        add_job(store, root, 'Another')
        after_new_job = feature.board_view(brain, rev=view['rev'])
        assert not after_new_job.get('unchanged') and after_new_job['rev'] != view['rev']
        # Turning orchestration on is a change as well.
        store.set_orchestration(root, 'auto')
        assert not feature.board_view(brain, rev=after_new_job['rev']).get('unchanged')


# Follow-up notes ------------------------------------------------------------


def follow_up(feature, brain, task_id, text):
    return asyncio.run(feature.followup(task_id, text, brain=brain))


def test_a_note_on_a_done_job_requeues_it_with_the_note_and_the_last_report(tmp_path):
    with open_board(tmp_path) as (feature, brain, root, store):
        task_id = store.enqueue(root, 'Article', 'write it', capability='files', status='ready')
        settle(
            store,
            task_id,
            result='Wrote article.md with 3 paragraphs.',
            metadata={'acceptance': ['article.md exists'], 'acceptance_check': 'unverified'},
        )

        outcome = follow_up(feature, brain, task_id, 'Make paragraph 2 shorter')
        assert outcome['ok'] and outcome['status'] == 'ready', outcome

        task = store.get_task(task_id)
        metadata = task['metadata']
        assert task['attempts'] == 0 and task['block_kind'] == ''
        note = metadata['qa'][-1]
        assert note['kind'] == 'followup' and note['a'] == 'Make paragraph 2 shorter'
        assert '3 paragraphs' in note['progress']
        # The earlier verdict goes; the criteria stay for the next check.
        assert 'acceptance_check' not in metadata and metadata['acceptance'] == [
            'article.md exists'
        ]
        qa_block = TasksFeature._hoi_dap(task)
        assert all(
            part in qa_block
            for part in ('Chủ dặn thêm', 'Make paragraph 2 shorter', '3 paragraphs')
        )


def test_notes_are_refused_for_running_jobs_and_jobs_awaiting_a_reply(tmp_path):
    with open_board(tmp_path) as (feature, brain, root, store):
        running = add_job(store, root, 'Running')
        assert store.claim(running, 'w')
        assert not follow_up(feature, brain, running, 'note')['ok']
        assert store.get_task(running)['status'] == 'running'

        # A job waiting on its own question needs a reply, not a follow-up note.
        asking = add_job(store, root, 'Waiting')
        assert store.claim(asking, 'w2')
        store.ask(asking, 'w2', 'Which file?')
        outcome = follow_up(feature, brain, asking, 'note')
        assert not outcome['ok'] and store.get_task(asking)['block_kind'] == 'needs_input'
        assert not follow_up(feature, brain, asking, '   ')['ok']


def test_a_note_on_a_blocked_job_runs_it_once_more(tmp_path):
    with open_board(tmp_path) as (feature, brain, root, store):
        task_id = add_job(store, root, 'Broken', max_attempts=1)
        settle(store, task_id, status='blocked')
        assert store.get_task(task_id)['status'] == 'blocked'
        assert follow_up(feature, brain, task_id, 'Use the other folder')['ok']
        assert store.get_task(task_id)['status'] == 'ready'


# Checking a finished job a second time --------------------------------------


def run_verify(feature, brain, task_id, verdict):
    """Start a re-check whose checker answers `verdict`, then wait until it has finished."""

    async def canned_verdict(task, result):
        return verdict

    feature._check_acceptance = canned_verdict

    async def verify_then_wait():
        outcome = await feature.verify(task_id, brain=brain)
        for _ in range(50):
            if task_id not in feature._verifying:
                break
            await asyncio.sleep(0.01)
        return outcome

    return asyncio.run(verify_then_wait())


def test_a_recheck_marks_the_job_checked_or_returns_it_with_the_reason(tmp_path):
    with open_board(tmp_path) as (feature, brain, root, store):
        unverified = {'acceptance': ['file a.md has 3 sections'], 'acceptance_check': 'unverified'}

        good = add_job(store, root, 'Good')
        settle(store, good, metadata=dict(unverified))
        assert run_verify(feature, brain, good, (True, '', 'ai'))['started']
        assert store.get_task(good)['metadata']['acceptance_check'] == 'ai'
        assert store.get_task(good)['status'] == 'done'

        bad = add_job(store, root, 'Bad')
        settle(store, bad, metadata=dict(unverified))
        run_verify(feature, brain, bad, (False, 'Only 2 sections in a.md', 'ai'))
        task = store.get_task(bad)
        # A failed re-check is no question. The owner asked for the check, so the job waits on
        # their decision (fix and run again, or accept) and no empty reply box is shown.
        assert task['status'] == 'blocked' and task['block_kind'] == 'acceptance_failed'
        assert 'Only 2 sections' in task['block_reason'] and (
            task['metadata']['acceptance_check'] == 'failed'
        )
        assert TasksFeature._cau_hoi_dang_cho(task) == ''
        resolved, error = store.resolve_acceptance(bad, 'fix')
        assert resolved and resolved['status'] == 'ready', error


def test_a_check_interrupted_by_a_restart_can_be_run_again(tmp_path):
    # A 'checking' mark left over from a restart must not lock the job out of a fresh check.
    with open_board(tmp_path) as (feature, brain, root, store):
        task_id = add_job(store, root, 'Stuck')
        settle(store, task_id, metadata={'acceptance': ['a'], 'acceptance_check': 'checking'})
        assert run_verify(feature, brain, task_id, (True, '', 'ai'))['started']
        assert store.get_task(task_id)['metadata']['acceptance_check'] == 'ai'


def test_a_recheck_needs_a_finished_job_that_has_criteria(tmp_path):
    with open_board(tmp_path) as (feature, brain, root, store):

        def recheck(task_id):
            return asyncio.run(feature.verify(task_id, brain=brain))

        still_queued = add_job(store, root, 'Queued')
        assert not recheck(still_queued)['ok']
        without_criteria = add_job(store, root, 'No criteria')
        settle(store, without_criteria)
        assert not recheck(without_criteria)['ok']


# Hints for jobs asked for again and again -----------------------------------


def test_a_job_asked_for_three_times_turns_into_a_hint_until_dismissed(tmp_path):
    with open_board(tmp_path) as (feature, brain, root, store):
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
        # Jobs queued by an agent are not the owner repeating a request and must not count.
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


def test_two_lookalike_jobs_make_no_hint(tmp_path):
    with open_board(tmp_path) as (feature, brain, root, store):
        titles = (
            'Viết bài Facebook về nước mắm',
            'Viết bài Facebook về nước mắm 2',
            'Dọn thư mục ảnh',
        )
        for title in titles:
            store.enqueue(root, title, 'x', status='ready', created_by='user', dedupe_title=False)
        assert feature.board_view(brain)['hints'] == []


# Routing to an assistant, and light runs ------------------------------------

ROSTER = [{'slug': 'viet-email', 'name': 'Viết email', 'role': 'Viết email bán hàng', 'key': 'k1'}]
ROUTED_AGENT = {'slug': 'viet-email', 'name': 'Viết email', 'key': 'k1'}


class CannedSpecCli:
    """A specifier CLI whose answer to any prompt is the same JSON text."""

    def __init__(self, reply_text):
        self.reply_text = reply_text

    def is_available(self):
        return True

    async def query(self, _prompt):
        yield {'type': 'final', 'content': self.reply_text}


def run_specifier(tmp_path, monkeypatch, reply_text, roster):
    """Run the specifier once; return the spec it produced and the prompt it was handed."""
    prompts = []
    feature, brain = build_feature(tmp_path, roster=lambda root: roster)
    monkeypatch.setattr(aux_engine, 'read_spec', lambda *a, **k: {'provider': 'anthropic-cli'})
    feature._base_cli = lambda task, *a, **k: CannedSpecCli(reply_text)
    real_query = feature._query

    async def record_prompt(cli, prompt):
        prompts.append(prompt)
        return await real_query(cli, prompt)

    feature._query = record_prompt
    task = {
        'id': 't1',
        'brain_root': feature._ensure(brain),
        'title': 'Viết email chào hàng',
        'intent': 'viết email',
        'idempotency_key': '',
    }
    spec, _error = asyncio.run(feature._specify(task))
    feature.store.close()
    return spec, prompts[-1] if prompts else ''


def spec_json(capability='files', effort=None, agent=None):
    pairs = [
        ('intent', '"x"'),
        ('capability', f'"{capability}"'),
        ('execution_mode', '"auto"'),
        ('acceptance', '[]'),
    ]
    if effort:
        pairs.append(('effort', f'"{effort}"'))
    if agent:
        pairs.append(('agent', f'"{agent}"'))
    return '{' + ','.join(f'"{name}":{value}' for name, value in pairs) + '}'


def test_the_specifier_routes_only_to_assistants_on_the_roster(tmp_path, monkeypatch):
    reply = spec_json(effort='normal', agent='viet-email')
    spec, prompt = run_specifier(tmp_path, monkeypatch, reply, ROSTER)
    assert spec['agent'] == ROUTED_AGENT
    assert 'viet-email: Viết email (Viết email bán hàng)' in prompt

    # An assistant missing from the roster is dropped, never made up.
    spec, _ = run_specifier(tmp_path / 'b', monkeypatch, spec_json(agent='made-up'), ROSTER)
    assert spec['agent'] is None


def test_light_effort_is_kept_only_for_jobs_inside_the_brain(tmp_path, monkeypatch):
    def effort_for(subdir, capability):
        reply = spec_json(capability=capability, effort='light')
        return run_specifier(tmp_path / subdir, monkeypatch, reply, [])[0]['effort']

    assert effort_for('', 'files') == 'light'
    # Work that reaches outside or touches code always runs at full effort.
    assert effort_for('b', 'external-write') == 'normal'
    assert effort_for('c', 'code') == 'normal'


LIGHTENED = {'high': 'low', 'medium': 'low', 'low': 'low', 'off': 'off', None: None}


def test_lighten_never_raises_the_effort():
    for before, after in LIGHTENED.items():
        cli = SimpleNamespace() if before is None else SimpleNamespace(effort=before)
        TasksFeature._lighten(cli)
        assert getattr(cli, 'effort', None) == after, (before, getattr(cli, 'effort', None))


def test_a_routed_job_runs_with_that_assistants_persona(tmp_path):
    persona_lookups = []

    def load_persona(root, slug, key):
        persona_lookups.append((slug, key))
        return '# VAI'

    feature, brain = build_feature(tmp_path, persona=load_persona)
    root = feature._ensure(brain)
    routed = {'brain_root': root, 'idempotency_key': '', 'metadata': {'agent': ROUTED_AGENT}}
    assert feature._persona(routed, root) == '# VAI' and persona_lookups == [('viet-email', 'k1')]
    assert feature._persona({'brain_root': root, 'metadata': {}}, root) == ''
    feature.store.close()


def test_a_finished_run_stores_how_long_it_took(tmp_path):
    feature, brain = build_feature(tmp_path)
    root = feature._ensure(brain)

    async def brief_worker(task):
        await asyncio.sleep(0.01)
        return 'Done.', '', False, {}

    feature._execute = brief_worker

    async def run_a_single_job():
        task_id = feature.store.enqueue(root, 'Quick', 'x', capability='files', status='ready')
        assert await feature._claim_and_spawn(task_id)
        await feature._workers[task_id]
        return feature.store.get_task(task_id)

    task = asyncio.run(run_a_single_job())
    assert task['status'] == 'done' and task['metadata']['run_seconds'] == 0
    assert TasksFeature._card(task)['metadata']['run_seconds'] == 0
    feature.store.close()


# "Naota needs you" versus "Naota is on it" ----------------------------------
# Owners without a technical background were alarmed by a "Needs you" label on stopped jobs they
# could not fix and did not have to; now only real decisions ask for the owner.

STOP_REASONS = ('question', 'permission', 'review', 'technical', 'limit')


def board_with_stopped_jobs(tmp_path):
    feature, brain = build_feature(tmp_path)
    store = feature.store
    root = feature._ensure(brain)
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


def test_only_jobs_the_owner_alone_can_unblock_ask_for_them(tmp_path):
    feature, brain, _root, _ids = board_with_stopped_jobs(tmp_path)
    operations = feature.board_view(brain)['operations']
    asking_titles = {card['title'] for card in operations['attention']}
    handled = {card['title']: card for card in operations['handled']}

    assert asking_titles == {'question', 'permission', 'review'}, asking_titles
    assert set(handled) == {'technical', 'limit'}, set(handled)
    # Handled cards show a calm line; the raw error stays in block_reason.
    technical_line = handled['technical']['calm']
    assert 'không cần làm gì' in technical_line and 'ConnectionResetError' not in technical_line
    assert handled['limit']['calm'].startswith('Gói Claude hết lượt')
    assert all(card['waits_for_owner'] for card in operations['attention'])
    assert 'ConnectionResetError' in handled['technical']['block_reason']
    feature.store.close()


def test_clearing_one_area_leaves_the_other_alone(tmp_path):
    feature, brain, root, _ids = board_with_stopped_jobs(tmp_path)
    assert feature.store.archive_attention(root, owner=False) == 2
    operations = feature.board_view(brain)['operations']
    assert operations['handled'] == [] and len(operations['attention']) == 3
    assert feature.store.archive_attention(root, owner=True) == 3
    assert feature.board_view(brain)['operations']['attention'] == []
    feature.store.close()


def blocked_job(brain, job_id, title, kind, reason):
    return {
        'status': 'blocked',
        'chat_id': 'web:a',
        'brain_root': brain,
        'id': job_id,
        'title': title,
        'block_kind': kind,
        'block_reason': reason,
    }


def test_a_technical_pause_is_reported_quietly_and_asks_for_nothing(tmp_path):
    feature, brain = build_feature(tmp_path)
    sent = []

    async def keep_report(chat_id, text, quiet=False, **kw):
        sent.append({'text': text, 'quiet': quiet})
        return True

    feature.deps.report = keep_report
    # A short batching window keeps the test from waiting several seconds.
    tasks.BAO_GOM_GIAY = 0.05

    async def report_both():
        await feature._report(
            blocked_job(
                brain, 'a', 'Sync sheet', 'transient', 'HTTP 502 from sheets.googleapis.com'
            )
        )
        await feature._report(
            blocked_job(brain, 'b', 'Post the article', 'capability', 'needs to post for real')
        )
        await asyncio.sleep(0.3)

    asyncio.run(report_both())
    technical = [message for message in sent if 'Sync sheet' in message['text']]
    permission = [message for message in sent if 'Post the article' in message['text']]
    assert len(technical) == 1 and len(permission) == 1, sent

    technical_text = technical[0]['text']
    assert technical[0]['quiet'] is True and 'không cần làm gì' in technical_text
    assert '⚠' not in technical_text and 'cần bạn xem' not in technical_text
    # The reassurance comes before the raw error.
    assert technical_text.index('không cần làm gì') < technical_text.index('HTTP 502')
    assert permission[0]['quiet'] is False and 'cho phép' in permission[0]['text']
    feature.store.close()


def test_an_existing_store_keeps_working(tmp_path):
    """Opening a store that already exists adds the hint table and leaves the rest as it was."""
    db_path = tmp_path / 'q.sqlite3'
    TaskStore(db_path).close()
    store = TaskStore(db_path)
    root = str(tmp_path / 'b')
    try:
        # Dismissing one hint twice does no harm.
        store.dismiss_hint(root, 'a b')
        store.dismiss_hint(root, 'a b')
        assert store.repeat_hints(root) == []
    finally:
        store.close()


if __name__ == '__main__':
    import sys

    if importlib.util.find_spec('pytest') is None:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    import pytest

    sys.exit(pytest.main([__file__, '-q']))
