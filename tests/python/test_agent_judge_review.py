"""T3 part L: self-review that applies its own changes and rolls them back on its own (design 6.4
and 8.3; GOAL 8.2, 8.4, 12 cases 17 and 26).

    python tests/run.py agent_judge_review -v

Real stores (a temp resonance.sqlite3 with P's real pulse and observation-window tables), a FAKE
clock, a FAKE engine and a FAKE judge (plugged in through the `JudgeAdapter` interface, no model):
- it only triggers on ≥ 6 new labels or ≥ 5 new signals AFTER `resumed_at` (and after the
  previous review), at least 24 hours since the last one; sources a reaction review already used
  are not counted again (no second learning loop);
- a closed list, at most 3 changes, each citing evidence that was shown; anything outside the
  list only becomes a proposal;
- applying records before/after and opens an observation window; it reverts itself when the
  judge error rate rises by more than 0.15 (≥ 6 labels) or the estimate drops by more than 0.3
  (confidence ≥ 0.5); after 14 quiet days the change is kept; a change reverted within the last
  14 days is not repeated;
- it never overrides a setting the owner holds (when applying or reverting); learning grants no
  permission and never raises a ceiling.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import re
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-selfrev-')
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
TEMP = Path(tempfile.mkdtemp(prefix='naota-selfrev-w-'))

import agent_budget as AB  # noqa: E402
import agent_ledger as ALG  # noqa: E402
import agent_lessons as ALS  # noqa: E402
import agent_pulse as AP  # noqa: E402
import agent_review as AR  # noqa: E402
import resonance_store as RS  # noqa: E402

DAY = 86400.0
EPOCH = 2_000_000_000.0
OFFSET_CLAMP = 0.25

failed_labels = []


def check(label, passed, detail=''):
    shown = f'  {str(detail)[:500]}' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + shown)
    if not passed:
        failed_labels.append(label)


class ManualClock:
    """Callable clock whose time only moves when the test moves `now`."""

    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class StubJudge:
    """Fake judge with the JudgeAdapter methods. With `log_policy` it mimics J's `policy_change`
    hook, which records the observation window in P."""

    def __init__(self, store, clock, log_policy=False):
        self.store = store
        self.clock = clock
        self.log_policy = log_policy
        self.eagerness = 'medium'
        self.eagerness_owner = ''
        self.offsets = {}
        self.owner_offsets = set()
        self.decisions = []
        self.history = []

    def label(self, context_ref, verdict, label, at):
        number = len(self.decisions) + 1
        self.decisions.append(
            {
                'id': number,
                'context_ref': context_ref,
                'verdict': verdict,
                'label': label,
                'label_at': float(at),
                'excerpt': f'tin {number}',
                'reason': '',
            }
        )
        return f'decision:{number}'

    def label_many(self, context_ref, verdict, label, times):
        return [self.label(context_ref, verdict, label, at) for at in times]

    async def proactive(self, **kwargs):
        return {'verdict': 'silent', 'decision_id': None}

    def profile(self, key):
        return {
            'eagerness': self.eagerness,
            'eagerness_source': self.eagerness_owner,
            'offsets': dict(self.offsets),
        }

    def set_offset(self, key, context_ref, value, source):
        previous = self.offsets.get(context_ref, 0.0)
        clamped = min(OFFSET_CLAMP, max(-OFFSET_CLAMP, float(value)))
        self.offsets[context_ref] = clamped
        self.history.append(('offset', context_ref, value, source))
        if self.log_policy:
            change = {'kind': 'offset_set', 'before': previous, 'after': clamped, 'source': source}
            AP.apply_policy_change(self.store, key, context_ref, change, at=self.clock())
        return {'before': previous, 'after': clamped}

    def set_eagerness(self, key, value, source):
        self.history.append(('eagerness', value, source))
        self.eagerness = value
        if source == 'owner':
            self.eagerness_owner = 'owner'
        return {'eagerness': value}

    def labeled(self, key, since):
        cutoff = float(since)
        return [dict(d) for d in self.decisions if d['label_at'] > cutoff]

    def owner_held(self, key, kind, context_ref):
        if kind == 'eagerness_set':
            return self.eagerness_owner == 'owner'
        return context_ref in self.owner_offsets


class StubEngine:
    """Review engine double. Each call snapshots the ledger rows of its own turn, so the test can
    see that the slot was reserved before the engine ran. `text` may be a string or a function
    of the request."""

    def __init__(self, store):
        self.store = store
        self.text = '{"changes": []}'
        self.calls = []

    def engine_for(self, key, context_ref, purpose):
        async def run_turn(request):
            await request['engine_started']()
            query = 'SELECT purpose, status, obligation FROM agent_calls WHERE reason_ref=?'
            with closing(self.store._conn()) as conn:
                rows = conn.execute(query, (request['turn_id'],))
                request['ledger_seen'] = [dict(row) for row in rows]
            self.calls.append(request)
            reply = self.text(request) if callable(self.text) else self.text
            return {'text': reply, 'tokens_in': 1, 'tokens_out': 2}

        run_turn.marks_engine = True
        return 'fake', 'fake', run_turn


def always_allowed(key, purpose, at=None, reason_ref=None):
    return (True, '')


@dataclass(eq=False)
class Bench:
    store: object
    owner: object
    key: str
    clock: ManualClock
    judge: StubJudge
    engine: StubEngine
    host: object
    busy: set

    def due(self):
        return self.host.due(self.store, self.key, self.clock())[:2]

    def review(self):
        return asyncio.run(self.host.maybe_self_review(self.key))

    def review_row(self, change_id):
        return [r for r in review_rows(self.store, self.key) if r['id'] == change_id][0]


benches_built = [0]


def new_bench(log_policy=False, budget=None):
    benches_built[0] += 1
    home = TEMP / f'{benches_built[0]:02d}'
    home.mkdir()
    store = RS.GoalStore(home / 'resonance.sqlite3')
    owner = RS.Principal('owner', 'owner', str(home))
    key = store.agent_set_enabled(owner, 'viet', True)['agent_key']
    # Move the "switched back on" mark onto the fake clock.
    with store._Tx(store) as conn:
        conn.execute('UPDATE agent_pulse SET resumed_at=? WHERE agent_key=?', (EPOCH, key))
    clock = ManualClock(EPOCH + 100)
    judge = StubJudge(store, clock, log_policy)
    engine = StubEngine(store)
    busy = set()
    deps = AR.ReviewDeps(
        store=lambda: store,
        reactions=None,
        engine_for=engine.engine_for,
        persona=lambda k: '',
        try_busy=lambda k, tok: k not in busy,
        judge=judge,
        budget=budget or always_allowed,
        contexts=lambda k: ['team:A', 'team:B', f'dm:{k}'],
        clock=clock,
    )
    host = AR.ReviewHost(deps)
    # Like main.py there is one default learning host per process, and the revert hook that P
    # calls goes through whichever host is wired, so every bench wires its own before running.
    AR.wire(host)
    AR.register_with_pulse()
    return Bench(store, owner, key, clock, judge, engine, host, busy)


def changes_json(*changes, proposals=()):
    body = {'changes': list(changes), 'proposals': list(proposals), 'reason': 'giả'}
    return json.dumps(body, ensure_ascii=False)


def add_signal(store, key, context_ref, value, at, ref):
    AP.record_signal(
        store,
        source_ref=ref,
        agent_key=key,
        context_ref=context_ref,
        kind='host_event',
        value=value,
        w=1.0,
        at=at,
    )
    return ref


def review_rows(store, key):
    query = 'SELECT * FROM agent_review_changes WHERE agent_key=? ORDER BY id'
    with closing(store._conn()) as conn:
        return [dict(row) for row in conn.execute(query, (key,))]


def spaced(start, count, step=1.0):
    return [start + index * step for index in range(count)]


def trigger_after_resume_and_spacing():
    bench = new_bench()
    judge = bench.judge
    judge.label_many('team:A', 'speak', 'should_silent', spaced(EPOCH - 50, 6))  # before resume
    check('6 nhãn TRƯỚC resumed_at: chưa kích hoạt', bench.due() == (False, 'not_enough'))
    evidence = judge.label_many('team:A', 'speak', 'should_silent', spaced(EPOCH + 10, 5))
    check('5 nhãn mới: chưa đủ', bench.due() == (False, 'not_enough'))
    evidence.append(judge.label('team:A', 'speak', 'should_silent', EPOCH + 20))
    check('6 nhãn mới sau resumed_at: đến hạn', bench.due() == (True, 'due'))
    bench.engine.text = changes_json(
        {
            'kind': 'offset_set',
            'context_ref': 'team:A',
            'value': 0.1,
            'evidence': evidence[:3],
            'why': 'chen ngang nhiều',
        }
    )
    result = bench.review()
    check(
        'tự rà soát chạy và áp 1 thay đổi',
        result['outcome'] == 'reviewed' and result['applied'] == 1,
        result,
    )
    first_call = bench.engine.calls[0]
    check(
        'sổ lượt: purpose review, obligation 0, giữ chỗ trước engine',
        first_call['ledger_seen'] == [{'purpose': 'review', 'status': 'running', 'obligation': 0}],
        first_call['ledger_seen'],
    )
    prompt = first_call['prompt']
    check(
        'lời nhắc chỉ có bằng chứng mới (không nhãn trước mốc)',
        'decision:7' in prompt and 'decision:1]' not in prompt,
        prompt,
    )
    check('vừa rà soát xong: chưa đủ 24 giờ', bench.due() == (False, 'not_due'))
    bench.clock.now += DAY + 1
    judge.label_many('team:A', 'silent', 'should_speak', spaced(bench.clock.now - 10, 6, 0.1))
    check(
        'sau 24 giờ có 6 nhãn mới: đến hạn lại; bằng chứng lần trước không đếm lại',
        bench.due() == (True, 'due')
        and bench.host.evidence(bench.store, bench.key, bench.clock())['n_labels'] == 6,
    )


def signals_used_by_reaction_review_are_not_recounted():
    bench = new_bench()
    dm = f'dm:{bench.key}'
    refs = [
        add_signal(bench.store, bench.key, dm, 0.5, EPOCH + 10 + i, f'rx:dm:{i + 1}')
        for i in range(5)
    ]
    reasons = ALG.WakeReasons(bench.store)
    reason_id = reasons.add_source(bench.key, dm, 'reaction_review', refs[0])
    reasons.claim(reason_id, purpose='reaction_review', obligation=False, now=EPOCH + 50)
    reasons.settle(reason_id, 'ok', [refs[0]], now=EPOCH + 51)
    check(
        'tín hiệu đã được lượt xem xét reaction tiêu thụ không đếm (không hai vòng học): 4 < 5',
        bench.due() == (False, 'not_enough')
        and bench.host.evidence(bench.store, bench.key, bench.clock())['n_signals'] == 4,
    )
    add_signal(bench.store, bench.key, dm, 0.5, EPOCH + 60, 'seen:dm:x:1')
    check('thêm 1 tín hiệu mới: 5, đến hạn', bench.due() == (True, 'due'))
    bench.store.agent_set_enabled(bench.owner, 'viet', False)
    check('Cộng hưởng tắt: không tự rà soát', bench.due() == (False, 'off'))


def closed_list_limits_and_proposals(bench):
    """Returns the two lesson ids the later rounds promote and remove."""
    judge = bench.judge
    evidence_a = judge.label_many('team:A', 'speak', 'should_silent', spaced(EPOCH + 10, 3))
    evidence_b = judge.label_many('team:B', 'speak', 'should_silent', spaced(EPOCH + 20, 3))
    shared_lesson = ALS.add(
        bench.store,
        agent_key=bench.key,
        scope='team:A',
        kind='method',
        text='Gửi bảng tóm tắt trước.',
        source='self',
    )
    stale_lesson = ALS.add(
        bench.store,
        agent_key=bench.key,
        scope='team:B',
        kind='method',
        text='Báo tiến độ mỗi chiều.',
        source='self',
    )
    judge.eagerness_owner = 'owner'
    bench.engine.text = changes_json(
        {'kind': 'max_tier', 'value': 0, 'evidence': evidence_a[:1], 'why': 'muốn nhịp nhanh hơn'},
        {
            'kind': 'offset_set',
            'context_ref': 'team:A',
            'value': 0.12,
            'evidence': ['decision:999'],
            'why': 'bịa',
        },
        {
            'kind': 'eagerness_set',
            'value': 'low',
            'evidence': evidence_a[:2],
            'why': 'kín tiếng hơn',
        },
        {
            'kind': 'lesson_add',
            'context_ref': f'dm:{bench.key}',
            'text': 'Hỏi lại khi yêu cầu mơ hồ.',
            'evidence': evidence_b[:1],
            'lesson_kind': 'speak',
        },
        {
            'kind': 'lesson_promote',
            'lesson_id': shared_lesson,
            'evidence': evidence_a + evidence_b,
            'why': 'đúng ở hai nhóm',
        },
        proposals=[
            {
                'area': 'permissions',
                'text': 'Cho em quyền mở việc trong nhóm A',
                'evidence': evidence_a[:1],
            }
        ],
    )
    results = bench.review()['results']
    summary = [r['status'] + ':' + str(r.get('reason') or '') for r in results]
    check(
        'tối đa 3 thay đổi; phần thừa bị bỏ (over_limit)',
        len(results) == 5
        and [r['status'] for r in results][3:] == ['rejected', 'rejected']
        and all(r['reason'] == 'over_limit' for r in results[3:]),
        summary,
    )
    check(
        'ngoài danh sách đóng (max_tier) chỉ thành đề xuất, không áp',
        results[0]['status'] == 'proposal',
    )
    check(
        'bằng chứng không nằm trong danh sách đã cho xem: từ chối',
        results[1]
        == {'status': 'rejected', 'reason': 'evidence', 'change_id': results[1]['change_id']},
        results[1],
    )
    check(
        'độ hăng hái chủ đang giữ: không đè (owner_held)',
        results[2]['reason'] == 'owner_held' and judge.eagerness == 'medium',
    )
    query = 'SELECT * FROM agent_review_proposals WHERE agent_key=?'
    with closing(bench.store._conn()) as conn:
        proposals = [dict(row) for row in conn.execute(query, (bench.key,))]
    check(
        'ý về quyền thành đề xuất cho chủ (cùng ý max_tier)',
        sorted(p['area'] for p in proposals) == ['other', 'permissions'],
        proposals,
    )
    check(
        'open proposals are readable as procedure drafts (M5)',
        sorted(p['area'] for p in AR.open_proposals(bench.store, bench.key))
        == ['other', 'permissions'],
    )
    pulse_row = AP.row(bench.store, bench.key, '*') or {}
    check(
        'học không nâng trần, không cấp quyền: max_tier và hạn mức ngày giữ mặc định',
        pulse_row.get('max_tier', AP.DEFAULT_MAX_TIER) == AP.DEFAULT_MAX_TIER
        and AB.get_cap(bench.store, bench.key) == AB.DEFAULT_DAILY,
    )
    return shared_lesson, stale_lesson


def lesson_scope_and_sources(store, applied):
    lesson = ALS.get(store, applied['after']['lesson_id'])
    return lesson['scope'], lesson['source_refs']


def apply_each_kind(bench, shared_lesson, stale_lesson):
    """Real applies of each kind, within the limit of 3 per round. Returns the applied offset."""
    judge = bench.judge
    dm = f'dm:{bench.key}'
    bench.clock.now += DAY + 1
    # Correct labels, so the baseline error rate is low.
    evidence_a = judge.label_many(
        'team:A', 'speak', 'should_speak', spaced(bench.clock.now - 30, 3)
    )
    judge.label_many('team:B', 'speak', 'should_silent', spaced(bench.clock.now - 20, 3))
    # A private chat lesson must cite evidence from that same private chat (review T3 L P2-5).
    evidence_dm = [judge.label(dm, 'speak', 'should_silent', bench.clock.now - 5)]
    bench.engine.text = changes_json(
        {
            'kind': 'offset_set',
            'context_ref': 'team:A',
            'value': 0.12,
            'evidence': evidence_a,
            'why': 'chen ngang ở A',
        },
        {
            'kind': 'lesson_add',
            'context_ref': dm,
            'text': 'Hỏi lại khi yêu cầu mơ hồ.',
            'evidence': evidence_dm,
            'lesson_kind': 'speak',
        },
        {
            'kind': 'lesson_promote',
            'lesson_id': shared_lesson,
            'evidence': evidence_a[:1],
            'why': 'chỉ một nhóm',
        },
    )
    offset_result, add_result, promote_result = bench.review()['results']
    check(
        'offset_set áp ngay, ghi trước/sau',
        offset_result['status'] == 'applied'
        and offset_result['before'] == {'offset': 0.0}
        and offset_result['after'] == {'offset': 0.12}
        and judge.offsets['team:A'] == 0.12,
        offset_result,
    )
    by_id = {p['id']: p for p in AP.policy_changes(bench.store, bench.key, 50)}
    window = by_id.get(offset_result['policy_change_id'])
    check(
        'cửa sổ quan sát ở P dùng đúng dòng J đã ghi (nguồn self_review:<mã>) kèm tỷ lệ lỗi nền',
        window
        and window['source'] == f'self_review:{offset_result["change_id"]}'
        and window['kind'] == 'offset_set'
        and window['base_error'] is not None
        and window['status'] == 'observing'
        and sum(1 for p in by_id.values() if p['source'] == window['source']) == 1,
        window,
    )
    check(
        'lesson_add áp: bài học phạm vi dm, nguồn review, dẫn bằng chứng',
        add_result['status'] == 'applied'
        and lesson_scope_and_sources(bench.store, add_result)[0] == dm
        and evidence_dm[0] in lesson_scope_and_sources(bench.store, add_result)[1],
        add_result,
    )
    check(
        'lesson_promote với bằng chứng 1 ngữ cảnh: từ chối',
        promote_result
        == {'status': 'rejected', 'reason': 'contexts', 'change_id': promote_result['change_id']},
        promote_result,
    )

    bench.clock.now += DAY + 1
    evidence_a = judge.label_many(
        'team:A', 'silent', 'should_speak', spaced(bench.clock.now - 30, 3)
    )
    evidence_b = judge.label_many(
        'team:B', 'silent', 'should_speak', spaced(bench.clock.now - 20, 3)
    )
    bench.engine.text = changes_json(
        {
            'kind': 'lesson_promote',
            'lesson_id': shared_lesson,
            'evidence': evidence_a[:1] + evidence_b[:1],
        },
        {
            'kind': 'lesson_remove',
            'lesson_id': stale_lesson,
            'evidence': evidence_b[1:2],
            'why': 'lỗi thời',
        },
    )
    results = bench.review()['results']
    check(
        'lesson_promote với bằng chứng 2 ngữ cảnh: lên `*`',
        results[0]['status'] == 'applied'
        and ALS.get(bench.store, results[0]['after']['lesson_id'])['scope'] == '*',
        results[0],
    )
    check(
        'lesson_remove: thu hồi (giữ lịch sử)',
        results[1]['status'] == 'applied'
        and ALS.get(bench.store, stale_lesson)['status'] == 'revoked',
    )
    applied = [r for r in review_rows(bench.store, bench.key) if r['status'] == 'applied']
    check(
        'thay đổi nào cũng có mã bằng chứng đã cho xem',
        all(json.loads(r['evidence_json']) for r in applied),
    )
    return offset_result


def add_six_errors(bench):
    """Six wrong calls in team A, one second apart, just after the current time."""
    bench.judge.label_many('team:A', 'speak', 'should_silent', spaced(bench.clock.now + 1, 6))
    bench.clock.now += 10
    bench.host.refresh_policy_labels(bench.clock.now)


def propose_team_a_offset(bench, owner_label):
    """Six fresh labels in team A, then a review that proposes offset 0.2 citing two of them."""
    evidence = bench.judge.label_many(
        'team:A', 'speak', owner_label, spaced(bench.clock.now - 30, 6, 0.1)
    )
    bench.engine.text = changes_json(
        {'kind': 'offset_set', 'context_ref': 'team:A', 'value': 0.2, 'evidence': evidence[:2]}
    )
    return bench.review()['results']


def automatic_reverts(bench, applied_offset):
    """Design 6.4, cases 1 to 3: revert on rising judge error, no repeat within 14 days, and the
    owner's own value survives a revert."""
    judge = bench.judge
    # (1) error rate up by more than 0.15 with ≥ 6 labels after the change: offset_set reverts
    add_six_errors(bench)
    observed = AP.observe_policy_changes(bench.store, at=bench.clock.now)
    by_change = {o['change_id']: o for o in observed}
    check(
        'lỗi phán xử tăng quá 0,15 (≥ 6 nhãn): P tự quay lại, lý do judge_error_up',
        by_change.get(applied_offset['policy_change_id'], {}).get('reason') == 'judge_error_up',
        observed,
    )
    row = bench.review_row(applied_offset['change_id'])
    # The revert removes EXACTLY this change's shift, faded the way the real store fades it
    # (review T3 L P2-4); the fake judge does not fade, so a tiny remainder is left after a day.
    check(
        "quay lại: độ lệch về trước thay đổi, thay đổi ghi 'reverted'",
        abs(judge.offsets['team:A']) < 0.01
        and row['status'] == 'reverted'
        and row['reverted_at'] is not None,
        [judge.offsets, row],
    )
    bench.host.refresh_policy_labels(bench.clock.now)
    check(
        'lý do quay lại lấy từ P',
        bench.review_row(applied_offset['change_id'])['status'] == 'reverted',
    )

    # (2) a change reverted within the last 14 days is not repeated
    bench.clock.now += DAY + 1
    results = propose_team_a_offset(bench, 'should_silent')
    check(
        'cùng hướng, cùng ngữ cảnh trong 14 ngày: từ chối reverted_recently',
        results[0]['reason'] == 'reverted_recently' and abs(judge.offsets['team:A']) < 0.01,
        results,
    )
    bench.clock.now += 15 * DAY
    results = propose_team_a_offset(bench, 'should_speak')
    check(
        'sau 14 ngày: được áp lại',
        results[0]['status'] == 'applied' and judge.offsets['team:A'] == 0.2,
        results,
    )
    reapplied = results[0]

    # (3) the owner resets the offset, then the window turns bad: the owner's value stays
    judge.owner_offsets.add('team:A')
    judge.offsets['team:A'] = -0.05
    add_six_errors(bench)
    AP.observe_policy_changes(bench.store, at=bench.clock.now)
    row = bench.review_row(reapplied['change_id'])
    check(
        'quay lại khi chủ đã đặt lại: giữ giá trị của chủ, ghi owner_held',
        judge.offsets['team:A'] == -0.05
        and row['status'] == 'reverted'
        and row['revert_reason'] == 'owner_held',
        row,
    )
    judge.owner_offsets.discard('team:A')


def estimate_drop_reverts_lesson():
    """(4) Estimate down by more than 0.3 with confidence ≥ 0.5: the self-applied lesson reverts."""
    bench = new_bench()
    dm = f'dm:{bench.key}'
    positives = [
        add_signal(bench.store, bench.key, dm, 0.8, EPOCH + 10 + i * 0.01, f'host:pos{i}')
        for i in range(6)
    ]
    bench.engine.text = changes_json(
        {
            'kind': 'lesson_add',
            'context_ref': dm,
            'text': 'Luôn trả lời bằng bảng.',
            'evidence': positives[:2],
        }
    )
    added = bench.review()['results'][0]
    check(
        'bài học tự áp, mở cửa sổ',
        added['status'] == 'applied' and added['policy_change_id'],
        added,
    )
    for i in range(10):
        add_signal(bench.store, bench.key, dm, -0.6, bench.clock.now + 1 + i * 0.01, f'host:neg{i}')
    bench.clock.now += 5
    bench.host.refresh_policy_labels(bench.clock.now)
    observed = AP.observe_policy_changes(bench.store, at=bench.clock.now)
    check(
        'ước lượng giảm quá 0,3 (độ tin ≥ 0,5): tự quay lại, lý do estimate_down',
        observed and observed[0]['reason'] == 'estimate_down',
        observed,
    )
    lesson_id = added['after']['lesson_id']
    check(
        'quay lại bài học tự áp: bài học bị thu hồi (vẫn còn lịch sử)',
        ALS.get(bench.store, lesson_id)['status'] == 'revoked'
        and [e['kind'] for e in ALS.events(bench.store, lesson_id)] == ['add', 'revoke'],
    )


def quiet_window_keeps_then_owner_reverts():
    """(5) 14 quiet days keep the change and nothing is decided earlier. (6) The owner's revert
    through P's route runs the registered revert hook."""
    bench = new_bench()
    dm = f'dm:{bench.key}'
    evidence = bench.judge.label_many(dm, 'speak', 'should_silent', spaced(EPOCH + 10, 6))
    bench.engine.text = changes_json(
        {'kind': 'lesson_add', 'context_ref': dm, 'text': 'Ngắn gọn.', 'evidence': evidence[:1]}
    )
    added = bench.review()['results'][0]
    bench.clock.now += 13 * DAY
    check(
        'chưa qua cửa sổ: không kết luận',
        AP.observe_policy_changes(bench.store, at=bench.clock.now) == [],
    )
    bench.clock.now += 1.5 * DAY
    observed = AP.observe_policy_changes(bench.store, at=bench.clock.now)
    bench.host.refresh_policy_labels(bench.clock.now)
    row = bench.review_row(added['change_id'])
    check(
        'tối đa 14 ngày, không xấu: giữ (kept)',
        observed and observed[0]['decision'] == 'kept' and row['status'] == 'kept',
        [observed, row],
    )

    AR.wire(bench.host)
    AR.register_with_pulse()
    bench.clock.now += DAY + 1
    evidence = bench.judge.label_many(
        dm, 'silent', 'should_speak', spaced(bench.clock.now - 30, 6, 0.1)
    )
    bench.engine.text = changes_json(
        {'kind': 'offset_set', 'context_ref': dm, 'value': -0.1, 'evidence': evidence[:2]}
    )
    applied = bench.review()['results'][0]
    AP.revert_policy_change(
        bench.store, applied['policy_change_id'], reason='owner', by='owner', at=bench.clock.now
    )
    row = bench.review_row(applied['change_id'])
    check(
        "chủ quay lại: độ lệch về trước, thay đổi 'reverted'",
        bench.judge.offsets[dm] == 0.0 and row['status'] == 'reverted',
        [bench.judge.offsets, row],
    )


def quota_busy_and_bad_output():
    def out_of_quota(key, purpose, at=None, reason_ref=None):
        return (False, 'agent_daily_calls')

    bench = new_bench(budget=out_of_quota)
    bench.judge.label_many(f'dm:{bench.key}', 'speak', 'should_silent', spaced(EPOCH + 10, 6))
    result = bench.review()
    check(
        'hết hạn mức: không chạy, không sổ lượt',
        result['outcome'] == 'quota'
        and ALG.CallLedger(bench.store).rows() == []
        and bench.engine.calls == [],
    )
    bench.host.deps.budget = always_allowed
    bench.busy.add(bench.key)
    check('bận: không chạy', bench.review()['outcome'] == 'busy')
    bench.busy.clear()
    bench.engine.text = 'không phải JSON'
    result = bench.review()
    check(
        'sai khuôn: lượt error, chưa tính là đã rà soát (lùi 1 giờ)',
        result['outcome'] == 'invalid'
        and ALG.CallLedger(bench.store).rows()[0]['status'] == 'error'
        and bench.due() == (False, 'backoff'),
    )
    bench.clock.now += 3601
    check('sau 1 giờ thử lại được', bench.due() == (True, 'due'))


SECOND_LOOP_TABLES = re.compile(
    r'dm_reactions|dm_reaction_log|team_reactions|team_reaction_log|agent_lessons|pulse_signals'
)


def no_second_learning_loop():
    """learn.py, the curator and A3 never read the reaction tables or the lesson store."""
    for name in ('learn.py', 'resonance_learning.py'):
        found = SECOND_LOOP_TABLES.findall((SERVER / name).read_text(encoding='utf-8'))
        check(
            f'{name} không đọc bảng reaction / bài học có phạm vi (không vòng học thứ hai)',
            found == [],
            found,
        )


trigger_after_resume_and_spacing()
signals_used_by_reaction_review_are_not_recounted()
policy_bench = new_bench(log_policy=True)
lesson_ids = closed_list_limits_and_proposals(policy_bench)
first_offset = apply_each_kind(policy_bench, *lesson_ids)
automatic_reverts(policy_bench, first_offset)
estimate_drop_reverts_lesson()
quiet_window_keeps_then_owner_reverts()
quota_busy_and_bad_output()
no_second_learning_loop()

print(f'\n{"ĐỎ" if failed_labels else "XANH"}: {len(failed_labels)} lỗi')
raise SystemExit(1 if failed_labels else 0)
