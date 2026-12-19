"""An assistant's own Auto runs show in its Jobs tab (Partners page).

    python tests/python/test_agent_jobs_auto_runs.py

Owner report, 16/11/2026: the Auto block of an assistant read "Hôm nay đã tự làm 1 lần" while
its Jobs tab read "Chưa có công việc nào". That number counts rows of the shared call ledger,
i.e. runs the assistant started on its own (looking around, reviewing a reaction, reviewing
itself, weighing a message to the owner). The tab only read goals, team jobs, chat jobs and
workflow runs, so such a run had nowhere to show up. Now every counted run is one card under the
Auto source, built from the very ledger rows the number counts, together with how the run ended.

A real temporary store, the real ledger and the same event rows the pulse host writes. No model.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import os
import re
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-autoruns-')
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
TEMP = Path(tempfile.mkdtemp(prefix='naota-autoruns-w-'))

import agent_budget as AB  # noqa: E402
import agent_jobs  # noqa: E402
import agent_ledger as ALG  # noqa: E402
import agent_pulse as AP  # noqa: E402
import resonance_store as RS  # noqa: E402

DAY = 86400
AGENT_KEY = 'ag_runs'
AGENT_SLUG = 'minh'
BRAIN = '/brains/shop'
PRIVATE_CHAT = f'dm:{AGENT_KEY}'
OWNER = RS.Principal('owner', 'owner', BRAIN)
_today = time.localtime()
NOON = time.mktime((_today.tm_year, _today.tm_mon, _today.tm_mday, 12, 0, 0, 0, 0, -1))

store = RS.GoalStore(TEMP / 'resonance.sqlite3')
ledger = ALG.CallLedger(store)
rows_written = [0]
failed_labels = []


def check(label, passed, detail=''):
    tail = f'  {str(detail)[:500]}' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failed_labels.append(label)


def spend(purpose, at=NOON, ctx=PRIVATE_CHAT, key=AGENT_KEY, status='ok', ref=None):
    """Write one ledger row the way a run reserves, marks and settles it. Status "running" leaves
    the row open after the engine mark; "reserved" stops right after the reservation."""
    rows_written[0] += 1
    call_id = ledger.reserve(
        purpose=purpose,
        reason_ref=ref or f't:{rows_written[0]}',
        agent_key=key,
        context_ref=ctx,
        obligation=False,
        now=at,
    )
    assert (
        call_id is not None
    ), 'the shared daily ceiling refused the row: spread test rows over more days'
    if status == 'refunded':
        ledger.refund(call_id, now=at)
        return call_id
    if status == 'reserved':
        return call_id
    ledger.mark_engine(call_id, now=at)
    if status != 'running':
        ledger.settle(call_id, status, now=at + 30)
    return call_id


def event(kind, ctx=PRIVATE_CHAT, at=NOON, key=AGENT_KEY, target=None, **fields):
    AP.record_event(target or store, key, ctx, kind, at=at, **fields)


def scan(result, at=NOON, ctx=PRIVATE_CHAT, extra=()):
    """A finished look-around: its ledger row, then the events that `agent_pulse_host._run_scan`
    and `_act_core` record for it."""
    call_id = spend('scan', at=at, ctx=ctx)
    for kind, reason, payload in extra:
        event(kind, ctx=ctx, at=at, reason=reason, payload=payload)
    event(
        'scan',
        ctx=ctx,
        at=at,
        source='opportunities',
        reason=result.get('action', 'none'),
        payload={'call_id': call_id, 'result': result, 'opportunities': []},
    )
    return call_id


def collect(**options):
    return agent_jobs.collect(AGENT_KEY, AGENT_SLUG, BRAIN, goals=store, principal=OWNER, **options)


def by_id(listing):
    return {job['id']: job for job in listing['jobs']}


def card(jobs, call_id):
    return jobs.get(f'run:{call_id}') or {}


def outcome_code(job):
    return (job.get('outcome') or {}).get('code')


def owner_case():
    """The owner's report: one self-run today, the number says 1, so the tab must not be empty."""
    call_id = scan({'action': 'none', 'reason': 'nothing new'}, at=NOON)
    used = AB.usage(store, AGENT_KEY, NOON)['used']
    listing = collect()
    check('the number in the Auto block counts the run', used == 1, used)
    check(
        'the Jobs tab lists the same run under Auto',
        listing['source_counts'].get('auto') == 1 and len(listing['jobs']) == 1,
        listing['source_counts'],
    )
    job = (listing['jobs'] or [{}])[0]
    check(
        'a finished run: Done, kind auto_run, id from the ledger row',
        job.get('id') == f'run:{call_id}'
        and (job.get('bucket'), job.get('kind'), job.get('source')) == ('done', 'auto_run', 'auto'),
        job,
    )
    check(
        'looked around, found nothing: says so by code, no fake result text',
        job.get('title_code') == 'scan' and outcome_code(job) == 'none' and job.get('result') == '',
        job,
    )
    check(
        'time of the card is when the run ended',
        job.get('updated_at') == NOON + 30,
        job.get('updated_at'),
    )
    check(
        'no cancel, resume or priority buttons that cannot work',
        job.get('cancel') is None and job.get('priority') is None and not job.get('resume'),
        job,
    )
    return call_id


def endings():
    """What each run ended in. Returns the id of the run that did real work and reported it."""
    did_work = scan(
        {'action': 'say', 'verdict': 'acted', 'message_id': 11, 'decision_id': None},
        at=NOON + 100,
        extra=[
            (
                'said',
                'followup:3',
                {
                    'message_id': 11,
                    'decision_id': None,
                    'kind': 'report',
                    'did': ['Gửi báo giá cho anh Nam', 'Cập nhật bảng tồn kho'],
                },
            )
        ],
    )
    only_said = scan(
        {'action': 'say', 'verdict': 'speak', 'message_id': 12, 'decision_id': 5},
        at=NOON + 200,
        extra=[('said', 'mail:9', {'message_id': 12, 'decision_id': 5})],
    )
    held_back = scan(
        {'action': 'say', 'verdict': 'silent', 'reason': 'below_threshold', 'decision_id': 6},
        at=NOON + 300,
    )
    proposal_title = 'Trả lời khách hỏi giá sỉ'
    proposed = scan(
        {
            'action': 'propose',
            'ref': 'msg:13',
            'proposal_id': 1,
            'source_ref': 'mail:10',
            'downgraded': '',
        },
        at=NOON + 400,
        extra=[
            (
                'propose',
                'mail:10',
                {'ref': 'msg:13', 'proposal_id': 1, 'title': proposal_title, 'downgraded': ''},
            )
        ],
    )
    queued_title = 'Soạn báo cáo tuần'
    queued = scan(
        {'action': 'enqueue', 'task_id': 't9', 'source_ref': 'mail:11'},
        at=NOON + 500,
        extra=[('enqueue', 'mail:11', {'task_id': 't9', 'title': queued_title})],
    )
    side_work = scan(
        {
            'action': 'none',
            'reason': '',
            'acted': {'action': 'say', 'verdict': 'acted', 'message_id': 14},
        },
        at=NOON + 600,
        extra=[
            (
                'said',
                'pulse:x',
                {'message_id': 14, 'decision_id': None, 'did': ['Dọn thư rác trong hộp thư']},
            )
        ],
    )
    jobs = by_id(collect())
    job = card(jobs, did_work)
    check(
        'did real work and reported it: the work itself is the result',
        outcome_code(job) == 'did'
        and 'Gửi báo giá cho anh Nam' in job.get('result', '')
        and 'Cập nhật bảng tồn kho' in job.get('result', ''),
        job,
    )
    job = card(jobs, only_said)
    check(
        'only sent the owner a message',
        outcome_code(job) == 'said' and job.get('result') == '',
        job,
    )
    job = card(jobs, held_back)
    check('drafted a message, decided it was not worth sending', outcome_code(job) == 'held', job)
    job = card(jobs, proposed)
    check(
        "proposed a job: the proposal's title is the result",
        outcome_code(job) == 'proposed' and job.get('result') == proposal_title,
        job,
    )
    job = card(jobs, queued)
    check(
        'queued a job: its title is the result',
        outcome_code(job) == 'enqueued' and job.get('result') == queued_title,
        job,
    )
    job = card(jobs, side_work)
    check(
        'did work without meaning to message: still shown as work done',
        outcome_code(job) == 'did' and job.get('result') == 'Dọn thư rác trong hộp thư',
        job,
    )
    return did_work


def self_review_run(at, applied):
    call_id = spend('review', at=at, ctx='*')
    event(
        'self_review',
        ctx='*',
        at=at,
        source='learn',
        reason=f'applied:{applied}',
        payload={'call_id': call_id, 'applied': applied, 'results': [], 'proposals': []},
    )
    return call_id


def other_counted_kinds():
    """Review, reaction review and private-chat judging. Returns the changing self-review id."""
    changed = self_review_run(NOON + 700, 2)
    unchanged = self_review_run(NOON + 710, 0)
    reaction = spend('reaction_review', at=NOON + 720)
    weighing = spend('judge_batch', at=NOON + 730)
    jobs = by_id(collect())
    job = card(jobs, changed)
    check(
        'self-review that changed something: says how many',
        job.get('title_code') == 'review' and job.get('outcome') == {'code': 'reviewed', 'n': 2},
        job,
    )
    check(
        'self-review that changed nothing',
        card(jobs, unchanged).get('outcome') == {'code': 'reviewed', 'n': 0},
    )
    check(
        'reviewing a reaction has its own title',
        card(jobs, reaction).get('title_code') == 'reaction_review',
    )
    check(
        'weighing a message in the private chat has its own title',
        card(jobs, weighing).get('title_code') == 'judge',
    )
    check(
        'a run with no recorded ending has no outcome, not a guessed one',
        card(jobs, weighing).get('outcome') is None,
    )
    return changed


def counted_exactly():
    """Exactly what the number counts, nothing more."""
    spend('scan', at=NOON + 800, status='refunded')  # the model was never reached
    spend('judge_batch', at=NOON + 810, ctx='team:t1')  # team batch judging: the team's quota
    spend('reply', at=NOON + 820, ctx='team:t1')  # an obligation, not a self-run
    spend('scan', at=NOON + 830, key='ag_other', ctx='dm:ag_other')  # a different assistant
    broken = spend('scan', at=NOON + 840, status='error')
    event('scan_error', at=NOON + 840, reason='TimeoutError', payload={'call_id': broken})
    running = spend('scan', at=NOON + 850, status='running')
    reserved = spend('scan', at=NOON + 860, status='reserved')
    listing = collect(limit=100)
    jobs = by_id(listing)
    used = AB.usage(store, AGENT_KEY, NOON + 900)['used']
    run_cards = [job for job in listing['jobs'] if job['kind'] == 'auto_run']
    check(
        'as many cards as the number says',
        len(run_cards) == used and used == 14,
        (len(run_cards), used),
    )
    job = card(jobs, broken)
    check(
        'a run that broke: Done, marked failed, with the cause',
        job.get('bucket') == 'done'
        and job.get('failed') is True
        and job.get('reason') == 'TimeoutError',
        job,
    )
    check(
        'a run still going: In progress',
        card(jobs, running).get('bucket') == 'running'
        and card(jobs, reserved).get('bucket') == 'running',
        jobs.get(f'run:{running}'),
    )
    order = [job['id'] for job in listing['jobs']]
    check(
        'In progress first, then newest finished first',
        order[:3] == [f'run:{reserved}', f'run:{running}', f'run:{broken}'],
        order[:4],
    )
    counts = listing['counts']
    check('counts by bucket', counts['running'] == 2 and counts['done'] == 12, counts)


def yesterday_and_open_targets(first_run, did_work, review_run):
    # The tab is a record, so yesterday's runs stay listed while the number restarts every day.
    old_run = scan({'action': 'none'}, at=NOON - DAY)
    check('a run from yesterday is still listed', f'run:{old_run}' in by_id(collect(limit=100)))
    check("and is not in today's number", AB.usage(store, AGENT_KEY, NOON + 900)['used'] == 14)

    # Where the Open button leads.
    without_principal = agent_jobs.collect(AGENT_KEY, AGENT_SLUG, BRAIN, goals=store, limit=100)
    check(
        'private chat run with no chat session yet: no Open button',
        card(by_id(without_principal), first_run).get('open') is None,
    )
    team_run = scan({'action': 'none'}, at=NOON + 870, ctx='team:t7')
    target = card(by_id(collect(limit=100)), team_run).get('open')
    check(
        'team run: Open goes to the team',
        target == {'kind': 'team', 'team_id': 't7', 'task_id': ''},
        target,
    )
    target = card(by_id(collect(limit=100, sessions=AssistantChats())), did_work).get('open')
    check(
        "private chat run: Open goes to the assistant's chat",
        target == {'kind': 'chat', 'session_id': 's_minh'},
        target,
    )
    check(
        'self-review has nothing to open',
        card(by_id(collect(limit=100, sessions=AssistantChats())), review_run).get('open') is None,
    )


class AssistantChats:
    """Session store stand-in with exactly one chat, on the assistant's own channel."""

    def list_sessions(self, **filters):
        if filters.get('channel') != f'agent:{AGENT_SLUG}':
            return []
        return [{'id': 's_minh', 'title': 'Minh', 'msg_count': 3}]


def paging():
    """Finished runs are read by window, like the other sources."""
    for index in range(45):
        spend('scan', at=NOON - (2 + index) * DAY)  # one per day: the shared ceiling is daily
    first_page = collect(limit=30)
    check(
        'more finished runs than the page: says there are more',
        first_page['counts_partial']['done'] is True and first_page['next'] == '30',
        (first_page['counts_partial'], first_page['next']),
    )
    seen = {job['id'] for job in first_page['jobs']}
    cursor = first_page['next']
    pages_read = 0
    while cursor and pages_read < 10:
        page = collect(limit=30, cursor=cursor)
        seen.update(job['id'] for job in page['jobs'])
        cursor = page['next']
        pages_read += 1
    check(
        'every run is reachable page by page',
        sum(1 for job_id in seen if job_id.startswith('run:')) == 16 + 45,
        len(seen),
    )


def marks_avatar_and_verify(first_run, did_work):
    # Done and archive treat a run like any finished job.
    marked = collect(
        limit=100,
        marks={
            f'run:{first_run}': {'state': 'archived', 'at': 5},
            f'run:{did_work}': {'state': 'deleted', 'at': 6},
        },
    )
    archived = [entry['id'] for entry in marked['archived']]
    check(
        'archived run moves to the archive, deleted run is gone',
        archived == [f'run:{first_run}']
        and f'run:{did_work}' not in by_id(marked)
        and f'run:{first_run}' not in by_id(marked),
        archived,
    )

    # The avatar dot: a run in progress counts as working, a finished look-around is not "a job
    # just finished", and a broken one does not turn the avatar red.
    dot = agent_jobs.active_counts(
        {AGENT_SLUG: AGENT_KEY}, BRAIN, goals=store, principal=OWNER, now=NOON + 900
    ).get(AGENT_SLUG, {})
    check(
        'avatar counts: only the runs still going',
        dot.get('running') == 2 and not dot.get('done') and not dot.get('failed'),
        dot,
    )

    # Another assistant cannot be asked to verify a self-run.
    targets = agent_jobs.verify_targets(
        {AGENT_SLUG: AGENT_KEY, 'lan': 'ag_lan'}, 'lan', BRAIN, goals=store, principal=OWNER
    )
    check(
        'verify targets: no self-runs',
        not any(str(item['id']).startswith('run:') for item in targets),
        targets[:3],
    )


def missing_store_or_key():
    """Without a store, or for an assistant that has no key yet, the source is empty, not broken."""
    bare = agent_jobs.collect(AGENT_KEY, AGENT_SLUG, BRAIN)
    check(
        'no store: empty, no error from the Auto source',
        bare['source_counts'].get('auto') == 0
        and not any(error['source'] == 'auto' for error in bare['errors']),
        bare['errors'],
    )
    keyless = agent_jobs.collect('', AGENT_SLUG, BRAIN, goals=store, principal=OWNER)
    check(
        'no key: no runs',
        not any(job['kind'] == 'auto_run' for job in keyless['jobs']),
        keyless['jobs'][:2],
    )


def single_definition_in_source():
    """One meaning of "a self-run": the tab reads rows through agent_budget, which counts them."""
    jobs_source = (SERVER / 'agent_jobs.py').read_text(encoding='utf-8')
    check(
        'the tab asks agent_budget for the runs',
        'agent_budget' in jobs_source and 'runs(' in jobs_source,
    )
    pulse_source = (SERVER / 'agent_pulse_host.py').read_text(encoding='utf-8')
    check(
        'the pulse host still writes the call id and result on the scan event',
        "source='bounded' if bounded else 'opportunities'" in pulse_source
        and re.search(r"'call_id': cid,\s*'result': result,", pulse_source) is not None,
    )


single_run = owner_case()
reported_run = endings()
changing_review = other_counted_kinds()
counted_exactly()
yesterday_and_open_targets(single_run, reported_run, changing_review)
paging()
marks_avatar_and_verify(single_run, reported_run)
missing_store_or_key()
single_definition_in_source()

# Both screens of the owner's report through the real routes: the number in the Auto block
# (GET /agents/{slug}/pulse) and the Jobs tab (GET /agents/{slug}/jobs) must agree.
HOST_BRAIN = (TEMP / 'brain-main').resolve()
(HOST_BRAIN / 'agents').mkdir(parents=True)
(HOST_BRAIN / 'agents' / 'viet.md').write_text(
    '---\nname: Viết\nrole: Viết bài\n---\nBạn là Viết.\n', encoding='utf-8'
)
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


def refuse_engine(*args, **kwargs):
    raise AssertionError('a test must not build a real engine')


main._pulse_engine_for = refuse_engine
main._team_engine_for = refuse_engine
main._resonance_engine = refuse_engine
client = TestClient(main.app, base_url='http://127.0.0.1:8080')
host_query = {'brain': str(HOST_BRAIN)}


def jobs_tab(**filters):
    return client.get('/agents/viet/jobs', params={**host_query, **filters}).json()


def record_reported_run(host_store, key):
    """One finished look-around in Viet's private chat that did and reported one piece of work,
    written the way the pulse host writes it. Returns its ledger row id."""
    started = time.time()
    chat = f'dm:{key}'
    host_ledger = ALG.CallLedger(host_store)
    call_id = host_ledger.reserve(
        purpose='scan',
        reason_ref=f'pulse:{key}:{chat}:1',
        agent_key=key,
        context_ref=chat,
        obligation=False,
        now=started,
    )
    host_ledger.mark_engine(call_id, now=started)
    event(
        'said',
        ctx=chat,
        at=started,
        key=key,
        target=host_store,
        reason='mail:1',
        payload={'message_id': 3, 'decision_id': None, 'did': ['Trả lời thư của chị Hà']},
    )
    host_ledger.settle(call_id, 'ok', now=started + 5)
    event(
        'scan',
        ctx=chat,
        at=started,
        key=key,
        target=host_store,
        source='opportunities',
        reason='say',
        payload={
            'call_id': call_id,
            'result': {'action': 'say', 'verdict': 'acted', 'message_id': 3},
            'opportunities': ['mail:1'],
        },
    )
    return call_id


toggled = client.post(
    '/resonance/agents/toggle', params=host_query, json={'slug': 'viet', 'enabled': True}
)
viet_key = toggled.json()['agent']['agent_key']
empty_tab = jobs_tab()
check(
    'route: Auto on, nothing run yet: an empty tab is right',
    empty_tab['ok'] and empty_tab['jobs'] == [],
    empty_tab.get('jobs'),
)
viet_run = record_reported_run(main._resonance_store(), viet_key)
pulse = client.get('/agents/viet/pulse', params=host_query).json()
used_today = pulse['parts']['lessons']['budget']['used']
tab = jobs_tab()
run_cards = [job for job in tab['jobs'] if job['kind'] == 'auto_run']
check(
    'route: the Auto block says 1 and the Jobs tab shows that 1 run',
    used_today == 1 and len(run_cards) == 1 and tab['source_counts']['auto'] == 1,
    (used_today, tab.get('source_counts')),
)
check(
    'route: the card carries the work the assistant did',
    run_cards
    and run_cards[0]['outcome'] == {'code': 'did'}
    and run_cards[0]['result'] == 'Trả lời thư của chị Hà'
    and run_cards[0]['bucket'] == 'done',
    run_cards[:1],
)
filtered = jobs_tab(source='auto', bucket='done')
check(
    'route: source and state filters keep it',
    [job['id'] for job in filtered['jobs']] == [f'run:{viet_run}'],
    filtered.get('jobs'),
)
avatar_counts = client.get('/agents/jobs/counts', params=host_query).json()
check(
    "route: a finished self-run puts no dot on the assistant's avatar",
    'viet' not in avatar_counts.get('counts', {}),
    avatar_counts,
)
archive_press = client.post(
    '/jobs/marks',
    json={'brain': str(HOST_BRAIN), 'ids': [f'run:{viet_run}'], 'state': 'archived'},
)
after_press = jobs_tab()
check(
    'route: pressing Done files the run in the archive',
    archive_press.status_code == 200
    and after_press['jobs'] == []
    and [entry['id'] for entry in after_press.get('archived', [])] == [f'run:{viet_run}'],
    (archive_press.status_code, after_press.get('archived')),
)

print()
if failed_labels:
    print(f'{len(failed_labels)} FAILED: {failed_labels}')
    raise SystemExit(1)
print('all ok')
