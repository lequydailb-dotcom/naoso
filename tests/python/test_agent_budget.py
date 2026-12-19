"""Daily cap on self-started turns per assistant (`agent_daily_calls`, design section 9).

    python tests/run.py agent_budget -v

Uses a real throwaway store and the real shared call ledger. The route half goes through main.py
with every real engine builder replaced by one that fails at once, so no model is ever called.
What is covered:
- the default is 6 and only the owner may change it (unlimited included); leader and learning
  turns cannot raise it;
- priority order, and the 2 turns held back for reaction_review / related_review (scans,
  proactive turns and self review never touch the held part);
- counting from the shared ledger: refunded turns do not count, team batch judging does not
  count, judging a proactive message in a private chat does;
- a new day starts the count again, and a reason that waited on the cap gets one turn a day at
  most (no catch-up burst);
- the `agent_daily_calls` row of the T1 limits table (owner group, unlimited allowed) and the
  route `POST /agents/{slug}/budget`.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import itertools
import os
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-budget-')
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
WORK_DIR = Path(tempfile.mkdtemp(prefix='naota-budget-w-'))

import agent_budget as AB  # noqa: E402
import agent_ledger as ALG  # noqa: E402
import resonance_store as RS  # noqa: E402

failures = []


def check(label, passed, detail=''):
    if passed:
        print('ok   ' + label)
        return
    suffix = f'  {str(detail)[:400]}' if detail else ''
    print('FAIL ' + label + suffix)
    failures.append(label)


def fails_with(action, error_type):
    """True only when `action` raises `error_type`; any other outcome counts as a miss."""
    try:
        action()
    except error_type:
        return True
    except Exception:  # noqa: BLE001
        return False
    return False


DAY = 86400
store = RS.GoalStore(WORK_DIR / 'resonance.sqlite3')
ledger = ALG.CallLedger(store)
MAIN_AGENT = 'ag_budget'
_today = time.localtime()
NOON = time.mktime((_today.tm_year, _today.tm_mon, _today.tm_mday, 12, 0, 0, 0, 0, -1))
_turn_serials = itertools.count(1)


def record_turn(purpose, at=NOON, ctx=f'dm:{MAIN_AGENT}', key=MAIN_AGENT, status='ok', ref=None):
    """Write one finished (or refunded) turn into the shared ledger and return its id."""
    serial = next(_turn_serials)
    call_id = ledger.reserve(
        purpose=purpose,
        reason_ref=ref or f't:{serial}',
        agent_key=key,
        context_ref=ctx,
        obligation=False,
        now=at,
    )
    if status == 'refunded':
        ledger.refund(call_id, now=at)
        return call_id
    ledger.mark_engine(call_id, now=at)
    ledger.settle(call_id, status, now=at)
    return call_id


def allowed(purpose, at=NOON, **extra):
    return AB.try_spend(MAIN_AGENT, purpose, at, store=store, **extra)


def scans_and_reserved_turns():
    check(
        'mặc định 6 lượt mỗi ngày',
        AB.get_cap(store, MAIN_AGENT) == 6 and AB.usage(store, MAIN_AGENT, NOON)['left'] == 6,
    )
    for turn in range(1, 5):
        check(f'quét lượt {turn}/4: được', allowed('scan')[0])
        record_turn('scan')
    check(
        'quét không dùng 2 lượt giữ: lượt thứ 5 bị chặn',
        allowed('scan') == (False, 'agent_daily_calls'),
    )
    blocked_kinds = ('proactive', 'review', 'wait_unblocked', 'proactive_judge')
    check(
        'chủ động / tự rà soát / gỡ chờ / phán xử tin chủ động cũng không dùng phần giữ',
        not any(allowed(kind)[0] for kind in blocked_kinds),
    )
    check('xem xét reaction dùng được phần giữ', allowed('reaction_review')[0])
    record_turn('reaction_review')
    check('xem xét liên quan dùng được phần giữ', allowed('related_review')[0])
    record_turn('reaction_review')
    check(
        'hết 6: mọi loại bị chặn',
        not allowed('reaction_review')[0] and not allowed('scan')[0],
    )
    summary = AB.usage(store, MAIN_AGENT, NOON)
    check(
        'usage: đã dùng 6, phần giữ đã dùng 2, theo mục đích',
        summary['used'] == 6
        and summary['reserved_used'] == 2
        and summary['by_purpose'] == {'scan': 4, 'reaction_review': 2},
        summary,
    )
    check('qua ngày: đếm lại từ đầu', allowed('scan', at=NOON + DAY)[0])


def ledger_counting():
    """Only some ledger rows belong to an assistant's own daily count."""
    other = 'ag_two'
    record_turn('scan', key=other, status='refunded')
    # A team judging batch goes to judge_daily, not to this cap.
    record_turn('judge_batch', key='', ctx='team:x')
    # Unblocking inside a team through the team batch: not counted here either.
    record_turn('judge_batch', key=other, ctx='team:x')
    # Judging a proactive message in the private chat: counted.
    record_turn('judge_batch', key=other, ctx=f'dm:{other}')
    # A duty turn (answering in the team) is never counted.
    record_turn('reply', key=other, ctx='team:x')
    reason_id = ALG.WakeReasons(store).add_source(other, 'team:x', 'related_review', 'msg:team:1')
    record_turn('judge_batch', key=other, ctx=f'dm:{other}', ref=f'wr:{reason_id}')
    summary = AB.usage(store, other, NOON)
    check(
        'lượt hoàn, lô của nhóm, lượt nghĩa vụ không tính; phán xử chat riêng tính; lý do related_review vào phần giữ',
        summary['used'] == 2
        and summary['by_purpose'] == {'proactive_judge': 1, 'related_review': 1}
        and summary['reserved_used'] == 1,
        summary,
    )


def who_may_change_the_cap():
    check(
        'trưởng nhóm / học không đổi được trần',
        fails_with(lambda: AB.set_cap(store, MAIN_AGENT, 20, by='leader'), PermissionError)
        and fails_with(lambda: AB.set_cap(store, MAIN_AGENT, 20, by='review'), PermissionError)
        and AB.get_cap(store, MAIN_AGENT) == 6,
    )
    check(
        'giá trị hỏng: từ chối',
        all(
            fails_with(lambda bad=bad: AB.set_cap(store, MAIN_AGENT, bad), ValueError)
            for bad in (-1, 'abc', 999)
        ),
    )
    AB.set_cap(store, MAIN_AGENT, 'unlimited')
    check(
        'Không giới hạn: get_cap None, mọi loại được',
        AB.get_cap(store, MAIN_AGENT) is None
        and allowed('scan')[0]
        and AB.usage(store, MAIN_AGENT, NOON)['left'] is None,
    )
    AB.set_cap(store, MAIN_AGENT, 8)
    check(
        'chủ nâng lên 8: quét dùng tới 8 - phần giữ còn lại (đã dùng đủ 2 giữ nên tới 8)',
        allowed('scan')[0],
    )
    AB.set_cap(store, MAIN_AGENT, 1)
    later = NOON + 3 * DAY
    check(
        'trần nhỏ hơn phần giữ: quét không bao giờ chạy, xem xét vẫn theo trần',
        not allowed('scan', at=later)[0] and allowed('reaction_review', at=later)[0],
    )
    AB.set_cap(store, MAIN_AGENT, 6)


def waited_reason_gets_one_turn_a_day():
    agent = 'ag_three'

    def attempt(at, reason):
        return AB.try_spend(agent, 'reaction_review', at, store=store, reason_ref=reason)

    AB.set_cap(store, agent, 0)
    check('hết hạn mức ghi lý do đã chờ', attempt(NOON, 'wr:77') == (False, 'agent_daily_calls'))
    AB.set_cap(store, agent, 6)
    next_day = NOON + DAY
    check('ngày sau: lý do đã chờ được một lượt', attempt(next_day, 'wr:77')[0])
    ledger.reserve(
        purpose='reaction_review',
        reason_ref='wr:77',
        agent_key=agent,
        context_ref=f'dm:{agent}',
        now=next_day,
    )
    latest = ledger.rows(reason_ref='wr:77')[-1]['id']
    ledger.mark_engine(latest, now=next_day)
    ledger.settle(latest, 'error', now=next_day)
    check(
        'ngày sau: lượt thứ hai cho cùng lý do bị chặn (backlog_once)',
        attempt(next_day + 60, 'wr:77') == (False, 'backlog_once'),
    )
    check('lý do khác không bị ảnh hưởng', attempt(next_day + 60, 'wr:78')[0])
    check('ngày sau nữa: lại được một lượt', attempt(next_day + DAY, 'wr:77')[0])


def priority_order():
    codes = {
        3: 'proactive_due',
        2: 'wait_unblocked',
        5: 'reaction_review',
        1: 'related_review',
        4: 'reaction_review',
    }
    ordered = AB.sort_by_priority([{'id': ident, 'code': code} for ident, code in codes.items()])
    check(
        'ưu tiên reaction_review > related_review > wait_unblocked > chủ động',
        [item['id'] for item in ordered] == [4, 5, 1, 2, 3],
    )


def default_store_wiring():
    # With no store wired nothing self-started can run yet, so the gate lets everything through.
    AB.wire(None)
    check('chưa nối kho: cho qua', AB.try_spend('x', 'scan') == (True, ''))
    AB.wire(lambda: store)
    check(
        'đã nối kho: dùng kho mặc định',
        AB.try_spend(MAIN_AGENT, 'scan', NOON) == (False, 'agent_daily_calls'),
    )


def limits_table_row():
    import sessions
    import task_store
    import team_runner as TR
    import team_store

    def no_engine(*_args):
        raise AssertionError('không engine')

    chats = sessions.SessionStore(db_path=WORK_DIR / 'chat.db')
    teams = team_store.TeamStore(WORK_DIR / 'team.sqlite3')
    runner = TR.TeamRunner(
        teams=teams,
        tasks=task_store.TaskStore(WORK_DIR / 'k.sqlite3'),
        sessions=chats,
        engine_for=no_engine,
        agent_info=lambda root, k: None,
    )
    team_id = team_store.new_team_id()
    lobby = chats.create_session(brain=str(WORK_DIR), channel=f'team:{team_id}')
    teams.create_team(str(WORK_DIR), 'Đội', '', lobby, team_id=team_id)
    row = next(
        (entry for entry in runner.limits_table(team_id) if entry['key'] == 'agent_daily_calls'),
        None,
    )
    expected = {
        'key': 'agent_daily_calls',
        'category': 'owner',
        'value': 6,
        'unit': 'count',
        'unlimited_ok': True,
        'reserved': 2,
    }
    check(
        'bảng giới hạn T1: dòng agent_daily_calls nhóm owner, mặc định 6, có Không giới hạn',
        row == expected,
        row,
    )


def build_brain():
    brain = (WORK_DIR / 'brain-main').resolve()
    (brain / 'agents').mkdir(parents=True)
    profile = '---\nname: Viết\nrole: Viết bài\n---\nBạn là Viết.\n'
    (brain / 'agents' / 'viet.md').write_text(profile, encoding='utf-8')
    return brain


engines_built = []


def refuse_engine(*args, **_kwargs):
    engines_built.append(args)
    raise AssertionError('test không được dựng engine thật')


def owner_routes(client, brain_path):
    import agent_lessons as ALS

    query = {'brain': brain_path}

    def set_budget(slug, body):
        return client.post(f'/agents/{slug}/budget', params=query, json=body)

    def lesson_action(lesson_id, action):
        return client.post(f'/agents/viet/lessons/{lesson_id}/{action}', params=query)

    check(
        'route hạn mức: trợ lý chưa có mã thì 409',
        set_budget('viet', {'daily_calls': 3}).status_code == 409,
    )
    toggled = client.post(
        '/resonance/agents/toggle', params=query, json={'slug': 'viet', 'enabled': True}
    )
    agent_key = toggled.json()['agent']['agent_key']
    capped = set_budget('viet', {'daily_calls': 3})
    check(
        'route hạn mức: 200 sau khi ghi, trả mục lessons kèm hạn mức mới',
        capped.status_code == 200
        and capped.json()['view']['budget']['cap'] == 3
        and AB.get_cap(main._resonance_store(), agent_key) == 3,
        capped.text,
    )
    unlimited = set_budget('viet', {'daily_calls': 'unlimited'})
    check(
        'route hạn mức: Không giới hạn',
        unlimited.status_code == 200 and AB.get_cap(main._resonance_store(), agent_key) is None,
    )
    check(
        'route hạn mức: giá trị hỏng 400, thiếu 400',
        set_budget('viet', {'daily_calls': -5}).status_code == 400
        and set_budget('viet', {}).status_code == 400,
    )
    check(
        'route hạn mức: trợ lý không có 404',
        set_budget('khong', {'daily_calls': 1}).status_code == 404,
    )
    pulse = client.get('/agents/viet/pulse', params=query).json()
    check(
        'khung nhịp có mục lessons kèm hạn mức hôm nay',
        pulse['parts']['lessons']['budget']['cap'] is None,
        pulse.get('parts'),
    )

    lessons_store = main._resonance_store()

    def add_lesson(owner, scope, text):
        return ALS.add(
            lessons_store, agent_key=owner, scope=scope, kind='method', text=text, source='self'
        )

    own = add_lesson(agent_key, f'dm:{agent_key}', 'Hỏi lại khi mơ hồ.')
    foreign = add_lesson('ag_khac', 'team:q', 'Của trợ lý khác.')
    revoked = lesson_action(own, 'revoke')
    check(
        'route thu hồi: 200 sau khi ghi, bài học revoked, khung mới không còn bài học đó',
        revoked.status_code == 200
        and ALS.get(lessons_store, own)['status'] == 'revoked'
        and not revoked.json()['view']['scopes'],
        revoked.text,
    )
    check(
        'route thu hồi lần hai: 409 (không báo thành công giả)',
        lesson_action(own, 'revoke').status_code == 409,
    )
    check(
        'route thu hồi bài học của trợ lý khác: 409, không đụng',
        lesson_action(foreign, 'revoke').status_code == 409
        and ALS.get(lessons_store, foreign)['status'] == 'active',
    )
    second = add_lesson(agent_key, f'dm:{agent_key}', 'Gửi bảng tóm tắt.')
    promoted = lesson_action(second, 'promote')
    check(
        'route chủ nâng bài học lên mọi nơi: 200',
        promoted.status_code == 200
        and ALS.get(lessons_store, promoted.json()['result']['lesson_id'])['scope'] == '*',
        promoted.text,
    )
    return agent_key


def review_turn_never_builds_engine(brain_path, agent_key):
    """main.py's default learning host must stop before any real engine in tests."""
    import asyncio
    import agent_review as ARV

    check(
        '_paths.py đặt chốt NAOTA_NO_REAL_JUDGE_ENGINE cho mọi test',
        os.environ.get('NAOTA_NO_REAL_JUDGE_ENGINE') == '1',
    )
    chats = main.get_store()
    session_id = chats.create_session(brain=brain_path, channel='agent:viet')
    message_id = chats.append_message(session_id, 'assistant', 'Tin của Viết')
    reaction = chats.set_dm_reaction(
        session_id, message_id, value='sad', nonce='guard1', agent_key=agent_key
    )
    main._feedback_projector().project('dm', reaction['log_id'])
    shared = main._resonance_store()
    wake = ALG.WakeReasons(shared)
    pending = wake.reasons(agent_key=agent_key, status='pending', code='reaction_review')
    outcome, calls = {}, []
    if pending:
        outcome = asyncio.run(ARV.default().serve_reaction_review(pending[0]))
        calls = ALG.CallLedger(shared).rows(reason_ref=f'wr:{pending[0]["id"]}')
    check(
        'lượt xem xét qua main.py: chốt chặn trước khi dựng engine, lượt hoàn, lý do giữ pending, không model',
        outcome.get('outcome') == 'engine_error'
        and calls
        and calls[0]['status'] == 'refunded'
        and wake.get(pending[0]['id'])['status'] == 'pending'
        and engines_built == [],
        [outcome, calls],
    )
    check('không engine thật nào được dựng', engines_built == [])


scans_and_reserved_turns()
ledger_counting()
who_may_change_the_cap()
waited_reason_gets_one_turn_a_day()
priority_order()
default_store_wiring()
limits_table_row()

BRAIN = build_brain()
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

main._pulse_engine_for = refuse_engine
main._team_engine_for = refuse_engine
main._resonance_engine = refuse_engine
http = TestClient(main.app, base_url='http://127.0.0.1:8080')
viet_key = owner_routes(http, str(BRAIN))
review_turn_never_builds_engine(str(BRAIN), viet_key)

print(f'\n{"ĐỎ" if failures else "XANH"}: {len(failures)} lỗi')
raise SystemExit(1 if failures else 0)
