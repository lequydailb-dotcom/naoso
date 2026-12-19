"""Resonance M4: thẻ mục tiêu và các nút phản hồi mang nghĩa rõ ràng, đi qua API thật của main.py.

    python tests/run.py resonance_mvp_feedback -v

Dùng TestClient trên main.app (http://127.0.0.1:8080), kho SQLite thật, kho phiên thật và engine GIẢ. Không gọi model.
Tên test lấy theo Task M4 của resonance-00-mvp.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import dataclasses
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
from contextlib import closing
from pathlib import Path

_STATE = tempfile.mkdtemp(prefix='naota-resonance-m4-')
os.environ['NAOTA_STATE_DIR'] = _STATE

from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
import resonance as R  # noqa: E402
import resonance_store as RS  # noqa: E402

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


client = TestClient(main.app, base_url='http://127.0.0.1:8080')
BRAIN = str(Path(tempfile.mkdtemp(prefix='brain-m4-')).resolve())
OTHER = str(Path(tempfile.mkdtemp(prefix='brain-m4b-')).resolve())
KEY = main._brain_key(BRAIN)
P = RS.Principal('agent', 'naota', KEY)
OWNER = RS.Principal('owner', 'owner', KEY)
store = main._resonance_store()
import _resonance_agent as RA  # noqa: E402  - A1: Cộng hưởng bật theo trợ lý qua API của chủ dự án

RA.preapprove()  # A4: chủ dự án cho phép phạm vi ngay sau khi lập (D1); xem _resonance_agent.preapprove
# Phiên của một trợ lý (kênh agent:<slug>), như trang Cộng sự mở: /goal-requests chỉ nhận tin của phiên trợ lý đang bật.
SESSIONS = main.get_store()
SID = SESSIONS.create_session(brain=BRAIN, engine='test', model='test', channel=f'agent:{RA.SLUG}')
USER = 'Viết giúp anh ghi chú Inbox/ke-hoach.md liệt kê ba việc: gọi thợ, nộp báo cáo, mua quà. Anh sẽ duyệt.'
GOOD = '# Kế hoạch\n\n- Gọi thợ\n- Nộp báo cáo\n- Mua quà\n'
PLAN = Path(KEY) / 'Inbox' / 'ke-hoach.md'
KEEP = Path(KEY) / 'Notes' / 'giu.md'
KEEP_GUARD = {
    'description': 'Ghi chú giữ còn',
    'evaluator': 'artifact_contract',
    'params': {'path': 'Notes/giu.md'},
}


class Eng:
    """Engine việc nền giả: mỗi lượt trả `text`, nhớ prompt cuối."""

    def __init__(self, text=GOOD):
        self.text = text
        self.queries = 0
        self.max_wall_s = None
        self.last_prompt = ''

    def is_available(self):
        return True

    async def query(self, prompt):
        self.queries += 1
        self.last_prompt = prompt
        yield {'type': 'final', 'content': self.text}


class Ev:
    def __init__(self):
        self.items = {}

    def put(self, goal, action_id, text, metadata):
        evidence_id = f'ev_{len(self.items) + 1}'
        self.items[evidence_id] = {
            'text': text,
            'content_hash': hashlib.sha256(text.encode()).hexdigest(),
        }
        return evidence_id

    def valid(self, evidence_id):
        return self.items.get(evidence_id)


EV = Ev()


def deps(engine):
    return R.GoalDeps(
        engine_factory=lambda s, t: (engine, {'provider': 'fake', 'text_only': True}),
        budget=R.CallBudget(0),
        store=store,
        principal=P,
        brain_root=KEY,
        evidence=EV,
        notify=None,
    )


def no_model_deps():
    return R.GoalDeps(engine_factory=lambda s, t: (None, {}), budget=R.CallBudget(0), store=store)


def plan_criteria():
    return [
        {
            'description': 'Ghi chú có đủ ba việc',
            'evaluator': 'artifact_contract',
            'params': {
                'path': 'Inbox/ke-hoach.md',
                'must_contain': ['Gọi thợ', 'Nộp báo cáo', 'Mua quà'],
            },
        },
        {'description': 'Anh duyệt ghi chú', 'evaluator': 'human_confirmation'},
    ]


def form(mid, text, proposal, constraints=(), budget=4):
    request = {
        'principal': P,
        'brain_root': KEY,
        'session_id': SID,
        'message_id': mid,
        'user_text': text,
        'constraints': list(constraints),
        'budget_calls': budget,
        'proposal': proposal,
        **RA.ctx(store.agent(KEY, RA.SLUG)),
    }
    return asyncio.run(R.form_goal(R.message_ref(SID, mid), request, no_model_deps()))


def make_goal(criteria=None, guards=None, budget=4):
    """Mục tiêu mới cho ghi chú kế hoạch, lập từ một tin người dùng mới; file đích được dọn trước khi chạy."""
    mid = SESSIONS.append_message(SID, 'user', USER)
    proposal = {
        'understanding': 'Ghi chú kế hoạch ba việc trong Inbox',
        'relevant_quote': 'Viết giúp anh ghi chú',
        'criteria': criteria or plan_criteria(),
        'horizon': {'kind': 'review', 'at_iso': '2027-01-20T09:00:00+07:00'},
        'stage': 'delivery',
    }
    if guards:
        proposal['guards'] = guards
    goal = form(mid, USER, proposal, budget=budget)
    PLAN.unlink(missing_ok=True)
    return goal


def api(method, path, **kw):
    resp = getattr(client, method)(path, params={'brain': BRAIN}, **kw)
    try:
        return resp.status_code, resp.json()
    except Exception:  # noqa: BLE001
        return resp.status_code, {}


def card(goal_id):
    return api('get', f'/goals/{goal_id}')[1]['goal']


def feedback(goal_id, kind, revision=1, **extra):
    return api(
        'post',
        f'/goals/{goal_id}/feedback',
        json={'kind': kind, 'expected_revision': revision, **extra},
    )


def outcome(goal_id, kind, criterion_id, artifact_ref, revision=1, **extra):
    return feedback(
        goal_id, kind, revision, criterion_id=criterion_id, artifact_ref=artifact_ref, **extra
    )


def accept_human(goal_id, view, revision=1, **extra):
    """Bấm Đạt yêu cầu cho tiêu chí người dùng (tiêu chí thứ hai) trên bản đang hiện ở thẻ."""
    return outcome(
        goal_id,
        'outcome_accepted',
        view['criteria'][1]['id'],
        view['artifact_ref'],
        revision,
        **extra,
    )


def command(goal_id, name, revision=1, **extra):
    return api(
        'post',
        f'/goals/{goal_id}/commands',
        json={'command': name, 'expected_revision': revision, **extra},
    )


def drop(goal_id, field, key, revision):
    return command(goal_id, 'drop_directive', revision, field=field, key=key)


def step(goal, engine=None, kind='wake'):
    return asyncio.run(R.advance(goal.id, {'kind': kind}, deps(engine or Eng())))


def brain_revises(goal_id, revision, update, message_id, user_text=USER):
    """Bộ não sửa mục tiêu trong một lượt chat (tin `message_id`)."""
    context = {
        'message_ref': R.message_ref(SID, message_id),
        'session_id': SID,
        'message_id': message_id,
        'user_text': user_text,
    }
    return R.revise_goal(store, P, goal_id, revision, update, context)


def block_reason(goal_id):
    return store.run_state(P, goal_id)['block_reason']


def has_work_wake(goal_id):
    return any(w['kind'] == 'work' for w in store.wakes(P, goal_id))


def permission_denied(fn):
    try:
        fn()
    except PermissionError:
        return True
    return False


def switch(on):
    return api('post', '/resonance/agents/toggle', json={'slug': RA.SLUG, 'enabled': on})


# ───────────── công tắc theo brain ─────────────
def check_switches():
    # A1: không còn công tắc brain; phản hồi và lập mục tiêu đòi TRỢ LÝ sở hữu đang bật. Không có thì 404.
    code, _ = feedback('g_khong_co', 'goal_fit_confirmed')
    check('chưa có trợ lý bật: phản hồi cho mục tiêu không có trả 404, không ghi gì', code == 404)
    mid = SESSIONS.append_message(SID, 'user', USER)
    request = {'message_ref': R.message_ref(SID, mid)}
    code, _ = api('post', '/goal-requests', json=request)
    check('trợ lý của phiên chưa bật: lập mục tiêu mới trả 403', code == 403)
    code, _ = api('get', '/goals/g_khong_co')
    check('brain chưa bật Resonance: xem mục tiêu không có trả 404, không lộ gì', code == 404)
    code, body = api('post', '/resonance/settings', json={'enabled': True})
    check(
        'A1: công tắc brain cũ còn ghi được nhưng báo rõ là cũ (legacy)',
        code == 200 and body.get('enabled') is True,
    )
    code, _ = api('post', '/goal-requests', json=request)
    check('A1: công tắc brain cũ bật mà chưa có trợ lý nào: lập mục tiêu vẫn 403', code == 403)
    agents_dir = Path(BRAIN) / 'agents'
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / f'{RA.SLUG}.md').write_text(
        f'---\nname: {RA.SLUG}\n---\nTrợ lý thử\n', encoding='utf-8'
    )

    code, body = switch(True)
    agent = body.get('agent') or {}
    check(
        'bật Cộng hưởng cho trợ lý qua API: cấp mã, bật',
        code == 200
        and agent.get('enabled') is True
        and agent.get('agent_key', '').startswith('ag_'),
    )
    code, body = api('get', '/resonance/agents')
    states = [a['enabled'] for a in body.get('agents', []) if a['slug'] == RA.SLUG]
    check('đọc danh sách trợ lý trả đúng trạng thái', code == 200 and states == [True])


def check_silence_and_fit():
    # test_silence_is_unknown
    goal = make_goal()
    engine = Eng()
    step(goal, engine, 'start')
    code, body = api('get', f'/goals/{goal.id}')
    view = body.get('goal') or {}
    check(
        'test_silence_is_unknown: chưa ai xác nhận thì tiêu chí người dùng là unknown, mục tiêu chờ',
        code == 200
        and [c['verdict'] for c in view['criteria']] == ['met', 'unknown']
        and view['status'] == 'active'
        and view['block_reason'] == 'human_confirmation'
        and view['fit'] == 'unknown',
    )
    check(
        'thẻ có đủ: cách hiểu, sản phẩm, bản đang xác nhận, dòng thời gian hành động, hạn mức',
        view['understanding']
        and view['deliverable'] == 'Inbox/ke-hoach.md'
        and len(view['artifact_ref']) == 64
        and any(t['kind'] == 'work' and t['status'] == 'succeeded' for t in view['timeline'])
        and view['calls_used'] == 1
        and view['budget_calls'] == 4,
    )

    # test_goal_fit_not_outcome
    code, body = feedback(goal.id, 'goal_fit_confirmed')
    view = body.get('goal') or {}
    check(
        'test_goal_fit_not_outcome: Đúng ý chỉ xác nhận cách hiểu, KHÔNG làm sản phẩm thành đạt',
        code == 200
        and view['fit'] == 'confirmed'
        and view['criteria'][1]['verdict'] == 'unknown'
        and view['status'] == 'active',
    )
    human = view['criteria'][1]['id']
    automatic = view['criteria'][0]['id']
    code, _ = outcome(goal.id, 'outcome_accepted', automatic, view['artifact_ref'])
    check(
        'Đạt yêu cầu cho tiêu chí host kiểm tự động bị từ chối (không xác nhận tay được)',
        code == 400,
    )
    code, body = outcome(goal.id, 'outcome_accepted', human, '0' * 64)
    check(
        'Đạt yêu cầu cho bản sản phẩm khác bản đang có: 409, trả trạng thái mới',
        code == 409 and body.get('goal'),
    )
    code, body = accept_human(goal.id, view, idempotency_key='k-accept-1')
    check(
        'Đạt yêu cầu đúng tiêu chí, đúng bản: ghi nhận, hẹn đánh giá lại',
        code == 200 and not body.get('duplicate'),
    )
    code2, body2 = accept_human(goal.id, view, idempotency_key='k-accept-1')
    check('bấm lại cùng khoá: không ghi lần hai', code2 == 200 and body2.get('duplicate') is True)
    shown = body.get('goal', {})
    check(
        'thẻ hiện ngay xác nhận vừa bấm (đọc sống, đúng luật đánh giá), chưa cần đợi nhịp đánh giá',
        shown.get('criteria', [{}, {}])[1].get('verdict') == 'met'
        and shown.get('status') == 'active',
    )
    step(goal, engine)
    check(
        'sau xác nhận đúng: host đánh giá lại và kết luận thành công, không gọi model thêm',
        store.get(P, goal.id).status == 'succeeded' and engine.queries == 1,
    )


def check_old_revision_and_other_brain():
    # test_feedback_old_revision
    goal = make_goal()
    step(goal, kind='start')
    old = card(goal.id)
    update = {'relevant_quote': 'Anh sẽ duyệt', 'understanding': 'Ghi chú kế hoạch có hạn'}
    brain_revises(goal.id, 1, update, 9001)
    code, body = feedback(goal.id, 'goal_fit_confirmed')
    check(
        'test_feedback_old_revision: thẻ cũ (revision 1) không xác nhận được revision 2: 409',
        code == 409
        and body.get('goal', {}).get('revision') == 2
        and store.fit_status(OWNER, goal.id, 2) == 'unknown',
    )
    code, _ = accept_human(goal.id, old)
    check('Đạt yêu cầu từ thẻ revision cũ: 409', code == 409)

    # test_feedback_cross_brain
    switch_file = Path(OTHER) / 'Naota' / 'resonance.json'
    switch_file.parent.mkdir(parents=True, exist_ok=True)
    switch_file.write_text('{"enabled": true}', encoding='utf-8')
    resp = client.get(f'/goals/{goal.id}', params={'brain': OTHER})
    check(
        'test_feedback_cross_brain: đọc mục tiêu của brain khác qua brain này: 404',
        resp.status_code == 404,
    )
    resp = client.post(
        f'/goals/{goal.id}/feedback',
        params={'brain': OTHER},
        json={'kind': 'goal_fit_confirmed', 'expected_revision': 2},
    )
    check(
        'test_feedback_cross_brain: phản hồi chéo brain: 404, không ghi gì',
        resp.status_code == 404 and store.fit_status(OWNER, goal.id, 2) == 'unknown',
    )
    check(
        'agent không tự ghi xác nhận được (PermissionError)',
        permission_denied(lambda: store.record_feedback(P, goal.id, 2, 'goal_fit_confirmed', {})),
    )


def check_fit_rejected():
    """Chưa đúng ý: ngừng tác động cho tới khi có revision mới."""
    goal = make_goal()
    engine = Eng()
    step(goal, engine, 'start')
    feedback(goal.id, 'goal_fit_rejected', comment='Anh muốn chia theo ngày')
    step(goal, engine)
    check(
        'Chưa đúng ý: không làm thêm, không gọi model, chờ người dùng nói rõ hơn',
        engine.queries == 1 and block_reason(goal.id) == 'fit_rejected',
    )
    _code, body = command(goal.id, 'resume')
    check('Tiếp tục không vượt được Chưa đúng ý (cần nói rõ hơn)', body.get('ok') is False)
    update = {'relevant_quote': 'Anh sẽ duyệt', 'understanding': 'Ghi chú kế hoạch chia theo ngày'}
    brain_revises(goal.id, 1, update, 9002)
    step(goal, engine)
    check(
        'revision mới (người dùng nói rõ hơn) mở lại bình thường: làm bản cho revision mới rồi mới chờ duyệt',
        engine.queries == 2 and block_reason(goal.id) == 'human_confirmation',
    )


def check_outcome_rejected():
    """Cần chỉnh: làm lại kèm phản hồi; xác nhận cũ không áp cho bản mới."""
    goal = make_goal()
    engine = Eng()
    step(goal, engine, 'start')
    before = card(goal.id)
    outcome(
        goal.id,
        'outcome_rejected',
        before['criteria'][1]['id'],
        before['artifact_ref'],
        comment='Thêm ngày cho từng việc',
    )
    engine.text = GOOD + '\nNgày: thứ Hai, thứ Ba, thứ Tư\n'
    step(goal, engine)
    after = card(goal.id)
    check(
        'Cần chỉnh: làm lại một lượt, lời gửi model có lời người dùng muốn chỉnh',
        engine.queries == 2 and 'Thêm ngày cho từng việc' in engine.last_prompt,
    )
    check(
        'bản mới: xác nhận cũ không còn áp dụng, lại chờ người dùng',
        after['artifact_ref'] != before['artifact_ref']
        and after['criteria'][1]['verdict'] == 'unknown'
        and after['block_reason'] == 'human_confirmation',
    )


def check_confirmation_limits():
    """Xác nhận của người dùng không vượt được kiểm tra khách quan và guard."""
    KEEP.parent.mkdir(parents=True, exist_ok=True)
    KEEP.write_text('giữ\n', encoding='utf-8')
    goal = make_goal(guards=[dict(KEEP_GUARD)])
    step(goal, kind='start')
    view = card(goal.id)
    KEEP.unlink()
    accept_human(goal.id, view)
    step(goal)
    check(
        'Đạt yêu cầu không vượt guard: guard nhảy thì không thành công',
        store.get(P, goal.id).status == 'active' and block_reason(goal.id) == 'guard',
    )
    _code, body = command(goal.id, 'resume')
    check(
        'Tiếp tục khi guard vẫn sai: không mở lại, nói rõ vì sao',
        body.get('ok') is False and 'bảo vệ' in body.get('reason', ''),
    )
    KEEP.write_text('giữ\n', encoding='utf-8')
    _code, body = command(goal.id, 'resume')
    step(goal)
    check(
        'người dùng sửa xong rồi Tiếp tục: guard clear thì mở lại và kết luận được',
        body.get('ok') is True and store.get(P, goal.id).status == 'succeeded',
    )

    incomplete = '# Kế hoạch\n\n- Gọi thợ\n'
    goal = make_goal()
    step(goal, Eng(text=incomplete), 'start')
    view = card(goal.id)
    accept_human(goal.id, view)
    step(goal, Eng(text=incomplete))
    check(
        'Đạt yêu cầu không ghi đè kiểm tra khách quan đã thất bại',
        store.get(P, goal.id).status == 'active' and view['criteria'][0]['verdict'] == 'not_met',
    )


def check_commands():
    """Lệnh trên thẻ: tạm dừng, tiếp tục, huỷ."""
    goal = make_goal()
    _code, body = command(goal.id, 'pause', 99)
    check(
        'Tạm dừng luôn có hiệu lực, kể cả thẻ cũ',
        body.get('ok') is True and store.get(P, goal.id).paused,
    )
    engine = Eng()
    step(goal, engine, 'start')
    check('đang tạm dừng: không gọi model', engine.queries == 0)
    command(goal.id, 'resume')
    check(
        'Tiếp tục: bỏ tạm dừng và hẹn làm ngay',
        not store.get(P, goal.id).paused and has_work_wake(goal.id),
    )
    _code, body = command(goal.id, 'cancel')
    check(
        'Huỷ: mục tiêu cancelled, không còn lịch',
        body.get('ok') is True
        and store.get(P, goal.id).status == 'cancelled'
        and not store.wakes(P, goal.id),
    )
    code, _ = api('post', f'/goals/{goal.id}/commands', json={'command': 'xoa_het'})
    check('lệnh lạ: 400', code == 400)


def check_owner_drops_directives():
    """Đường có thẩm quyền: người dùng bỏ chỉ dẫn của chính mình ngay trên thẻ (M4)."""
    text = (
        'Gom giúp mình ghi chú việc tuần đến ngày 20/10/2026, cần đủ 5 việc, không xoá ghi chú cũ.'
    )
    mid = SESSIONS.append_message(SID, 'user', text)
    KEEP.write_text('giữ\n', encoding='utf-8')
    proposal = {
        'understanding': 'Ghi chú việc tuần',
        'relevant_quote': 'Gom giúp mình ghi chú việc tuần',
        'criteria': [
            {
                'description': 'Có ghi chú',
                'evaluator': 'artifact_contract',
                'params': {'path': 'Inbox/tuan.md'},
            }
        ],
        'horizon': {
            'kind': 'deadline',
            'at_iso': '2026-10-20T23:00:00+07:00',
            'from_user': True,
            'quote': 'đến ngày 20/10/2026',
        },
        'targets': [{'text': '5 việc', 'quote': 'cần đủ 5 việc'}],
        'constraints': ['không xoá ghi chú cũ'],
        'guards': [dict(KEEP_GUARD)],
        'stage': 'delivery',
    }
    goal = form(mid, text, proposal, constraints=['không xoá ghi chú cũ'])
    view = card(goal.id)
    check(
        'thẻ liệt kê chỉ dẫn người dùng bỏ được: hạn, chỉ tiêu, ràng buộc, guard',
        sorted(d['field'] for d in view['directives'])
        == ['constraint', 'deadline', 'guard', 'target'],
    )
    code, _ = drop(goal.id, 'target', '5 việc', 0)
    check(
        'bỏ chỉ dẫn từ thẻ cũ (sai revision): 409, không đổi gì',
        code == 409 and store.get(P, goal.id).revision == 1,
    )
    check(
        'agent không tự bỏ được chỉ dẫn người dùng',
        permission_denied(lambda: store.drop_directive(P, goal.id, 1, 'target', '5 việc')),
    )
    code, _ = drop(goal.id, 'target', '5 việc', 1)
    current = store.get(P, goal.id)
    reframe = [e for e in store.events(P, goal.id) if e['kind'] == 'reframe'][-1]
    check(
        'bỏ chỉ tiêu: revision mới, chỉ tiêu mất, sự kiện ghi nguồn là người dùng và quan hệ replace',
        code == 200
        and current.revision == 2
        and current.targets == ()
        and reframe['source'] == 'owner'
        and reframe['payload'].get('relation') == 'replace'
        and reframe['by'].startswith('owner'),
    )
    drop(goal.id, 'deadline', '', 2)
    horizon = store.get(P, goal.id).horizon
    check(
        'bỏ hạn chót: chân trời thành mốc xem lại, không còn là hạn của người dùng',
        horizon['kind'] == 'review' and horizon['from_user'] is False,
    )
    drop(goal.id, 'constraint', 'không xoá ghi chú cũ', 3)
    current = store.get(P, goal.id)
    check(
        'bỏ ràng buộc: ràng buộc mất khỏi khung và khỏi danh sách ràng buộc người dùng của kho',
        current.constraints == () and current.revision == 4,
    )
    update = {'relevant_quote': 'Gom giúp mình', 'understanding': 'Ghi chú việc tuần gọn'}
    revised, _, _ = brain_revises(goal.id, 4, update, 9100, user_text=text)
    check(
        'sau khi người dùng bỏ ràng buộc, bộ não cập nhật cách hiểu mà không bị kho đòi lại ràng buộc đó',
        revised.revision == 5 and revised.constraints == (),
    )
    KEEP.unlink()
    step(goal)
    check('guard nhảy thì mục tiêu dừng', block_reason(goal.id) == 'guard')
    code, _ = drop(goal.id, 'guard', 'gd1', 5)
    check(
        'người dùng bỏ guard đang chặn: mở chặn, có lịch làm tiếp, guard mất khỏi khung',
        code == 200
        and block_reason(goal.id) == ''
        and store.get(P, goal.id).guards == ()
        and has_work_wake(goal.id),
    )
    code, _ = drop(goal.id, 'target', 'không có', 6)
    check('bỏ chỉ dẫn không tồn tại: 400', code == 400)


check_switches()
check_silence_and_fit()
check_old_revision_and_other_brain()
check_fit_rejected()
check_outcome_rejected()
check_confirmation_limits()
check_commands()
check_owner_drops_directives()


# ───────────── test_reload_keeps_goal_action_links + test_report_replay_same_mid ─────────────
def assistant_messages(sid):
    return [m for m in SESSIONS.get_messages(sid) if m['role'] == 'assistant']


def goal_blocks(messages):
    return [b for m in messages for b in R.parse_goal_blocks(m['content'] or '')]


def check_report_replay():
    goal = make_goal(
        criteria=[
            {
                'description': 'Ghi chú có đủ ba việc',
                'evaluator': 'artifact_contract',
                'params': {'path': 'Inbox/ke-hoach.md', 'must_contain': ['Gọi thợ']},
            }
        ]
    )
    step(goal, kind='start')
    sent = []

    async def capture_ok(owner_chat, text, **kw):
        sent.append(owner_chat)
        sid = owner_chat[len(main.WEB_CHAT_PREFIX) :]
        await main.push_to_chat(sid, text, card=kw.get('card', ''))
        return True, ''

    real_notify = main._notify_owner
    main._notify_owner = capture_ok
    real_mark = store.outbox_mark_delivered
    row_id = [
        r['id']
        for r in store.outbox_pending()
        if r['goal_id'] == goal.id and r['kind'] in R.NOTIFY_KINDS
    ][0]

    def mark_dies_after_save(outbox_id):
        # Tin của mục tiêu này đã LƯU vào kho phiên (push_to_chat), rồi tiến trình chết trước khi đánh dấu outbox.
        if outbox_id == row_id:
            raise RuntimeError('chết giữa hai kho')
        return real_mark(outbox_id)

    def drain():
        asyncio.run(R.drain_outbox(store, main._resonance_notify, already=main._resonance_reported))

    store.outbox_mark_delivered = mark_dies_after_save
    try:
        try:
            drain()
        except RuntimeError:
            pass
    finally:
        store.outbox_mark_delivered = real_mark
    saved_first = [
        m for m in SESSIONS.get_messages(SID) if f'outbox:{row_id}' in (m['content'] or '')
    ]
    drain()
    main._notify_owner = real_notify
    messages = assistant_messages(SID)
    cards = [b for b in goal_blocks(messages) if b['goal_id'] == goal.id]
    reports = [
        b.get('report') for b in goal_blocks(messages) if b.get('report', '').startswith('outbox:')
    ]
    check(
        'test_report_replay_same_mid: chết giữa lưu tin và đánh dấu outbox thì nhịp sau KHÔNG gửi lần hai',
        len(saved_first) >= 1
        and len([c for c in cards if c.get('report', '').startswith('outbox:')]) == 1
        and len(reports) == len(set(reports))
        and not store.outbox_pending(),
    )
    check(
        'tin báo lưu trong kho phiên mang thẻ mục tiêu (khối NAOTA_RESONANCE) có goal_id và revision',
        cards and cards[0]['revision'] == 1,
    )
    code, body = api('get', f"/goals/{cards[0]['goal_id']}")
    timeline = body['goal']['timeline'] if code == 200 else []
    check(
        'test_reload_keeps_goal_action_links: sau F5 đọc lại tin, thẻ lấy lại được mục tiêu và các hành động của nó',
        code == 200
        and any(t['kind'] == 'work' for t in timeline)
        and any(t['kind'] == 'publish' for t in timeline),
    )
    check(
        'khối thẻ không lọt qua kênh chữ (bị bóc như khối điều khiển khác)',
        'NAOTA_RESONANCE' not in main.channel_context.strip_control_blocks(messages[-1]['content']),
    )
    check(
        'push_to_chat chỉ nhận đúng khuôn khối thẻ, chuỗi tuỳ ý không lọt vào kho phiên',
        not asyncio.run(main.push_to_chat(SID, 'x', card='<script>'))
        or '<script>' not in SESSIONS.get_messages(SID)[-1]['content'],
    )


check_report_replay()


# ───────────── POST /goal-requests ─────────────
class Framer:
    """Bộ lập mục tiêu giả: trả một đề xuất JSON cố định."""

    max_wall_s = None

    def is_available(self):
        return True

    async def query(self, prompt):
        yield {
            'type': 'final',
            'content': '{"understanding": "Gom ghi chú mới trong Inbox mỗi tuần", '
            '"criteria": [{"description": "Có bản gom", "evaluator": "artifact_contract", '
            '"params": {"path": "Inbox/gom.md"}}], "relevant_quote": "gom ghi chú mới", '
            '"horizon": {"kind": "maintain"}}',
        }


def request_goal(mid):
    return api('post', '/goal-requests', json={'message_ref': R.message_ref(SID, mid)})


def check_goal_requests():
    mid = SESSIONS.append_message(
        SID, 'user', 'Theo dõi giúp anh thư mục Inbox, gom ghi chú mới mỗi tuần.'
    )
    real_engine = main._resonance_engine
    main._resonance_engine = lambda s, t='resonance': (
        Framer(),
        {'provider': 'fake', 'text_only': True},
    )
    try:
        code, body = request_goal(mid)
        code2, body2 = request_goal(mid)
    finally:
        main._resonance_engine = real_engine
    check(
        'goal-requests: lập mục tiêu từ tin của người dùng (một lượt bộ lập mục tiêu)',
        code == 200 and body['goal']['understanding'] == 'Gom ghi chú mới trong Inbox mỗi tuần',
    )
    check(
        'goal-requests: cùng tin gửi lại trả đúng mục tiêu cũ',
        code2 == 200 and body2['goal']['goal_id'] == body['goal']['goal_id'],
    )
    reply = SESSIONS.append_message(SID, 'assistant', 'Đây là câu trả lời của Naota.')
    code, _ = request_goal(reply)
    check('goal-requests: tin của trợ lý không lập được mục tiêu', code == 400)


check_goal_requests()


# ───────────── Review M4 vòng 1: năm lỗi, nay là hành vi mong đợi ─────────────
def sha_of(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_artifact_ref_is_disk_bytes():
    """P1-1: artifact_ref là bytes của file người dùng đang xem, không phải hash trong receipt."""
    goal = make_goal()
    engine = Eng()
    step(goal, engine, 'start')
    view = card(goal.id)
    check(
        'P1-1: artifact_ref trên thẻ đúng bằng sha256 bytes hiện tại của file sản phẩm',
        view['artifact_ref'] == sha_of(PLAN),
    )
    code, _ = accept_human(goal.id, view)
    PLAN.write_text(
        GOOD + '\nSửa tay sau khi duyệt, chưa ai duyệt bản này.\n', encoding='utf-8', newline='\n'
    )
    edited = card(goal.id)
    step(goal, engine)
    check(
        'P1-1: file đổi sau khi duyệt thì thẻ đổi artifact_ref, xác nhận cũ thành unknown, mục tiêu KHÔNG thành công',
        code == 200
        and edited['artifact_ref'] == sha_of(PLAN) != view['artifact_ref']
        and edited['criteria'][1]['verdict'] == 'unknown'
        and store.get(P, goal.id).status == 'active',
    )

    goal = make_goal()
    step(goal, kind='start')
    view = card(goal.id)
    PLAN.write_text(GOOD + '\nBản thay thế chưa duyệt.\n', encoding='utf-8', newline='\n')
    code, body = accept_human(goal.id, view)
    human = view['criteria'][1]['id']
    check(
        'P1-1: thẻ cũ (bản trước khi file đổi) bấm Đạt yêu cầu: 409, trả artifact_ref mới, không ghi xác nhận',
        code == 409
        and body.get('goal', {}).get('artifact_ref') == sha_of(PLAN)
        and not store.confirmation(OWNER, goal.id, 1, human),
    )
    code, _ = outcome(goal.id, 'outcome_accepted', human, body['goal']['artifact_ref'])
    step(goal)
    check(
        'P1-1: duyệt đúng bản đang có trên đĩa thì kết luận thành công',
        code == 200 and store.get(P, goal.id).status == 'succeeded',
    )

    goal = make_goal()
    step(goal, kind='start')
    update = {'relevant_quote': 'Anh sẽ duyệt', 'understanding': 'Ghi chú kế hoạch bản hai'}
    brain_revises(goal.id, 1, update, 9201)
    view = card(goal.id)
    code, _ = outcome(goal.id, 'outcome_accepted', view['criteria'][1]['id'], sha_of(PLAN), 2)
    check(
        'P1-1: revision mới chưa có lượt làm thì không có bản để duyệt (file trên đĩa là của cách hiểu cũ)',
        view['artifact_ref'] == '' and code == 400,
    )


def click_fit(goal_id, kinds):
    """Bấm lần lượt các nút Đúng ý / Chưa đúng ý, mỗi lần bấm một khoá; trả kết quả của lần bấm cuối."""
    result = None
    for index, kind in enumerate(kinds):
        result = feedback(goal_id, kind, idempotency_key=f'{goal_id}:1:click{index}')
    return result


def check_each_click_has_own_key():
    """P1-2: mỗi lần bấm mang một khoá; chỉ gửi lại cùng khoá mới là trùng."""
    goal = make_goal()
    code, body = click_fit(
        goal.id, ('goal_fit_rejected', 'goal_fit_confirmed', 'goal_fit_rejected')
    )
    check(
        'P1-2: Chưa đúng ý -> Đúng ý -> Chưa đúng ý: lần bấm cuối được ghi, trạng thái là Chưa đúng ý',
        code == 200
        and not body.get('duplicate')
        and store.fit_status(OWNER, goal.id, 1) == 'rejected',
    )
    _code, body = feedback(goal.id, 'goal_fit_rejected', idempotency_key=f'{goal.id}:1:click2')
    check(
        'P1-2: gửi lại đúng lần bấm cuối (mạng chập chờn): trùng, không ghi lần hai',
        body.get('duplicate') is True and store.fit_status(OWNER, goal.id, 1) == 'rejected',
    )
    goal = make_goal()
    click_fit(goal.id, ('goal_fit_confirmed', 'goal_fit_rejected', 'goal_fit_confirmed'))
    check(
        'P1-2: thứ tự ngược lại (Đúng ý -> Chưa đúng ý -> Đúng ý) cũng lấy đúng lần bấm cuối',
        store.fit_status(OWNER, goal.id, 1) == 'confirmed',
    )


def note_guard(description, path):
    return {'description': description, 'evaluator': 'artifact_contract', 'params': {'path': path}}


def guard_ids(goal_id):
    return [g['id'] for g in store.get(P, goal_id).guards]


def check_guard_ids():
    """P1-3: id guard không được tái dùng sau khi bỏ; dữ liệu cũ có id trùng thì từ chối, không xoá cả hai."""
    guards = [
        note_guard('Giữ ghi chú một', 'Notes/mot.md'),
        note_guard('Giữ ghi chú hai', 'Notes/hai.md'),
    ]
    goal = make_goal(guards=guards)
    check('P1-3: guard đầu tiên cấp gd1, gd2', guard_ids(goal.id) == ['gd1', 'gd2'])
    code, _ = drop(goal.id, 'guard', 'gd1', 1)
    current = store.get(P, goal.id)
    update = {
        'relevant_quote': 'Anh sẽ duyệt',
        'guards': [dict(g) for g in current.guards] + [note_guard('Giữ ghi chú ba', 'Notes/ba.md')],
    }
    brain_revises(goal.id, current.revision, update, 9202)
    check(
        'P1-3: bỏ gd1 rồi thêm guard mới: id mới là gd3, không trùng gd2',
        code == 200 and guard_ids(goal.id) == ['gd2', 'gd3'],
    )
    code, _ = drop(goal.id, 'guard', 'gd3', store.get(P, goal.id).revision)
    check('P1-3: bỏ gd3 chỉ bỏ đúng gd3', code == 200 and guard_ids(goal.id) == ['gd2'])
    current = store.get(P, goal.id)
    with closing(store._conn()) as conn:
        row = conn.execute(
            'SELECT frame_json FROM goal_revisions WHERE goal_id=? AND revision=?',
            (goal.id, current.revision),
        ).fetchone()
        frame = json.loads(row['frame_json'])
        first = frame['guards'][0]
        frame['guards'] = [dict(first), {**first, 'description': 'Bản ghi cũ cùng id'}]
        conn.execute(
            'UPDATE goal_revisions SET frame_json=? WHERE goal_id=? AND revision=?',
            (json.dumps(frame, ensure_ascii=False), goal.id, current.revision),
        )
    code, _ = drop(goal.id, 'guard', 'gd2', current.revision)
    check(
        'P1-3: dữ liệu cũ có hai guard cùng id: lệnh bỏ bị từ chối (400), không xoá mục nào',
        code == 400
        and len(store.get(P, goal.id).guards) == 2
        and store.get(P, goal.id).revision == current.revision,
    )


def check_switched_off_agent():
    """P2-1: tắt Resonance không chặn người dùng xem, tạm dừng hay huỷ."""
    paused_goal = make_goal()
    cancelled_goal = make_goal()
    switch(False)
    code_get, _ = api('get', f'/goals/{paused_goal.id}')
    code_list, _ = api('get', '/resonance/goals')
    code_pause, _ = command(paused_goal.id, 'pause')
    code_cancel, _ = command(cancelled_goal.id, 'cancel')
    code_feedback, _ = feedback(paused_goal.id, 'goal_fit_confirmed')
    engine = Eng()
    step(paused_goal, engine)
    check(
        'P2-1: Resonance tắt: xem thẻ và danh sách vẫn được (200)',
        code_get == 200 and code_list == 200,
    )
    check(
        'P2-1: Resonance tắt: Tạm dừng và Huỷ vẫn có hiệu lực',
        code_pause == 200
        and store.get(P, paused_goal.id).paused
        and code_cancel == 200
        and store.get(P, cancelled_goal.id).status == 'cancelled',
    )
    check(
        'P2-1: Resonance tắt: phản hồi vẫn 403, và mục tiêu không chạy',
        code_feedback == 403 and engine.queries == 0,
    )
    switch(True)
    step(paused_goal, engine)
    check(
        'P2-1: bật lại: mục tiêu đã tạm dừng vẫn đứng yên, mục tiêu đã huỷ vẫn huỷ',
        engine.queries == 0
        and store.get(P, paused_goal.id).paused
        and store.get(P, cancelled_goal.id).status == 'cancelled',
    )


def new_plain_session():
    return SESSIONS.get_or_create(None, brain=BRAIN, engine='test', model='test')


def pending_blocked_row(goal, idem):
    store.notice(P, goal.id, 'goal.blocked', {'code': 'budget'}, idem=idem)
    return [
        r
        for r in store.outbox_pending(500)
        if r['goal_id'] == goal.id and r['kind'] == 'goal.blocked'
    ][0]


def in_session(goal, sid):
    return dataclasses.replace(goal, session_id=sid)


def reported(goal_id, sid, key):
    return main._resonance_reported(in_session(store.get(P, goal_id), sid), key)


def still_pending(row):
    return any(r['id'] == row['id'] for r in store.outbox_pending(500))


def drain_into(sid):
    """Chạy drain_outbox đẩy tin vào phiên `sid`; trả các loại tin đã gửi."""
    sent_kinds = []

    async def notify(goal, kind, text, card=''):
        sent_kinds.append(kind)
        return await main.push_to_chat(sid, text, card=card)

    asyncio.run(
        R.drain_outbox(
            store,
            notify,
            already=lambda goal, key: main._resonance_reported(in_session(goal, sid), key),
        )
    )
    return sent_kinds


def real_reports(sid, key):
    return [
        m
        for m in assistant_messages(sid)
        if any(b.get('report') == key for b in R.parse_goal_blocks(m.get('content') or ''))
    ]


def fill_session(sid, count):
    for index in range(count):
        SESSIONS.append_message(sid, 'user', f'Tin sau {index}')


def check_report_key_whole_session():
    """P2-2: khoá báo cáo được tìm trên toàn bộ phiên, không giới hạn 300 tin."""
    goal = make_goal()
    sid = new_plain_session()
    row = pending_blocked_row(goal, 'review-p22')
    key = f"outbox:{row['id']}"
    asyncio.run(main.push_to_chat(sid, 'Đã báo', card=R.goal_block(goal.id, 1, report=key)))
    fill_session(sid, 350)
    check(
        'P2-2: báo cáo đã lưu, sau đó 350 tin khác: vẫn nhận ra là đã báo',
        reported(goal.id, sid, key),
    )
    check(
        'P2-2: khoá báo cáo khác (chưa lưu) không bị nhận nhầm',
        not reported(goal.id, sid, f"outbox:{row['id'] + 100000}"),
    )
    drain_into(sid)
    copies = [
        m
        for m in SESSIONS.get_messages(sid)
        if any(b.get('report') == key for b in R.parse_goal_blocks(m.get('content') or ''))
    ]
    check(
        'P2-2: nhịp đối soát sau đó không gửi lại báo cáo cũ',
        len(copies) == 1 and not still_pending(row),
    )


check_artifact_ref_is_disk_bytes()
check_each_click_has_own_key()
check_guard_ids()
check_switched_off_agent()
check_report_key_whole_session()


# ───────────── Review M4 vòng 2: chuỗi khoá trong lời chat không phải bằng chứng đã gửi ─────────────
# Bằng chứng duy nhất là biên nhận report_receipts do push_to_chat ghi cùng giao dịch với tin báo cáo.
def check_quoted_key_is_not_receipt():
    """1. Lời chat thường trích JSON có cùng khoá, không có khối báo cáo."""
    goal = make_goal()
    sid = new_plain_session()
    row = pending_blocked_row(goal, 'r2-quote')
    key = f"outbox:{row['id']}"
    SESSIONS.append_message(sid, 'assistant', 'Ví dụ trường JSON: ' + json.dumps({'report': key}))
    check(
        'vòng 2: lời chat trích JSON cùng khoá KHÔNG tính là đã gửi',
        reported(goal.id, sid, key) is False,
    )
    sent = drain_into(sid)
    check(
        'vòng 2: drain vẫn gửi và lưu báo cáo thật, đánh dấu đúng dòng outbox',
        sent == ['goal.blocked'] and len(real_reports(sid, key)) == 1 and not still_pending(row),
    )
    check(
        'vòng 2: báo cáo thật vừa gửi có biên nhận, nhịp sau nhận ra là đã gửi',
        reported(goal.id, sid, key),
    )


def check_lookalike_blocks():
    """2. Khối hỏng, khoá khác, khối của mục tiêu khác, và cả khối hợp lệ do model tự viết (không qua host)."""
    goal = make_goal()
    other_goal = make_goal()
    sid = new_plain_session()
    row = pending_blocked_row(goal, 'r2-neg')
    key = f"outbox:{row['id']}"
    lookalikes = (
        '<!-- NAOTA_RESONANCE: {"goal_id": "' + goal.id + '", "report": "' + key + '", -->',
        R.goal_block(goal.id, 1, report=key + '9'),
        R.goal_block(other_goal.id, 1, report=key),
        'Model chép lại tin cũ:\n' + R.goal_block(goal.id, 1, report=key),
    )
    for text in lookalikes:
        SESSIONS.append_message(sid, 'assistant', text)
    asyncio.run(
        main.push_to_chat(
            sid, 'Báo của mục tiêu khác', card=R.goal_block(other_goal.id, 1, report=key)
        )
    )
    check(
        'vòng 2: khối hỏng, khoá khác, khối của mục tiêu khác, khối model tự viết: không cái nào tính là đã gửi',
        reported(goal.id, sid, key) is False,
    )
    check(
        'vòng 2: kho phiên tra biên nhận theo đúng mục tiêu (cùng khoá, khác mục tiêu thì không trả)',
        SESSIONS.report_receipt(sid, key, goal.id) is None
        and SESSIONS.report_receipt(sid, key, other_goal.id) is not None,
    )
    check(
        'vòng 2: biên nhận gắn đúng mục tiêu: mục tiêu kia là đã gửi, mục tiêu này thì không',
        reported(other_goal.id, sid, key) is True,
    )
    sent = drain_into(sid)
    check(
        'vòng 2: sau các ca âm, drain vẫn gửi báo cáo thật cho đúng mục tiêu, có biên nhận riêng của mục tiêu này',
        'goal.blocked' in sent and reported(goal.id, sid, key) is True,
    )


def check_lookalike_before_real_report():
    """3. Tin thường có chuỗi trùng nằm TRƯỚC tin báo cáo thật: vẫn nhận ra tin thật, không phát lại."""
    goal = make_goal()
    sid = new_plain_session()
    row = pending_blocked_row(goal, 'r2-before')
    key = f"outbox:{row['id']}"
    SESSIONS.append_message(sid, 'assistant', 'Nhật ký: ' + json.dumps({'report': key}))
    asyncio.run(main.push_to_chat(sid, 'Đã báo', card=R.goal_block(goal.id, 1, report=key)))
    fill_session(sid, 320)
    sent = drain_into(sid)
    check(
        'vòng 2: chuỗi trùng đứng trước tin thật, thêm 320 tin sau: nhận ra tin thật, không gửi lại',
        sent == [] and len(real_reports(sid, key)) == 1 and not still_pending(row),
    )


check_quoted_key_is_not_receipt()
check_lookalike_blocks()
check_lookalike_before_real_report()


# ───────────── Review e2e P1-1: trần chung tính cả bộ lập mục tiêu (POST /goal-requests) ─────────────
def total_calls():
    conn = sqlite3.connect(str(main._resonance_store().path))
    used = int(conn.execute('SELECT COALESCE(SUM(calls_used),0) FROM goals').fetchone()[0])
    used += int(conn.execute("SELECT COUNT(*) FROM call_ledger WHERE status='used'").fetchone()[0])
    conn.close()
    return used


class CountFramer(Framer):
    """Bộ lập giả có đếm lượt; `fail` thì trả khung lỗi thay cho đề xuất."""

    def __init__(self, fail=False):
        self.queries = 0
        self.fail = fail

    async def query(self, prompt):
        self.queries += 1
        if self.fail:
            yield {'type': 'error', 'content': 'framer lỗi mô phỏng'}
            return
        async for event in Framer.query(self, prompt):
            yield event


def request_with(text, framer=None, blocked=False):
    """Gửi /goal-requests cho một tin người dùng mới, với bộ lập `framer` (hoặc engine bị chặn)."""
    mid = SESSIONS.append_message(SID, 'user', text)
    real_engine = main._resonance_engine
    if blocked:
        main._resonance_engine = lambda s_, t='resonance': (None, {'blocked': 'chặn'})
    else:
        main._resonance_engine = lambda s_, t='resonance': (
            framer,
            {'provider': 'fake', 'text_only': True},
        )
    try:
        return request_goal(mid)
    finally:
        main._resonance_engine = real_engine


def set_ceiling(value):
    os.environ['NAOTA_RESONANCE_CALL_CEILING'] = str(value)


def leave_one_call():
    set_ceiling(total_calls() + 1)


ASK_INBOX = 'Theo dõi giúp anh thư mục Inbox, gom ghi chú mới mỗi tuần'


def check_shared_ceiling():
    set_ceiling(0)
    framer = CountFramer()
    code, _ = request_with(f'{ASK_INBOX} (trần 0).', framer)
    check(
        'e2e P1-1: trần 0 chặn bộ lập mục tiêu TRƯỚC khi gọi engine',
        code == 400 and framer.queries == 0,
    )
    leave_one_call()
    first, second = CountFramer(), CountFramer()
    code1, _ = request_with(f'{ASK_INBOX} (lượt 1).', first)
    code2, _ = request_with(f'{ASK_INBOX} (lượt 2).', second)
    check(
        'e2e P1-1: trong trần gọi đúng một lần và được ghi vào sổ bền; lượt kế bị chặn trước khi gọi',
        code1 == 200 and first.queries == 1 and code2 == 400 and second.queries == 0,
    )
    main._RESONANCE_STORE = None  # mô phỏng khởi động lại: kho mở mới
    framer = CountFramer()
    code, _ = request_with(f'{ASK_INBOX} (sau khởi động lại).', framer)
    check('e2e P1-1: mở lại kho vẫn chặn bộ lập mục tiêu', code == 400 and framer.queries == 0)
    leave_one_call()
    before = total_calls()
    failing = CountFramer(fail=True)
    code, _ = request_with(f'{ASK_INBOX} (framer lỗi).', failing)
    check(
        'e2e P1-1: framer đã gọi mà lỗi vẫn bị tính vào trần',
        code == 400 and failing.queries == 1 and total_calls() == before + 1,
    )
    leave_one_call()
    before = total_calls()
    code, _ = request_with(f'{ASK_INBOX} (engine bị chặn).', blocked=True)
    check(
        'e2e P1-1: engine bị chặn trước khi gọi thì hoàn chỗ trong sổ',
        code == 400 and total_calls() == before,
    )
    leave_one_call()
    reopened = main._resonance_store()
    granted = []
    workers = [
        threading.Thread(
            target=lambda: granted.append(reopened.reserve_ledger_call(P, 'framer', 'dong-thoi'))
        )
        for _ in range(6)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    check(
        'e2e P1-1: sáu yêu cầu giữ chỗ đồng thời với trần còn một: đúng một qua',
        len([x for x in granted if x is not None]) == 1,
    )
    del os.environ['NAOTA_RESONANCE_CALL_CEILING']


check_shared_ceiling()

if failures:
    print(f'\n{len(failures)} FAIL:', failures)
    sys.exit(1)
print('\nOK')
