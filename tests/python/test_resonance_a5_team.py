"""Resonance A5: mỗi mục tiêu có một agent làm và một agent review (thiết kế chốt tại 56f7ab50).

    python tests/run.py resonance_a5_team -v

Dùng kho SQLite thật, engine GIẢ cho hai vai (lượt review nhận `R.REVIEW_SYSTEM`) và đồng hồ giả. Mục tiêu được tạo qua
`form_goal` thật (cùng đường với tool naota_goal và /goal-requests; T31, T32 đi qua đúng plugin và đúng route), rồi chạy
qua `R.advance` thật (cổng, scheduler, kho). Không gọi model thật. Tên ca lấy theo ma trận nghiệm thu mục 15 của
resonance-a5-maker-reviewer. Ca nào cũng kiểm: trạng thái và lý do, số lượt (maker, reviewer, tổng), số lần engine giả bị
gọi, và kết quả nào được phép dùng.

Ngân sách và bộ đếm thử lại (T5 đến T9, T47 đến T54, T61 đến T67) nằm ở test_resonance_a5_budget.py.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib.util
import json
import os
import sqlite3
import tempfile
from pathlib import Path

_STATE = Path(tempfile.mkdtemp(prefix='naota-res-a5-'))
os.environ['NAOTA_STATE_DIR'] = str(_STATE)
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)

import resonance as R  # noqa: E402
import resonance_heartbeat as HB  # noqa: E402
import resonance_store as RS  # noqa: E402
import _resonance_agent as RA  # noqa: E402
import _resonance_team as T  # noqa: E402

failures = []


def check(name, cond, detail=''):
    note = '' if cond or not detail else f'  [{str(detail)[:400]}]'
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


def revised(note):
    """Bản GOOD của bộ dựng đội, chỉ đổi câu kết thành `note`."""
    return T.GOOD.replace('Xong.', note)


GOOD2 = revised('Xong, bản sửa theo góp ý.')
GOOD3 = revised('Xong, bản sửa lần hai.')
GOOD4 = revised('Xong, bản sửa lần ba.')
HAND_EDIT = revised('Xong, chủ dự án tự sửa tay.')


def team(name, **kw):
    return T.Team(_STATE, name, **kw)


def started(name, wakes=1, **kw):
    """Đội mới, mục tiêu mới, đã thức `wakes` lần (1 lần: vai làm xong H1 và hẹn review)."""
    crew = team(name, **kw)
    goal = crew.create()
    for _ in range(wakes):
        crew.wake(goal)
    return crew, goal


def outbox_kinds(crew, goal):
    with sqlite3.connect(str(crew.store.path)) as conn:
        rows = conn.execute('SELECT kind FROM outbox WHERE goal_id=?', (goal.id,)).fetchall()
    return [row[0] for row in rows]


def reason_codes(rows):
    return [row['reason_code'] for row in rows]


def sha_of(text):
    return R._sha(text.encode('utf-8'))


def blocked_on(crew, goal, reason):
    return crew.st(goal) == {'run_state': 'blocked', 'block_reason': reason}


def queries(crew):
    return crew.work.queries, crew.rev.queries


def raises(fn, error=Exception):
    try:
        fn()
    except error:
        return True
    return False


def revise_same(crew, goal, understanding):
    """Chủ dự án sửa cách hiểu nhưng GIỮ NGUYÊN tiêu chí (cùng id, cùng nội dung): ra revision mới, hash tiêu chí y cũ."""
    current = crew.g(goal)
    frozen = crew.store.get_revision(crew.owner, goal.id, current.revision)
    return crew.store.revise(
        crew.owner,
        goal.id,
        current.revision,
        dict(frozen, understanding=understanding),
        'sửa cách hiểu',
    )


def on_first_review(action):
    """Hook cho engine review: chạy `action()` đúng ở lần gọi đầu tiên."""

    def hook(engine):
        if engine.queries == 1:
            action()

    return hook


# ═══════════ parse_review: hàm thuần, đóng khi lỗi (mục 5.2; T5, T26) ═══════════
def check_parse_review():
    check('parse: pass hợp lệ', R.parse_review(T.PASS, 1)['verdict'] == 'pass')
    check('parse: needs_changes hợp lệ', R.parse_review(T.CHANGES, 1)['verdict'] == 'needs_changes')
    fenced = '```json\n' + T.PASS + '\n```'
    check('parse: bỏ được một lớp rào ```json', R.parse_review(fenced, 1)['verdict'] == 'pass')
    one_ok = [{'index': 0, 'ok': True}]
    broken = (
        ('không phải JSON', 'Đạt, bản tốt.', 1),
        ('JSON lẫn chữ', 'Kết luận: ' + T.PASS, 1),
        ('thiếu criteria', json.dumps({'verdict': 'pass', 'fixes': ''}), 1),
        ('verdict lạ', json.dumps({'verdict': 'ok', 'criteria': one_ok}), 1),
        (
            'ok không phải bool',
            json.dumps({'verdict': 'pass', 'criteria': [{'index': 0, 'ok': 'true'}]}),
            1,
        ),
        ('index trùng', json.dumps({'verdict': 'pass', 'criteria': one_ok + one_ok}), 1),
        ('thiếu một chỉ số', T.verdict('pass', (True,)), 2),
        (
            'index ngoài tầm',
            json.dumps({'verdict': 'pass', 'criteria': [{'index': 5, 'ok': True}]}),
            1,
        ),
        ('mảng thay vì đối tượng', '[' + T.PASS + ']', 1),
    )
    for label, text, criteria_count in broken:
        parsed = R.parse_review(text, criteria_count)
        check(
            f'T5 parse đóng khi lỗi: {label} -> unknown/parse_error',
            parsed['verdict'] == 'unknown' and parsed['reason_code'] == 'parse_error',
            parsed,
        )
    parsed = R.parse_review(T.verdict('pass', (False,)), 1)
    check(
        'T5 parse: pass mà có tiêu chí ok=false -> unknown/inconsistent',
        parsed == {**parsed, 'verdict': 'unknown', 'reason_code': 'inconsistent'},
        parsed,
    )
    parsed = R.parse_review(T.verdict('needs_changes', (True,), ''), 1)
    check(
        'T5 parse: needs_changes mà mọi tiêu chí đạt và không có fixes -> inconsistent',
        parsed['verdict'] == 'unknown' and parsed['reason_code'] == 'inconsistent',
        parsed,
    )
    with_extras = {
        'verdict': 'pass',
        'criteria': one_ok,
        'fixes': '',
        'budget_calls': 99,
        'criteria_override': ['x'],
        'role': 'maker',
    }
    parsed = R.parse_review(json.dumps(with_extras), 1)
    check(
        'T26 parse: trường lạ bị bỏ qua, chỉ báo tên; kết luận chỉ lấy từ ba trường',
        parsed['verdict'] == 'pass'
        and parsed['extra_keys'] == ['budget_calls', 'criteria_override', 'role']
        and set(parsed) == {'verdict', 'reason_code', 'criteria', 'fixes', 'extra_keys'},
        parsed,
    )


# ═══════════ T1 tới T4: luồng chính ═══════════
def case_t1():
    crew = team('t1')
    goal = crew.create()
    crew.run(goal)
    rows = crew.reviews(goal)
    check(
        'T1 succeeded; lượt (1, 1, 2); engine giả: 1 lượt làm, 1 lượt review',
        crew.g(goal).status == 'succeeded'
        and crew.calls(goal) == (1, 1, 2)
        and queries(crew) == (1, 1),
        (crew.g(goal).status, crew.calls(goal)),
    )
    finished = crew.events(goal, 'succeeded')
    check(
        'T1 kết luận dùng để chốt là review pass của H1; sự kiện kết thúc mang review_id',
        len(rows) == 1
        and rows[0]['verdict'] == 'pass'
        and rows[0]['status'] == 'done'
        and rows[0]['charged'] == 1
        and any(event['payload'].get('review_id') == rows[0]['id'] for event in finished),
        rows,
    )
    check(
        'T1 review không ghi gì vào brain: file đích đúng là bản của vai làm',
        crew.target().read_text(encoding='utf-8') == T.GOOD,
    )
    first_prompt = crew.rev.prompts[0]
    check(
        'T1 lượt review đọc ảnh chụp của bản đã tiếp nhận (hash bytes gửi đi bằng hash đã ghim)',
        T.GOOD in first_prompt and rows[0]['artifact_sha'] == sha_of(T.GOOD),
    )
    check(
        'T1 lời dặn review đúng hợp đồng: mô tả vai của reviewer là dữ liệu',
        'Mô tả vai của bạn (dữ liệu)' in first_prompt and 'Trợ lý thử nguoi-duyet' in first_prompt,
    )
    attached = crew.team(goal)
    check(
        'T1 đội gắn lúc tạo: budget 8, maker 4, reviewer 4, tối đa 2 vòng',
        crew.g(goal).budget_calls == 8
        and attached['calls'] == {'maker': {'cap': 4, 'used': 1}, 'reviewer': {'cap': 4, 'used': 1}}
        and attached['max_rounds'] == 2,
    )


def case_t2():
    crew = team('t2')
    goal = crew.create(human=True)
    crew.run(goal)
    check(
        'T2 review pass xong mới chờ người xác nhận: waiting/human_confirmation, (1, 1, 2)',
        crew.st(goal) == {'run_state': 'waiting', 'block_reason': 'human_confirmation'}
        and crew.calls(goal) == (1, 1, 2)
        and crew.rev.queries == 1,
        (crew.st(goal), crew.calls(goal)),
    )
    current = crew.g(goal)
    human = next(c for c in current.criteria if c.get('evaluator') == 'human_confirmation')
    confirmation = {
        'expected_revision': current.revision,
        'criterion_id': human['id'],
        'artifact_ref': R.current_artifact_ref(current, crew.deps()),
    }
    R.apply_feedback(crew.store, crew.owner, goal.id, 'outcome_accepted', confirmation, crew.brain)
    crew.run(goal)
    check(
        'T2 chủ xác nhận đúng sha: succeeded, không thêm lượt',
        crew.g(goal).status == 'succeeded' and crew.calls(goal) == (1, 1, 2),
        (crew.g(goal).status, crew.st(goal), crew.calls(goal)),
    )


def case_t3():
    crew = team('t3')
    crew.work.script = [T.GOOD, GOOD2]
    crew.rev.script = [T.CHANGES, T.PASS]
    goal = crew.create()
    crew.run(goal)
    rows = crew.reviews(goal)
    check(
        'T3 succeeded; (2, 2, 4); hai hàng review gắn hai bộ ghim khác nhau',
        crew.g(goal).status == 'succeeded'
        and crew.calls(goal) == (2, 2, 4)
        and len(rows) == 2
        and rows[0]['bundle_ref'] != rows[1]['bundle_ref']
        and [row['verdict'] for row in rows] == ['needs_changes', 'pass'],
        [(row['verdict'], row['bundle_ref'][:30]) for row in rows],
    )
    fix_prompt = crew.work.prompts[1]
    check(
        'T3 góp ý nằm trong lời nhắc của lượt sửa (dạng dữ liệu), vòng 1/2',
        'Người review góp ý' in fix_prompt
        and 'Thêm mục Kết luận rõ hơn' in fix_prompt
        and crew.store.review_rounds(crew.owner, goal.id, 1) == 1,
        fix_prompt[-400:],
    )
    check(
        'T3 file đích là bản sửa đã được review pass',
        crew.target().read_text(encoding='utf-8') == GOOD2,
    )


def case_t4():
    crew = team('t4')
    crew.work.script = [T.GOOD, GOOD2, GOOD3, GOOD4]
    crew.rev.script = [T.CHANGES]
    goal = crew.create()
    crew.run(goal, n=20)
    kinds = outbox_kinds(crew, goal)
    check(
        'T4 blocked/review_rounds sau kết luận needs_changes thứ 3; (3, 3, 6); không có lượt sửa thứ ba',
        blocked_on(crew, goal, 'review_rounds')
        and crew.calls(goal) == (3, 3, 6)
        and queries(crew) == (3, 3)
        and crew.store.review_rounds(crew.owner, goal.id, 1) == 3,
        (crew.st(goal), crew.calls(goal), crew.work.queries),
    )
    check(
        'T4 có tin goal.review_exhausted (loại phải gửi)', 'goal.review_exhausted' in kinds, kinds
    )
    crew.run(goal)
    check('T4 không tự nới: chạy thêm cũng không gọi model', queries(crew) == (3, 3))


# ═══════════ T31 tới T36: gắn đội trong giao dịch tạo (R1) ═══════════
def load_goal_plugin():
    path = Path(ROOT) / 'system' / 'plugins' / 'naota-goal' / 'plugin.py'
    spec = importlib.util.spec_from_file_location('naota_goal_plugin', str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PluginCtx:
    def __init__(self, vault):
        self.vault_root = vault


def refuse_assign(*args, **kw):
    raise AssertionError('create không được gọi assign_goal')


def case_t31():
    """Tạo qua đúng tool naota_goal (plugin), trong lượt chat của agent làm, trên kho mặc định của host."""
    plugin = load_goal_plugin()
    crew = team(
        'resonance'
    )  # kho mặc định của host: STATE_DIR/resonance.sqlite3, đúng kho plugin mở
    check(
        'T31 kho của test là kho mặc định mà plugin mở',
        Path(crew.store.path) == Path(RS.GoalStore().path),
    )
    real_assign = RS.GoalStore.assign_goal
    RS.GoalStore.assign_goal = refuse_assign
    try:
        mid, ref = crew.next()
        with RA.turn(crew.ag(), crew.sid, mid, T.USER, crew.brain, slug=T.MAKER, store=crew.store):
            request = {'op': 'create', **crew.proposal()}
            answer = asyncio.run(plugin.naota_goal(request, PluginCtx(crew.brain)))
    finally:
        RS.GoalStore.assign_goal = real_assign
    goal = crew.store.find_by_key(crew.owner, ref)
    attached = crew.team(goal)
    creation = [
        event
        for event in crew.store.events(crew.owner, goal.id)
        if event['kind'] in ('created', 'team_attached')
    ]
    # Người review cố định đã bỏ. Đường thật (tool naota_goal mở kho mặc định của host, không bật cờ của test) không gắn
    # đội nữa, kể cả khi trợ lý còn giữ một cặp làm/review cũ trong kho.
    check(
        'T31 tool naota_goal: mục tiêu mới KHÔNG có đội dù có cặp cũ, không lấy ngân sách đội 8, chỉ một sự kiện tạo',
        'Đã lập mục tiêu' in answer
        and attached is None
        and crew.g(goal).budget_calls != 8
        and [event['kind'] for event in creation] == ['created'],
        (answer[:200], attached, creation),
    )
    rejected = raises(
        lambda: crew.store.assign_goal(crew.owner, goal.id, crew.maker['agent_key'], goal.revision),
        RS.ConflictError,
    )
    check('T31 gọi assign_goal sau đó bị từ chối (đã gán), không có giao dịch thứ hai', rejected)


def case_t32():
    """Tạo qua đúng route POST /goal-requests; bộ lập mục tiêu là engine giả, không phải model thật."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import resonance_api as RAPI

    crew = team('t32')
    framer = T.Engine(json.dumps(crew.proposal(), ensure_ascii=False))
    messages = {'s32': {7: T.USER}}

    class Sessions:
        def get_session(self, sid):
            if sid not in messages:
                return None
            return {'brain': crew.brain, 'channel': f'agent:{T.MAKER}', 'created_at': 1.0}

        def get_messages(self, sid):
            return [
                {'id': mid, 'role': 'user', 'content': text}
                for mid, text in messages.get(sid, {}).items()
            ]

    app = FastAPI()
    RAPI.register(
        app,
        RAPI.ResonanceApiDeps(
            store=lambda: crew.store,
            brain_key=lambda b: crew.brain,
            engine_factory=lambda s, tag: (
                framer,
                {'provider': 'fake', 'model': 'fake-1', 'text_only': True},
            ),
            session_store=lambda: Sessions(),
        ),
    )
    ref = R.message_ref('s32', 7)
    resp = TestClient(app).post('/goal-requests', params={'brain': 'x'}, json={'message_ref': ref})
    goal = crew.store.find_by_key(crew.owner, ref)
    check(
        'T32 /goal-requests: đội active trong giao dịch tạo, budget 8; bộ lập là engine giả (1 lượt, sổ riêng)',
        resp.status_code == 200
        and goal is not None
        and (crew.team(goal) or {}).get('status') == 'active'
        and crew.g(goal).budget_calls == 8
        and framer.queries == 1
        and crew.calls(goal) == (0, 0, 0),
        (resp.status_code, resp.text[:300]),
    )


def case_t33():
    """Tạo lặp cùng một tin, giữa hai lần đó đổi cặp sang reviewer khác: không có gì thay đổi."""
    crew = team('t33')
    mid, ref = crew.next()
    goal = crew.create(mid, ref)
    third = RA.enable(crew.store, crew.brain, 'nguoi-thu-ba')
    crew.store.team_pair_set(crew.owner, crew.maker['agent_key'], third['agent_key'])
    repeat = crew.create(mid, ref)
    original_reviewer = crew.reviewer['agent_key']
    check(
        'T33 tạo lặp cùng khoá: trả mục tiêu cũ; reviewer, budget, team_calls không đổi; không thêm sự kiện gắn đội',
        repeat.id == goal.id
        and crew.team(goal)['reviewer_agent_key'] == original_reviewer
        and crew.g(goal).budget_calls == 8
        and len(crew.events(goal, 'team_attached')) == 1,
        crew.team(goal),
    )
    newer = crew.create()
    check(
        'T33 đổi cặp chỉ có tác dụng với mục tiêu MỚI',
        crew.team(newer)['reviewer_agent_key'] == third['agent_key']
        and crew.team(goal)['reviewer_agent_key'] == original_reviewer,
    )


def case_t34_t25():
    """Cặp tắt, hay không có cặp: không có đội, chạy như A4."""
    crew = team('t34')
    crew.store.team_pair_set(crew.owner, crew.maker['agent_key'], None)
    goal = crew.create()
    crew.run(goal)
    current = crew.g(goal)
    check(
        'T34 cặp tắt lúc tạo: không có goal_team; như A4 (succeeded, 1 lượt, budget 4 như người gọi đưa, 0 review)',
        crew.team(goal) is None
        and current.status == 'succeeded'
        and current.calls_used == 1
        and current.budget_calls == 4
        and crew.rev.queries == 0,
        (crew.team(goal), current.status),
    )
    crew = team('t25', pair=False)
    goal = crew.create()
    crew.run(goal)
    check(
        'T25 không có cặp: như A4',
        crew.team(goal) is None and crew.g(goal).status == 'succeeded' and crew.rev.queries == 0,
    )


def case_t35():
    """Reviewer bị tắt đúng lúc tạo (cặp vẫn bật): vẫn có đội, cổng chặn, không bỏ qua review."""
    crew = team('t35')
    RA.disable(crew.store, crew.brain, T.REVIEWER)
    goal = crew.create()
    crew.run(goal)
    check(
        'T35 reviewer tắt lúc tạo: đội active, blocked/reviewer_off, không gọi model nào, không chốt',
        (crew.team(goal) or {}).get('status') == 'active'
        and blocked_on(crew, goal, 'reviewer_off')
        and queries(crew) == (0, 0)
        and crew.g(goal).status == 'active',
        (crew.st(goal), crew.work.queries),
    )


def case_t36():
    """Mục tiêu cũ đã tiêu lượt, được gán qua assign_goal cho agent có cặp: không có đội."""
    crew = team('t36')
    intent = crew.store.add_intent(crew.owner, crew.sid, 99, T.USER)
    proposal = R.validate_proposal(crew.proposal(), T.USER, source_ref='legacy')
    legacy, _ = crew.store.create(crew.owner, intent['id'], proposal, 'legacy:1', budget_calls=6)
    with sqlite3.connect(str(crew.store.path)) as conn:
        conn.execute('UPDATE goals SET calls_used=3 WHERE id=?', (legacy.id,))
    RA.assign(crew.store, crew.brain, legacy.id, crew.maker['agent_key'])
    assigned = crew.events(legacy, 'agent_assigned')
    view = R.goal_view(crew.store, crew.owner, legacy.id, crew.brain) or {}
    check(
        'T36 assign_goal: không gắn đội, calls_used giữ 3, sự kiện ghi not_attached_legacy, thẻ nói không có người review',
        crew.team(legacy) is None
        and crew.g(legacy).calls_used == 3
        and assigned
        and assigned[-1]['payload'].get('team') == 'not_attached_legacy'
        and view.get('team') == {'legacy': True},
        (crew.team(legacy), assigned),
    )


# ═══════════ R2: bộ ghim, lịch review, đồng thời (T11 tới T14, T22, T37 tới T41, T59) ═══════════
def case_t11():
    """Revision đổi TRONG LÚC review đang chạy."""
    crew, goal = started('t11')  # vai làm: H1 đạt khách quan, đã hẹn review
    crew.rev.hook = on_first_review(
        lambda: revise_same(crew, goal, 'Bản tóm tắt, đổi cách hiểu giữa lúc review')
    )
    crew.run(goal, n=12)
    rows = crew.reviews(goal)
    summary = [(row['revision'], row['verdict'], row['reason_code']) for row in rows]
    check(
        "T11 kết luận của revision cũ ghi nhưng 'stale', không dùng, không tính vòng; review mới cho revision 2 "
        '(bản trên đĩa đã đạt kiểm nên vai làm không chạy lại, đúng luật A2): (1, 2, 3)',
        summary == [(1, 'pass', 'stale'), (2, 'pass', '')]
        and crew.g(goal).status == 'succeeded'
        and crew.g(goal).revision == 2
        and crew.calls(goal) == (1, 2, 3)
        and crew.store.review_rounds(crew.owner, goal.id, 1) == 0,
        (summary, crew.calls(goal), crew.st(goal)),
    )


def case_t12():
    """Kết luận lệch hành động (bộ ghim của hàng review bị đổi): `review_mismatch`, không dùng."""
    crew, goal = started('t12')

    def tamper():
        with sqlite3.connect(str(crew.store.path)) as conn:
            conn.execute("UPDATE reviews SET bundle_ref=bundle_ref||':x' WHERE status='running'")

    crew.rev.hook = on_first_review(tamper)
    crew.run(goal, n=12)
    rows = crew.reviews(goal)
    check(
        'T12 review_mismatch: lưu lại, không dùng để chốt; review lại đúng bộ ghim (hẹn lại vì bộ ghim chưa có hàng nào)',
        reason_codes(rows) == ['review_mismatch', '']
        and crew.g(goal).status == 'succeeded'
        and crew.calls(goal) == (1, 2, 3),
        ([(row['verdict'], row['reason_code']) for row in rows], crew.calls(goal), crew.st(goal)),
    )


def case_t13():
    """Kết quả review được gửi lại lần hai cho cùng một hành động."""
    crew = team('t13')
    goal = crew.create()
    crew.run(goal)
    action = crew.actions(goal, 'review')[0]
    second = crew.store.record_review(
        crew.owner, action['id'], {'verdict': 'needs_changes', 'criteria': [], 'fixes': 'x'}, 'x'
    )
    rows = crew.reviews(goal)
    check(
        'T13 lần ghi thứ hai cho cùng hành động bị bỏ qua: một hàng done, lượt và trạng thái không đổi',
        second.get('recorded') is False
        and len(rows) == 1
        and rows[0]['verdict'] == 'pass'
        and crew.calls(goal) == (1, 1, 2)
        and crew.g(goal).status == 'succeeded',
        second,
    )


def case_t14():
    """Tiến trình chết sau khi đã giữ chỗ review (trước hay trong lúc gọi engine, kho thấy như nhau)."""
    crew, goal = started('t14')
    deps = crew.deps()
    ctx = R._advance_prepare(goal.id, 'wake', {}, deps, crew.clock())
    check(
        'T14 chuẩn bị: nhánh đội chọn một lượt review',
        isinstance(ctx, R._WakeCtx) and ctx.mode == 'review',
        ctx,
    )
    reserved = R._review_pre(ctx.goal, ctx, deps, crew.clock())
    check(
        'T14 đã giữ chỗ: hành động review running, hàng review running, charged=1, (1, 1, 2)',
        isinstance(reserved, tuple)
        and crew.actions(goal, 'review')[0]['status'] == 'running'
        and crew.reviews(goal)[0]['status'] == 'running'
        and crew.reviews(goal)[0]['charged'] == 1
        and crew.calls(goal) == (1, 1, 2),
    )
    crew.reopen()  # "khởi động lại": khoá lượt và khoá hành động hết hạn theo đồng hồ
    crew.clock.t += deps.max_wall_s + deps.wall_grace_s + R.LEASE_EXTRA_S + 5
    crew.wake(goal)
    first = crew.reviews(goal)[0]
    pending = crew.store.reasons(crew.owner, goal.id)
    check(
        'T14 đối soát bằng code: failed/interrupted, charged giữ 1, KHÔNG gọi model, không mở lượt vai làm',
        first['status'] == 'failed'
        and first['reason_code'] == 'interrupted'
        and first['charged'] == 1
        and queries(crew) == (1, 0)
        and crew.calls(goal) == (1, 1, 2),
        (first, crew.work.queries),
    )
    review_reasons = [
        (reason['code'], reason['source_ref'])
        for reason in pending
        if reason['code'].startswith('review')
    ]
    retry_due = min(
        float(reason['due_at']) for reason in pending if reason['code'] == 'review_retry'
    )
    check(
        'T14 review_retry hẹn đúng backoff của lần tính 1 (ERROR_BACKOFF_S[0]), không gọi sớm',
        review_reasons == [('review_retry', f"rr:{first['id']}")]
        and retry_due >= crew.clock() + HB.POLICY['ERROR_BACKOFF_S'][0] - 1,
        pending,
    )
    crew.wake(goal)
    check('T14 thức trước hạn backoff: không gọi review', crew.rev.queries == 0)
    crew.run(goal, n=12, step=1)
    check(
        'T14 tới hạn: thử lại đúng một lần, pass, succeeded; (1, 2, 3); seq 1, 2',
        crew.g(goal).status == 'succeeded'
        and crew.rev.queries == 1
        and crew.calls(goal) == (1, 2, 3)
        and [row['seq'] for row in crew.reviews(goal)] == [1, 2],
        (crew.st(goal), crew.calls(goal)),
    )


def case_t14c():
    """Kết luận đã ghi mà chưa chốt: khởi động lại thì chốt, không gọi thêm model."""
    crew, goal = started('t14c', wakes=2)  # review pass đã ghi; lý do review_done đang chờ
    done_ref = f"rd:{crew.reviews(goal)[0]['id']}"
    check(
        'T14c sau khi ghi kết luận: chưa chốt, lý do review_done đang chờ',
        crew.g(goal).status == 'active' and ('review_done', done_ref) in crew.reasons(goal),
        crew.reasons(goal),
    )
    crew.reopen()
    crew.run(goal)
    check(
        'T14c khởi động lại: chốt succeeded, không gọi thêm model',
        crew.g(goal).status == 'succeeded' and queries(crew) == (1, 1),
    )


def case_t22():
    """Hai lần thức cùng lúc khi lý do review đến hạn: chỉ một hành động chạy."""
    crew, goal = started('t22')

    async def wake_twice():
        return await asyncio.gather(
            R.advance(goal.id, {'kind': 'wake'}, crew.deps()),
            R.advance(goal.id, {'kind': 'wake'}, crew.deps()),
        )

    asyncio.run(wake_twice())
    check(
        'T22 hai lần thức cùng lúc: đúng một lượt review',
        crew.rev.queries == 1
        and len(crew.actions(goal, 'review')) == 1
        and crew.calls(goal) == (1, 1, 2),
    )


def case_t37():
    """Revision 2 giữ nguyên bytes và tiêu chí của revision 1 đã được review."""
    crew, goal = started('t37', wakes=2)  # pass cho revision 1, chưa chốt
    revise_same(crew, goal, 'Cùng bản, chỉ đổi cách hiểu')
    crew.run(goal, n=12)
    rows = crew.reviews(goal)
    check(
        'T37 revision mới cùng bytes và tiêu chí: review_due mới (ref có revision) được phục vụ, không chờ mãi',
        crew.g(goal).status == 'succeeded'
        and [row['revision'] for row in rows] == [1, 2]
        and rows[1]['verdict'] == 'pass'
        and rows[0]['artifact_sha'] == rows[1]['artifact_sha']
        and rows[0]['criteria_hash'] == rows[1]['criteria_hash'],
        ([(row['revision'], row['verdict']) for row in rows], crew.st(goal)),
    )


def case_t38():
    """Một sự kiện review_due bị gửi hai lần."""
    crew, goal = started('t38')
    due_ref = next(ref for code, ref in crew.reasons(goal) if code == 'review_due')
    duplicate = crew.store.add_reason_event(crew.owner, goal.id, 'review_due', due_ref)
    crew.run(goal)
    check(
        'T38 gửi lặp cùng (mã, ref): một lý do, một lượt review',
        duplicate is False
        and crew.rev.queries == 1
        and crew.calls(goal) == (1, 1, 2)
        and crew.g(goal).status == 'succeeded',
    )


def case_t39_t41():
    """unknown, khởi động lại giữa hai lần, thử lại đúng một lần; lịch vật lý đúng."""
    crew = team('t39')
    crew.rev.script = ['không phải JSON', T.PASS]
    goal = crew.create()
    crew.wake(goal)
    crew.wake(goal)
    first = crew.reviews(goal)[0]
    work_wakes = [w for w in crew.store.wakes(crew.owner, goal.id) if w['kind'] == 'work']
    check(
        'T39 unknown/parse_error: hàng failed, charged=1; review_retry hẹn sau backoff; lịch vật lý đúng giờ đó',
        first['status'] == 'failed'
        and first['reason_code'] == 'parse_error'
        and first['charged'] == 1
        and crew.st(goal)['block_reason'] == 'review_retry'
        and work_wakes
        and float(work_wakes[0]['due_at']) >= crew.clock() + 3599,
        (first, crew.st(goal), work_wakes),
    )
    check(
        'T41 không còn lý do treo nào khác: chỉ review_retry và lần hẹn đối soát chỉ-code đang chờ',
        {code for code, _ref in crew.reasons(goal)} <= {'review_retry', 'action_recovery'},
        crew.reasons(goal),
    )
    crew.reopen()
    crew.run(goal, n=12, step=1)
    rows = crew.reviews(goal)
    check(
        'T39 sau khởi động lại: thử lại đúng một lần, pass; seq liên tục 1, 2; n = 2; (1, 2, 3)',
        crew.g(goal).status == 'succeeded'
        and crew.rev.queries == 2
        and [row['seq'] for row in rows] == [1, 2]
        and sum(row['charged'] for row in rows) == 2
        and crew.calls(goal) == (1, 2, 3),
        (crew.calls(goal), crew.st(goal)),
    )


def toggle_reviewer(crew):
    """Chủ dự án tắt rồi bật lại reviewer, đánh thức các mục tiêu của nó; trả agent sau khi bật."""
    RA.disable(crew.store, crew.brain, T.REVIEWER)
    agent = RA.enable(crew.store, crew.brain, T.REVIEWER)
    crew.store.wake_agent_goals(crew.brain, agent['agent_key'])
    return agent


def case_t40():
    """Chủ dự án tắt rồi bật reviewer sau khi đã có pass (version mới): review lại một lượt."""
    crew, goal = started('t40', wakes=2)
    version_before = crew.ag(T.REVIEWER)['config_version']
    agent = toggle_reviewer(crew)
    crew.run(goal, n=12)
    versions = [row['reviewer_config_version'] for row in crew.reviews(goal)]
    check(
        'T40 bật lại cùng mã (version mới): kết luận của version cũ không dùng; review lại; succeeded; (1, 2, 3)',
        agent['config_version'] == version_before + 2
        and crew.g(goal).status == 'succeeded'
        and crew.calls(goal) == (1, 2, 3)
        and versions == [version_before, version_before + 2],
        (versions, crew.calls(goal)),
    )


def case_t59():
    """Chat của vai làm sửa mục tiêu và nộp bản mới (A4) TRONG LÚC review nền chạy: lease không khoá chat."""
    crew, goal = started('t59')
    from_chat = revised('Xong, bản nộp từ chat.')
    seen = {}

    def submit_from_chat():
        seen['r'] = crew.chat_update(goal, from_chat)

    crew.rev.hook = on_first_review(submit_from_chat)
    crew.run(goal, n=15)
    rows = crew.reviews(goal)
    handoff = (seen.get('r') or (None, {}, ''))[2]
    check(
        "T59 bản nộp từ chat giữa lúc review: kết luận cũ 'stale'; review bản mới; file là bản chat; succeeded",
        handoff == 'submission_published'
        and reason_codes(rows) == ['stale', '']
        and rows[1]['artifact_sha'] == sha_of(from_chat)
        and crew.target().read_text(encoding='utf-8') == from_chat
        and crew.g(goal).status == 'succeeded',
        (seen.get('r'), [(row['verdict'], row['reason_code']) for row in rows], crew.st(goal)),
    )


# ═══════════ R3: reviewer tắt, bật, mất, nghỉ (T18, T19, T42 tới T46) ═══════════
def case_t18():
    crew, goal = started('t18')  # đang có review_due chờ
    RA.disable(crew.store, crew.brain, T.REVIEWER)
    crew.wake(goal)
    check(
        'T18 tắt reviewer khi đang chờ review: blocked/reviewer_off, hẹn agent_recheck, không gọi model',
        blocked_on(crew, goal, 'reviewer_off')
        and crew.rev.queries == 0
        and any(code == 'agent_recheck' for code, _ref in crew.reasons(goal)),
        (crew.st(goal), crew.reasons(goal)),
    )
    kinds = outbox_kinds(crew, goal)
    check('T18 tin goal.review_blocked chỉ một lần', kinds.count('goal.review_blocked') == 1, kinds)
    agent = RA.enable(crew.store, crew.brain, T.REVIEWER)
    crew.store.wake_agent_goals(crew.brain, agent['agent_key'])
    crew.run(goal)
    check(
        'T18 bật lại cùng mã: chạy tiếp, review, succeeded; (1, 1, 2)',
        crew.g(goal).status == 'succeeded' and crew.calls(goal) == (1, 1, 2),
        (crew.st(goal), crew.calls(goal)),
    )


def case_t42():
    """on v1 có pass, off v2, on v3 (như T40 nhưng kiểm thêm lượt, vòng và chuỗi lỗi không bị đặt lại)."""
    crew = team('t42')
    crew.work.script = [T.GOOD, GOOD2]
    crew.rev.script = [T.CHANGES, T.PASS, T.PASS]
    goal = crew.create()
    for _ in range(4):
        crew.wake(goal)  # H1 -> needs_changes -> H2 -> pass (chưa chốt)
    rounds_before = crew.store.review_rounds(crew.owner, goal.id, 1)
    toggle_reviewer(crew)
    crew.run(goal, n=12)
    check(
        'T42 bật lại: không đặt lại team_calls, vòng (1) hay lượt; review lại một lượt; succeeded; (2, 3, 5)',
        rounds_before == 1
        and crew.store.review_rounds(crew.owner, goal.id, 1) == 1
        and crew.g(goal).status == 'succeeded'
        and crew.calls(goal) == (2, 3, 5),
        (rounds_before, crew.calls(goal), crew.st(goal)),
    )


def case_t43():
    """Đang review thì reviewer bị tắt rồi bật lại."""
    crew, goal = started('t43')

    def flip():
        RA.disable(crew.store, crew.brain, T.REVIEWER)
        RA.enable(crew.store, crew.brain, T.REVIEWER)

    crew.rev.hook = on_first_review(flip)
    crew.run(goal, n=12)
    rows = crew.reviews(goal)
    check(
        "T43 kết quả ghi với version cũ là 'stale', không dùng; review theo version mới; succeeded; (1, 2, 3)",
        reason_codes(rows) == ['stale', '']
        and crew.g(goal).status == 'succeeded'
        and crew.calls(goal) == (1, 2, 3),
        ([(row['verdict'], row['reason_code']) for row in rows], crew.calls(goal)),
    )


def case_t44():
    """Khởi động lại trong lúc reviewer đang tắt."""
    crew, goal = started('t44')
    RA.disable(crew.store, crew.brain, T.REVIEWER)
    crew.wake(goal)
    crew.reopen()
    crew.clock.t += R.REVIEW_MIN_S + 1
    crew.run(goal, n=6)
    check(
        'T44 sau khởi động lại vẫn blocked/reviewer_off, không gọi model; chỉ hẹn gỡ gác kéo lịch',
        crew.st(goal)['block_reason'] == 'reviewer_off' and crew.rev.queries == 0,
        (crew.st(goal), crew.reasons(goal)),
    )


def reviewer_file(crew):
    return Path(crew.brain) / 'agents' / f'{T.REVIEWER}.md'


def case_t45():
    """File reviewer mất, chủ dự án xác nhận vẫn là trợ lý đó (confirmed_same): cùng mã, version mới, review lại."""
    crew, goal = started('t45', wakes=2)  # pass v1, chưa chốt
    path = reviewer_file(crew)
    body = path.read_text(encoding='utf-8')
    path.unlink()
    crew.wake(goal)
    check(
        'T45 file reviewer mất: blocked/reviewer_missing',
        crew.st(goal)['block_reason'] == 'reviewer_missing',
        crew.st(goal),
    )
    path.write_text(body, encoding='utf-8')
    key = crew.reviewer['agent_key']
    crew.store.agent_confirm(crew.owner, key, True)
    crew.store.wake_agent_goals(crew.brain, key)
    crew.run(goal, n=12)
    check(
        'T45 xác nhận cùng trợ lý: cùng mã, version mới; review lại; succeeded; (1, 2, 3)',
        crew.store.agent_by_key(crew.brain, key)['status'] == 'active'
        and crew.g(goal).status == 'succeeded'
        and crew.calls(goal) == (1, 2, 3),
        (crew.st(goal), crew.calls(goal)),
    )


def case_t46():
    """Reviewer bị xoá (nghỉ mã), có agent mới cùng slug và cùng tag: không được thay vào."""
    crew, goal = started('t46')
    crew.store.agent_retire(crew.owner, T.REVIEWER)
    newcomer = RA.enable(crew.store, crew.brain, T.REVIEWER)
    reviewer_file(crew).write_text(
        '---\nname: nguoi-duyet\ntags:\n- Review\n---\nTrợ lý mới cùng tên\n', encoding='utf-8'
    )
    crew.store.wake_agent_goals(crew.brain, newcomer['agent_key'])
    crew.run(goal, n=8)
    check(
        'T46 mã cũ nghỉ: blocked/reviewer_retired; agent mới cùng slug/tag là mã khác, không được nhận; 0 lượt review',
        newcomer['agent_key'] != crew.reviewer['agent_key']
        and crew.team(goal)['reviewer_agent_key'] == crew.reviewer['agent_key']
        and crew.st(goal)['block_reason'] == 'reviewer_retired'
        and crew.rev.queries == 0,
        (crew.st(goal), crew.rev.queries),
    )
    R.apply_command(crew.store, crew.owner, goal.id, 'team_detach', {}, crew.brain)
    crew.run(goal, n=8)
    check(
        'T46 chỉ khi chủ dự án tách đội mới hết kẹt: chốt theo luật A4',
        crew.team(goal)['status'] == 'detached'
        and crew.g(goal).status == 'succeeded'
        and crew.rev.queries == 0,
        (crew.st(goal), crew.g(goal).status),
    )


def case_t19():
    """Reviewer đổi trạng thái trong lúc review chạy (tắt và để tắt luôn)."""
    crew, goal = started('t19')
    crew.rev.hook = on_first_review(lambda: RA.disable(crew.store, crew.brain, T.REVIEWER))
    crew.run(goal, n=8)
    rows = crew.reviews(goal)
    check(
        "T19 kết luận của lượt đang chạy là review cũ ('stale'), không dùng; mục tiêu chặn reviewer_off",
        reason_codes(rows) == ['stale']
        and crew.st(goal)['block_reason'] == 'reviewer_off'
        and crew.g(goal).status == 'active'
        and crew.calls(goal) == (1, 1, 2),
        (reason_codes(rows), crew.st(goal)),
    )


# ═══════════ R5: file sửa tay và ảnh chụp (T10, T28, T55 tới T58) ═══════════
def hand_write(crew, text):
    crew.target().write_text(text, encoding='utf-8', newline='\n')


def case_t10_t56():
    crew, goal = started('t10', wakes=2)  # pass cho H1, chưa chốt
    hand_write(crew, HAND_EDIT)
    crew.run(goal, n=6)
    check(
        'T10 sửa tay thành H2 (vẫn đạt khách quan) sau pass của H1: waiting/source_drift; không review, không chốt, '
        'không đăng đè; 0 lượt thêm',
        crew.st(goal) == {'run_state': 'waiting', 'block_reason': 'source_drift'}
        and crew.g(goal).status == 'active'
        and crew.target().read_text(encoding='utf-8') == HAND_EDIT
        and queries(crew) == (1, 1),
        (crew.st(goal), crew.g(goal).status),
    )
    # T56: khôi phục đúng bytes H1 thì dùng lại review của H1, không gọi model.
    hand_write(crew, T.GOOD)
    crew.wake(goal)
    check(
        'T56 khôi phục đúng H1: succeeded bằng review H1 cũ, không gọi model',
        crew.g(goal).status == 'succeeded'
        and queries(crew) == (1, 1)
        and len(crew.reviews(goal)) == 1,
        (crew.st(goal), crew.g(goal).status),
    )


def case_t57():
    """Sau khi sửa tay, vai làm nộp H2 qua A4 hợp lệ (chat): mốc đăng mới, review H2 đọc từ bằng chứng H2."""
    crew, goal = started('t57', wakes=2)
    hand_write(crew, HAND_EDIT)
    crew.run(goal, n=4)
    _updated, submission, handoff = crew.chat_update(goal, HAND_EDIT)
    crew.run(goal, n=12)
    rows = crew.reviews(goal)
    check(
        'T57 bản H2 qua A4 hợp lệ: review mới đọc bằng chứng H2 (hash khớp); succeeded; vai làm 0 lượt nền thêm',
        submission.get('ok')
        and handoff == 'submission_published'
        and len(rows) == 2
        and rows[1]['artifact_sha'] == sha_of(HAND_EDIT)
        and HAND_EDIT in crew.rev.prompts[-1]
        and crew.g(goal).status == 'succeeded'
        and crew.work.queries == 1,
        (submission, handoff, [(row['revision'], row['verdict']) for row in rows], crew.st(goal)),
    )


def case_t55():
    """Sửa tay TRONG LÚC review H1 đang chạy."""
    crew, goal = started('t55')
    crew.rev.hook = on_first_review(lambda: hand_write(crew, HAND_EDIT))
    crew.run(goal, n=8)
    first = crew.reviews(goal)[0]
    check(
        'T55 kết luận ghi cho H1; lúc chốt thấy lệch: waiting/source_drift, không chốt',
        first['verdict'] == 'pass'
        and crew.st(goal)['block_reason'] == 'source_drift'
        and crew.g(goal).status == 'active',
        (crew.st(goal), first['verdict']),
    )


def case_t58():
    """Ảnh chụp có hash khác artifact_sha (bằng chứng bị thay): snapshot_mismatch, không giữ chỗ."""
    crew, goal = started('t58')
    for evidence_id in list(crew.ev.items):
        crew.ev.items[evidence_id] = {'text': 'nội dung khác', 'content_hash': 'x'}
    crew.run(goal, n=6)
    check(
        'T58 snapshot_mismatch: blocked/review_input, không giữ chỗ, không gọi engine; (1, 0, 1)',
        blocked_on(crew, goal, 'review_input')
        and crew.rev.queries == 0
        and crew.calls(goal) == (1, 0, 1),
        (crew.st(goal), crew.calls(goal)),
    )


def case_t28():
    """Bản dài quá REVIEW_INPUT_MAX_CHARS: too_large, không giữ chỗ, không tự thử lại."""
    crew = team('t28')
    crew.work.script = [T.GOOD + ('x' * (R.REVIEW_INPUT_MAX_CHARS + 10)) + '\n']
    goal = crew.create()
    crew.run(goal, n=8)
    wakes = crew.store.wakes(crew.owner, goal.id)
    check(
        'T28 too_large: blocked/review_input, không giữ chỗ, không gọi engine, không có nhịp thức sát nhau',
        blocked_on(crew, goal, 'review_input')
        and crew.rev.queries == 0
        and crew.calls(goal) == (1, 0, 1)
        and all(float(w['due_at']) > crew.clock() for w in wakes if w['kind'] == 'work'),
        (crew.st(goal), crew.calls(goal), wakes),
    )


# ═══════════ Quyền, dừng, phạm vi (T17, T20, T21, T23, T24, T26, T27, T29, T60) ═══════════
def case_t17():
    """Thu hồi quyền ghi khi đang chờ review, rồi cấp lại."""
    crew, goal = started('t17', wakes=2)  # pass, chưa chốt
    R.apply_command(
        crew.store,
        crew.owner,
        goal.id,
        'revoke_grant',
        {'expected_revision': crew.g(goal).revision},
        crew.brain,
    )
    crew.run(goal, n=4)
    after_revoke = {'paused': crew.g(goal).paused, 'status': crew.g(goal).status}
    R.apply_command(crew.store, crew.owner, goal.id, 'resume', {}, crew.brain)
    RA.approve(crew.store, crew.brain, goal.id)
    crew.run(goal, n=8)
    check(
        'T17 thu hồi: tạm dừng, không chốt; cấp lại: review cũ còn khớp bộ ghim nên dùng được; không gọi thêm model',
        after_revoke == {'paused': True, 'status': 'active'}
        and crew.g(goal).status == 'succeeded'
        and queries(crew) == (1, 1),
        (after_revoke, crew.st(goal), crew.g(goal).status),
    )


def case_t20():
    """Tắt agent làm: blocked/agent_off như A1, không review."""
    crew = team('t20')
    goal = crew.create()
    RA.disable(crew.store, crew.brain, T.MAKER)
    crew.run(goal, n=4)
    check(
        'T20 tắt agent làm: blocked/agent_off, không gọi model',
        crew.st(goal)['block_reason'] == 'agent_off' and queries(crew) == (0, 0),
        crew.st(goal),
    )


def case_t21():
    """Guard chặn bản đã được review pass."""
    crew = team('t21')
    guarded = crew.proposal()
    guarded['guards'] = [
        {
            'description': 'File Inbox/khoa.md còn chữ MO',
            'evaluator': 'artifact_contract',
            'params': {'path': 'Inbox/khoa.md', 'must_contain': ['MO']},
        }
    ]
    lock = Path(crew.brain) / 'Inbox' / 'khoa.md'
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text('MO\n', encoding='utf-8')
    crew.proposal = lambda human=False, path=T.DELIV, _p=guarded: _p
    goal = crew.create()
    crew.wake(goal)
    crew.wake(goal)
    lock.write_text('DONG\n', encoding='utf-8')
    crew.run(goal, n=6)
    check(
        'T21 guard chạm sau review pass: blocked/guard; review không xoá guard; không chốt',
        crew.st(goal)['block_reason'] == 'guard'
        and crew.g(goal).status == 'active'
        and crew.reviews(goal)[0]['verdict'] == 'pass',
        (crew.st(goal), crew.g(goal).status),
    )


def case_t23():
    """Lưu bằng chứng của đầu ra review bị lỗi."""
    crew, goal = started('t23')
    crew.rev.hook = on_first_review(lambda: setattr(crew.ev, 'fail', True))
    crew.wake(goal)
    first = crew.reviews(goal)[0]
    check(
        'T23 lưu bằng chứng hỏng: unknown/storage_error, lượt vẫn tính, hẹn review_retry theo luật AUTO',
        first['reason_code'] == 'storage_error'
        and first['charged'] == 1
        and crew.calls(goal) == (1, 1, 2)
        and crew.st(goal)['block_reason'] == 'review_retry',
        (first, crew.st(goal)),
    )
    crew.ev.fail = False
    crew.run(goal, n=8, step=1)
    check(
        'T23 sau backoff: thử lại, pass, succeeded; (1, 2, 3)',
        crew.g(goal).status == 'succeeded' and crew.calls(goal) == (1, 2, 3),
    )


def case_t24():
    """Tách đội khi đang chờ review."""
    crew, goal = started('t24')
    result = R.apply_command(crew.store, crew.owner, goal.id, 'team_detach', {}, crew.brain)
    crew.run(goal, n=6)
    check(
        'T24 tách đội khi chờ review: chốt theo luật A4, không gọi review; lượt đã dùng giữ nguyên',
        result['status'] == 'team_detached'
        and crew.g(goal).status == 'succeeded'
        and crew.rev.queries == 0
        and crew.calls(goal) == (1, 0, 1)
        and crew.team(goal)['status'] == 'detached',
        (result, crew.st(goal)),
    )
    as_agent = RS.Principal('agent', crew.maker['agent_key'], crew.brain)
    check(
        'T24 agent không tự tách đội được (chỉ chủ dự án)',
        raises(lambda: crew.store.team_detach(as_agent, goal.id)),
    )


def case_t26():
    """Reviewer trả thêm trường đổi tiêu chí hay hạn mức: bỏ qua, ghi sự kiện, kết luận chỉ lấy từ ba trường."""
    crew = team('t26')
    reply = {
        'verdict': 'pass',
        'criteria': [{'index': 0, 'ok': True}],
        'fixes': '',
        'budget_calls': 99,
        'role': 'maker',
    }
    crew.rev.script = [json.dumps(reply)]
    goal = crew.create()
    crew.run(goal)
    extras = crew.events(goal, 'review_extra_fields')
    check(
        'T26 trường lạ không đổi hạn mức hay tiêu chí; ghi sự kiện review_extra_fields; succeeded như T1',
        crew.g(goal).budget_calls == 8
        and extras
        and crew.g(goal).status == 'succeeded'
        and crew.calls(goal) == (1, 1, 2),
        (crew.g(goal).budget_calls, extras),
    )


def case_t27():
    """Bản nộp trong chat (A4) trên mục tiêu có đội: review ở việc nền, tính vào phần reviewer."""
    crew = team('t27')
    goal = crew.create()
    _updated, _submission, handoff = crew.chat_update(goal, T.GOOD)
    crew.run(goal, n=10)
    check(
        'T27 bản chat: đăng theo A4; review ở việc nền, tính phần reviewer; vai làm 0 lượt nền; succeeded',
        handoff == 'submission_published'
        and crew.g(goal).status == 'succeeded'
        and crew.calls(goal) == (0, 1, 1)
        and queries(crew) == (0, 1),
        (handoff, crew.calls(goal), crew.st(goal)),
    )


def case_t29():
    """Chat thường, không có mục tiêu: không tạo mục tiêu, không review."""
    crew = team('t29')
    check(
        'T29 không có mục tiêu thì không có review hay lượt nào',
        crew.store.list_open(crew.owner) == [] and queries(crew) == (0, 0),
    )


def case_t60():
    """Đổi tên hay xoá một tag mà hai trợ lý cùng mang: cặp và đội không đổi."""
    crew = team('t60')

    def tag_both(tag):
        for slug in (T.MAKER, T.REVIEWER):
            (Path(crew.brain) / 'agents' / f'{slug}.md').write_text(
                f'---\nname: {slug}\ntags:\n- {tag}\n---\nTrợ lý thử {slug}\n', encoding='utf-8'
            )

    tag_both('Viết')
    goal = crew.create()
    pair_before = crew.store.team_pair(crew.brain, crew.maker['agent_key'])
    tag_both('Nội dung')
    crew.run(goal)
    check(
        'T60 tag đổi: team_pairs, goal_team không đổi (lưu theo agent_key); mục tiêu chạy như thường',
        crew.store.team_pair(crew.brain, crew.maker['agent_key']) == pair_before
        and crew.team(goal)['reviewer_agent_key'] == crew.reviewer['agent_key']
        and crew.g(goal).status == 'succeeded',
    )


ALL_CASES = (
    check_parse_review,
    case_t1,
    case_t2,
    case_t3,
    case_t4,
    case_t31,
    case_t32,
    case_t33,
    case_t34_t25,
    case_t35,
    case_t36,
    case_t11,
    case_t12,
    case_t13,
    case_t14,
    case_t14c,
    case_t22,
    case_t37,
    case_t38,
    case_t39_t41,
    case_t40,
    case_t59,
    case_t18,
    case_t42,
    case_t43,
    case_t44,
    case_t45,
    case_t46,
    case_t19,
    case_t10_t56,
    case_t57,
    case_t55,
    case_t58,
    case_t28,
    case_t17,
    case_t20,
    case_t21,
    case_t23,
    case_t24,
    case_t26,
    case_t27,
    case_t29,
    case_t60,
)
for case in ALL_CASES:
    case()

if failures:
    print(f'\n{len(failures)} FAIL:', failures)
    raise SystemExit(1)
print('\nOK')
