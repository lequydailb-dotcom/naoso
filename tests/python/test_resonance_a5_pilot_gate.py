"""Cổng chi phí của bộ chạy pilot A5 (sổ lượt theo vai trong `_a5_pilot_ledger.py`); không cần server hay model.

    python tests/run.py resonance_a5_pilot_gate -v

File này kiểm đúng phần mã sổ mà launcher `_a5_pilot_server.py` dùng: lượt được giữ chỗ và ghi xuống đĩa trước khi dựng
engine; trần theo vai, trần tổng, trần giai đoạn; vai lạ luôn bị chặn; lượt giữ chỗ chưa có kết cục và mọi kết cục khác
`ok` làm sổ đóng (kể cả khi một "tiến trình" mới mở lại sổ); sổ hỏng, thiếu hay sai cấu trúc thì không cấp lượt và
không bị ghi đè; bị chặn thì hàm dựng thật không bị đụng tới; kết cục của lượt (final, lỗi, ngoại lệ, huỷ, không có
final) được chốt đúng và chốt ngay khi thấy khung kết thúc; `max_wall_s` được chuyển xuống engine thật; cùng cách bộ
chạy phân nhánh và đếm lượt. Engine dùng ở đây đều là engine giả.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import io
import json
import os
import sqlite3
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

import _a5_pilot_ledger as PL

failures = []
CAPS = {'maker': 2, 'reviewer': 2, 'total': 4}
TMP = Path(tempfile.mkdtemp(prefix='a5pg-'))


def check(name, cond, detail=''):
    note = '' if cond or not detail else f'  [{str(detail)[:300]}]'
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


def fresh(name, caps=CAPS, phase=None):
    """Sổ mới, rỗng, mang `caps`; trần giai đoạn mặc định bằng trần của từng vai."""
    path = TMP / f'{name}.json'
    path.write_text(
        json.dumps({'run_id': name, 'caps': caps, 'calls': [], 'events': []}), encoding='utf-8'
    )
    if phase is None:
        phase = {'maker': caps['maker'], 'reviewer': caps['reviewer']}
    return PL.RoleLedger(path, phase)


def calls(ledger):
    return [(call['role'], call['status']) for call in ledger.load()[0]['calls']]


def refused(ledger):
    return [event['why'] for event in ledger.load()[0]['events'] if event['kind'] == 'refused']


def run_ok(ledger, role):
    """Giữ một lượt cho `role` rồi chốt ok."""
    number, _ = ledger.reserve(role)
    ledger.settle(number, 'ok')


# ───── giữ chỗ và các trần ─────
def check_caps():
    ledger = fresh('basic')
    first, first_why = ledger.reserve('maker')
    on_disk = json.loads(ledger.path.read_text(encoding='utf-8'))['calls']
    check(
        'giữ chỗ được ghi xuống đĩa trước khi trả về (dòng reserved đã nằm trên đĩa)',
        first == 1
        and not first_why
        and on_disk == [{**on_disk[0], 'role': 'maker', 'status': 'reserved'}],
    )
    ledger.settle(1, 'ok')
    ledger.settle(1, 'engine_error')
    check('chốt lần hai không đổi được kết cục đã chốt', calls(ledger) == [('maker', 'ok')])
    run_ok(ledger, 'reviewer')
    run_ok(ledger, 'maker')
    blocked, why = ledger.reserve('maker')
    check(
        'hết trần vai làm (2): chặn bằng cap_maker, không thêm dòng, có sự kiện refused',
        blocked == 0
        and why == 'cap_maker'
        and len(calls(ledger)) == 3
        and refused(ledger) == ['cap_maker'],
    )
    run_ok(ledger, 'reviewer')
    blocked, why = ledger.reserve('reviewer')
    check(
        'trần tổng (4) và trần vai review (2) chặn lượt thứ năm',
        blocked == 0 and why in ('cap_reviewer', 'cap_total') and len(calls(ledger)) == 4,
    )

    ledger = fresh(
        'total', caps={'maker': 3, 'reviewer': 3, 'total': 2}, phase={'maker': 3, 'reviewer': 3}
    )
    for role in ('maker', 'reviewer'):
        run_ok(ledger, role)
    check('trần tổng vẫn chặn dù vai còn phần', ledger.reserve('maker') == (0, 'cap_total'))

    ledger = fresh('phase', phase={'maker': 0, 'reviewer': 0})
    check(
        'trần giai đoạn bằng 0 (lúc dựng, lúc dựng lại): vai nào cũng bị chặn, có sự kiện refused',
        ledger.reserve('maker') == (0, 'cap_maker')
        and ledger.reserve('reviewer') == (0, 'cap_reviewer')
        and calls(ledger) == []
        and refused(ledger) == ['cap_maker', 'cap_reviewer'],
    )
    check(
        'vai lạ (bộ lập mục tiêu, lời dặn khác) luôn bị chặn',
        fresh('other').reserve('other') == (0, 'role_other'),
    )


# ───── sổ đóng ─────
def check_closed_ledger():
    ledger = fresh('crash')
    ledger.reserve('maker')
    reopened = PL.RoleLedger(ledger.path, {'maker': 2, 'reviewer': 2})  # như một tiến trình mới
    check(
        'lượt giữ chỗ chưa có kết cục (chết giữa lượt) làm sổ đóng, kể cả ở tiến trình mới',
        reopened.reserve('reviewer') == (0, 'reserved_without_outcome'),
    )
    for status in ('engine_error', 'cancelled', 'exception', 'not_built', 'no_final'):
        ledger = fresh('halt-' + status)
        number, _ = ledger.reserve('maker')
        ledger.settle(number, status)
        check(
            f'kết cục {status}: lượt vẫn bị tính, sổ đóng',
            calls(ledger) == [('maker', status)]
            and ledger.reserve('reviewer') == (0, f'halted_after_{status}'),
        )

    broken_bodies = (
        ('corrupt', '{hỏng'),
        ('shape', json.dumps({'calls': [], 'events': []})),
        (
            'badcall',
            json.dumps(
                {'caps': CAPS, 'events': [], 'calls': [{'n': 2, 'role': 'maker', 'status': 'ok'}]}
            ),
        ),
        (
            'badcap',
            json.dumps(
                {'caps': {'maker': '2', 'reviewer': 2, 'total': 4}, 'calls': [], 'events': []}
            ),
        ),
    )
    for name, body in broken_bodies:
        path = TMP / f'{name}.json'
        path.write_text(body, encoding='utf-8')
        number, why = PL.RoleLedger(path, {'maker': 2, 'reviewer': 2}).reserve('maker')
        check(
            f'sổ {name}: không cấp lượt, không ghi đè (để nguyên làm bằng chứng)',
            number == 0 and why.startswith('ledger_') and path.read_text(encoding='utf-8') == body,
            why,
        )
    number, why = PL.RoleLedger(TMP / 'khong-co.json', {'maker': 2}).reserve('maker')
    check('không có sổ: không cấp lượt', number == 0 and why.startswith('ledger_unreadable'))


# ───── hàm dựng bọc sổ và kết cục của từng lượt ─────
class ScriptedEngine:
    """Engine giả phát lần lượt các khung cho sẵn; 'sleep' là treo, `raise_at` là vị trí ném lỗi."""

    def __init__(self, events, raise_at=None):
        self.events = events
        self.raise_at = raise_at
        self.max_wall_s = None

    def is_available(self):
        return True

    async def query(self, prompt):
        for index, event in enumerate(self.events):
            if self.raise_at == index:
                raise RuntimeError('engine giả lỗi giữa chừng')
            if event == 'sleep':
                await asyncio.sleep(10)
                continue
            yield event


def role_of(prompt_kind):
    return {'R': 'reviewer', 'W': 'maker'}.get(prompt_kind, 'other')


built = []


def real(engine):
    """Hàm dựng "thật" giả: ghi lại mỗi lần được gọi và trả `engine`."""

    def factory(prompt_kind, tag='resonance'):
        built.append(prompt_kind)
        return engine, {'provider': 'fake', 'model': 'fake-1'}

    return factory


async def consume(engine, stop_after_final=True):
    seen = []
    async for event in engine.query('p'):
        seen.append(event)
        if stop_after_final and event.get('type') in ('final', 'error'):
            break
    return seen


def wrapped(ledger, events, prompt_kind, raise_at=None):
    return PL.wrap_factory(real(ScriptedEngine(events, raise_at=raise_at)), ledger, role_of)(
        prompt_kind
    )


async def cancel_mid():
    ledger = fresh('wrap-cancel')
    engine, _ = wrapped(ledger, ['sleep'], 'R')
    task = asyncio.ensure_future(consume(engine))
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    return ledger


async def run_without_final():
    ledger = fresh('wrap-nofinal')
    engine, _ = wrapped(ledger, [{'type': 'stream'}], 'W')
    async for _event in engine.query('p'):
        pass
    return ledger


def explode(prompt_kind, tag='resonance'):
    raise RuntimeError('không dựng được')


def check_wrapped_factory():
    ledger = fresh('wrap-block', phase={'maker': 0, 'reviewer': 0})
    built.clear()
    engine, info = wrapped(ledger, [], 'W')
    check(
        'bị chặn: trả (None, lý do) và không gọi hàm dựng thật',
        engine is None and built == [] and 'pilot_ledger:cap_maker' in info['blocked'],
    )

    ledger = fresh('wrap-ok')
    final = {'type': 'final', 'content': 'y', 'tokens_in': 3}
    engine, info = wrapped(ledger, [{'type': 'stream', 'content': 'x'}, final], 'W')
    engine.max_wall_s = 120
    check(
        'max_wall_s đặt trên engine bọc được chuyển xuống engine thật',
        engine.inner.max_wall_s == 120,
    )
    asyncio.run(consume(engine))
    first_call = ledger.load()[0]['calls'][0]
    check(
        'khung final: chốt ok ngay (host thôi đọc sau final), ghi lại engine và token',
        calls(ledger) == [('maker', 'ok')]
        and first_call.get('engine') == {'provider': 'fake', 'model': 'fake-1'}
        and first_call.get('tokens_in') == 3,
    )

    ledger = fresh('wrap-err')
    asyncio.run(consume(wrapped(ledger, [{'type': 'error', 'content': 'x'}], 'R')[0]))
    check('khung lỗi: engine_error, sổ đóng', calls(ledger) == [('reviewer', 'engine_error')])

    ledger = fresh('wrap-exc')
    try:
        events = [{'type': 'stream'}, {'type': 'final', 'content': 'y'}]
        asyncio.run(consume(wrapped(ledger, events, 'W', raise_at=1)[0]))
    except RuntimeError:
        pass
    check('ngoại lệ giữa lượt: exception, vẫn bị tính', calls(ledger) == [('maker', 'exception')])

    ledger = asyncio.run(cancel_mid())
    check(
        'huỷ trong lúc engine đang chạy: cancelled, vẫn bị tính',
        calls(ledger) == [('reviewer', 'cancelled')],
    )

    ledger = asyncio.run(run_without_final())
    check(
        'hết khung mà không có final: no_final, vẫn bị tính',
        calls(ledger) == [('maker', 'no_final')],
    )

    ledger = fresh('wrap-build')
    try:
        PL.wrap_factory(explode, ledger, role_of)('W')
    except RuntimeError:
        pass
    check(
        'hàm dựng thật ném lỗi: lượt đã giữ chốt not_built (cho chắc, vẫn tính), sổ đóng',
        calls(ledger) == [('maker', 'not_built')] and ledger.reserve('reviewer')[0] == 0,
    )
    ledger = fresh('wrap-none')
    refuse = lambda prompt_kind, tag='r': (None, {'blocked': 'sai provider'})  # noqa: E731
    engine, info = PL.wrap_factory(refuse, ledger, role_of)('W')
    check(
        'hàm dựng thật trả None: not_built, lý do được trả nguyên cho host',
        engine is None
        and calls(ledger) == [('maker', 'not_built')]
        and info == {'blocked': 'sai provider'},
    )


# ───── phân nhánh và đếm lượt của bộ chạy ─────
def check_branches():
    two_changes = ['needs_changes', 'needs_changes']
    check('nhánh: đạt ngay', PL.classify('succeeded', ['pass'], ['succeeded'], []) == 'pass_first')
    check(
        'nhánh: một vòng sửa rồi đạt',
        PL.classify('succeeded', ['needs_changes', 'pass'], ['succeeded', 'succeeded'], [])
        == 'one_fix_then_pass',
    )
    check(
        'nhánh: cần sửa hai lần rồi chạm trần pilot',
        PL.classify('active', two_changes, ['succeeded', 'succeeded', 'failed'], ['cap_maker'])
        == 'pilot_cap_after_two_reviews',
    )
    check(
        'nhánh: cần sửa hai lần, lượt sửa bị trần kho của pilot chặn lúc giữ chỗ (blocked/budget, sổ không thấy gì)',
        PL.classify('active', two_changes, ['succeeded', 'succeeded'], [], 'budget')
        == 'pilot_cap_after_two_reviews',
    )
    check(
        'nhánh: review không đọc được',
        PL.classify('active', ['unknown'], ['succeeded'], []) == 'review_unknown',
    )
    check(
        'nhánh: lượt làm đầu tiên lỗi', PL.classify('active', [], ['failed'], []) == 'maker_error'
    )
    check(
        'nhánh: cần sửa hai lần mà không phải do trần pilot thì không bị gán nhầm nhánh trần',
        PL.classify('active', two_changes, ['succeeded', 'succeeded'], []) == 'other',
    )
    sample = {
        'calls': [
            {'n': 1, 'role': 'maker', 'status': 'ok'},
            {'n': 2, 'role': 'reviewer', 'status': 'engine_error'},
        ],
        'events': [{'kind': 'refused', 'why': 'cap_maker'}, {'kind': 'tripwire'}],
        'caps': CAPS,
    }
    check(
        'đếm: mọi kết cục đều tính theo vai; liệt kê kết cục khác ok, lần bị chặn, bẫy',
        PL.ledger_counts(sample)
        == {
            'maker': 1,
            'reviewer': 1,
            'total': 2,
            'not_ok': ['engine_error'],
            'not_ok_roles': ['reviewer'],
            'refused': ['cap_maker'],
            'tripwire': 1,
        },
    )
    check(
        'nhánh: engine của vai review lỗi thì khác với review không đọc được',
        PL.classify('active', ['unknown'], ['succeeded'], [], '', reviewer_failed=True)
        == 'reviewer_error',
    )
    check(
        'nhánh: bản làm chưa qua kiểm khách quan, chưa có review',
        PL.classify('active', [], ['succeeded'], []) == 'maker_not_met',
    )


with_ledger_sections = (check_caps, check_closed_ledger, check_wrapped_factory, check_branches)
for section in with_ledger_sections:
    section()

# ═════════ R1 (review cổng pilot vòng 1): kết cục của lượt theo đúng luật lỗi của host ═════════
import resonance as R  # noqa: E402


def through_host(name, events, verdict=PL.host_text_verdict, wrap_ask=False):
    """Chạy một lượt qua `GoalDeps._ask` thật của host với engine giả có bọc sổ.

    Trả (mã lỗi host, dòng sổ, số của lượt kế nếu được giữ chỗ)."""
    ledger = fresh(name)
    factory = PL.wrap_factory(
        lambda s, t: (ScriptedEngine(events), {'provider': 'fake', 'model': 'fake'}),
        ledger,
        role_of,
        verdict,
    )
    deps = R.GoalDeps(factory, R.CallBudget(4))
    ask = PL.wrap_ask(R.GoalDeps._ask, ledger) if wrap_ask else R.GoalDeps._ask
    turn = asyncio.run(ask(deps, 'W', 'p'))
    row = ledger.load()[0]['calls'][0]
    following, _ = ledger.reserve('reviewer')
    return turn.error_code, row, following


async def final_then(kind):
    """Engine phát final rồi: bị huỷ khi host còn chờ (cancel), ném lỗi (exception), hoặc host thôi đọc (stop)."""
    ledger = fresh('after-' + kind)
    done = {'type': 'final', 'content': 'Xong'}
    if kind == 'exception':
        engine, _ = wrapped(ledger, [done, {'type': 'stream'}], 'W', raise_at=1)
    else:
        engine, _ = wrapped(ledger, [done, 'sleep'], 'W')
    frames = engine.query('p')
    await frames.__anext__()  # host đã nhận final
    if kind == 'cancel':
        # Host vẫn chờ khung tiếp theo thì bị huỷ, giống lúc `_ask` hết giờ.
        task = asyncio.ensure_future(frames.__anext__())
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    elif kind == 'exception':
        # Host vẫn đọc tiếp thì engine ném lỗi sau final.
        try:
            await frames.__anext__()
        except RuntimeError:
            pass
    return ledger


def check_host_outcomes():
    code, row, following = through_host(
        'h-ok', [{'type': 'final', 'content': 'Một kết quả hợp lệ.'}]
    )
    check(
        'đối chứng: final hợp lệ, host không báo lỗi, sổ ok, lượt kế được cấp',
        not code and row['status'] == 'ok' and following == 2,
        (code, row, following),
    )
    late_error = [{'type': 'final', 'content': 'Bản dở'}, {'type': 'error', 'content': 'lỗi muộn'}]
    host_failures = (
        (
            'h-is-error',
            [
                {
                    'type': 'final',
                    'is_error': True,
                    'subtype': 'error_during_execution',
                    'content': 'x',
                }
            ],
            'engine_result_error',
        ),
        (
            'h-race',
            [{'type': 'final', 'dua_token': True, 'content': 'Failed to refresh OAuth token'}],
            'engine_session_race',
        ),
        ('h-final-error', late_error, 'engine_error'),
        (
            'h-tool-final',
            [{'type': 'tool_call', 'name': 'Read'}, {'type': 'final', 'content': 'Có gọi công cụ'}],
            'tool_call_in_text_only',
        ),
        (
            'h-final-tool',
            [{'type': 'final', 'content': 'Xong'}, {'type': 'tool_call', 'name': 'Read'}],
            'tool_call_in_text_only',
        ),
        ('h-empty', [{'type': 'final', 'content': '   '}], 'empty_output'),
    )
    for name, events, want in host_failures:
        code, row, following = through_host(name, events)
        check(
            f"{name}: host báo {code}; sổ ghi {row['status']} (không phải ok), lượt vẫn tính, sổ đóng",
            code == want and row['status'] == want and following == 0,
            (code, row, following),
        )
    code, row, following = through_host('h-final-error-row', late_error)
    check(
        'ok tạm thời bị hạ khi lỗi đến sau final, có ghi downgraded_from',
        row.get('downgraded_from') == 'ok',
        row,
    )

    for kind, want in (('cancel', 'cancelled'), ('exception', 'exception'), ('stop', 'ok')):
        ledger = asyncio.run(final_then(kind))
        if kind == 'stop':
            tail = '; host thôi đọc thì ok vẫn giữ và lượt kế được cấp'
        else:
            tail = '; lỗi thắng ok tạm, sổ đóng'
        check(
            f'final rồi {kind}: sổ {want}' + tail,
            calls(ledger) == [('maker', want)]
            and (ledger.reserve('reviewer')[0] == (2 if want == 'ok' else 0)),
            calls(ledger),
        )

    ledger = fresh('no-upgrade')
    number, _ = ledger.reserve('maker')
    ledger.mark_bad(number, 'engine_error')
    ledger.settle(number, 'ok')
    ledger.mark_bad(number, 'cancelled')
    check(
        'lỗi không bao giờ được nâng thành ok, cũng không đổi sang lỗi khác',
        calls(ledger) == [('maker', 'engine_error')],
    )
    code, row, following = through_host(
        'h-ask', [{'type': 'final', 'content': '   '}], verdict=lambda t: 'ok', wrap_ask=True
    )
    check(
        'lớp hai: host báo lỗi mà luồng khung không thấy (bộ kiểm chữ bị thay), đối chiếu `_ask` vẫn hạ dòng sổ',
        code == 'empty_output' and row['status'] == 'host_empty_output' and following == 0,
        (code, row),
    )


check_host_outcomes()

# ═════════ R2: kết luận của một lần chạy ═════════
GOOD_REP = {
    'phase_B_started': True,
    'phase_B': {'stop': 'goal_succeeded'},
    'ledger_status': 'verified',
    'ledger_final_counts': {'maker': 1, 'reviewer': 1, 'total': 2, 'not_ok': [], 'tripwire': 0},
    'engine_turns_status': 'verified',
    'restart': {'ok': True},
    'preserve': {'ok': True},
    'branch': 'pass_first',
    'store_B': {
        'goal': {'status': 'succeeded'},
        'team_calls': {'maker': {'used': 1}, 'reviewer': {'used': 1}},
    },
    'saved': [
        {'role': 'maker', 'ok': True},
        {'role': 'reviewer', 'ok': True},
        {'role': 'deliverable', 'ok': True},
    ],
    'snapshot_hash_ok': [True],
}


def with_(**changes):
    """Bản sao của GOOD_REP với vài trường thay; giá trị None nghĩa là bỏ hẳn trường đó."""
    report = json.loads(json.dumps(GOOD_REP))
    for field, value in changes.items():
        if value is None:
            report.pop(field, None)
        else:
            report[field] = value
    return report


def counts_of(maker, reviewer, not_ok=()):
    return {
        'maker': maker,
        'reviewer': reviewer,
        'total': maker + reviewer,
        'not_ok': list(not_ok),
        'tripwire': 0,
    }


def check_acceptance():
    check(
        'kết luận: đủ bằng chứng cho nhánh pass_first: chờ duyệt nội dung',
        PL.decide_acceptance(GOOD_REP, [], 'real') == ('pending_content_review', []),
    )
    technical = (
        ('có kiểm hỏng', GOOD_REP, ['x']),
        (
            'lượt lỗi engine (maker_error)',
            with_(branch='maker_error', ledger_final_counts=counts_of(1, 0, ['engine_error'])),
            [],
        ),
        (
            'hết giờ, không lượt, không đầu ra',
            with_(
                phase_B={'stop': 'wall'},
                branch='no_review',
                ledger_final_counts=counts_of(0, 0),
                saved=[],
            ),
            [],
        ),
        (
            'sổ mất ở lần đọc cuối',
            with_(ledger_status='unverified: missing', ledger_final_counts=None),
            [],
        ),
        ('sổ usage không xác minh', with_(engine_turns_status='unverified: x'), []),
        (
            'thiếu đầu ra lượt làm',
            with_(saved=[{'role': 'reviewer', 'ok': True}, {'role': 'deliverable', 'ok': True}]),
            [],
        ),
        (
            'thiếu file đích khi chốt',
            with_(saved=[{'role': 'maker', 'ok': True}, {'role': 'reviewer', 'ok': True}]),
            [],
        ),
        ('ảnh chụp review chưa băm lại', with_(snapshot_hash_ok=[]), []),
        ('chưa kiểm dựng lại', with_(restart=None), []),
        ('bảo toàn bằng chứng lỗi', with_(preserve={'ok': False}), []),
        ('sổ lệch số của nhánh', with_(ledger_final_counts=counts_of(2, 1)), []),
        (
            'sổ vai của kho lệch',
            with_(
                store_B={
                    'goal': {'status': 'succeeded'},
                    'team_calls': {'maker': {'used': 2}, 'reviewer': {'used': 1}},
                }
            ),
            [],
        ),
        ('dừng sau khi việc nền đã bắt đầu', with_(stopped='dừng: x'), []),
        ('nhánh lạ', with_(branch='other'), []),
        ('báo cáo rỗng (đóng khi lỗi)', {'phase_B_started': True}, []),
    )
    for label, report, fails in technical:
        got = PL.decide_acceptance(report, fails, 'real')
        check(
            f'kết luận real: {label}: technical_failed, có lý do',
            got[0] == 'technical_failed' and got[1],
            got,
        )
    check(
        'kết luận: dừng ở cổng trước việc nền: stopped',
        PL.decide_acceptance({'stopped': 'dừng trước mọi lượt'}, ['x'], 'real')[0] == 'stopped',
    )
    for branch, (maker, reviewer), status in (
        ('pilot_cap_after_two_reviews', (2, 2), 'active'),
        ('review_unknown', (1, 1), 'active'),
        ('maker_not_met', (1, 0), 'active'),
    ):
        report = with_(
            branch=branch,
            phase_B={'stop': 'quiet'},
            ledger_final_counts=counts_of(maker, reviewer),
            store_B={
                'goal': {'status': status},
                'team_calls': {'maker': {'used': maker}, 'reviewer': {'used': reviewer}},
            },
            saved=[{'role': 'maker', 'ok': True}] * maker
            + [{'role': 'reviewer', 'ok': True}] * reviewer,
            snapshot_hash_ok=[True] * reviewer,
        )
        check(
            f'kết luận: nhánh nghiệp vụ {branch} chạy đúng: business_incomplete, không lẫn với lỗi kỹ thuật',
            PL.decide_acceptance(report, [], 'real') == ('business_incomplete', []),
        )
    check(
        'mã thoát: chỉ duyệt nội dung là 0; nhánh nghiệp vụ là 2; còn lại khác 0',
        PL.EXIT_CODES == {'pending_content_review': 0, 'business_incomplete': 2}
        and PL.EXIT_CODES.get('technical_failed', 1) == 1,
    )


check_acceptance()


# ═════════ R3: bảo toàn bằng chứng và quyền dọn sandbox ═════════
def sandbox(name):
    """Sandbox mẫu: kho SQLite ở chế độ WAL, sổ usage, log có khoá cần che, một file trong brain."""
    root = TMP / f'sb-{name}'
    (root / 'state').mkdir(parents=True)
    inbox = root / 'brains' / 'Brain Default' / 'Inbox'
    inbox.mkdir(parents=True)
    conn = sqlite3.connect(str(root / 'state' / 'resonance.sqlite3'))
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('CREATE TABLE goals(id TEXT)')
    conn.execute("INSERT INTO goals VALUES('g1')")
    conn.commit()
    conn.close()
    (root / 'state' / 'usage.json').write_text('{"total": {}}', encoding='utf-8')
    (root / 'server-1-A.log').write_text(
        'khởi động\nauthorization: Bearer abc.def.ghi\nsk-ant-oat01-XYZ\nxong\n', encoding='utf-8'
    )
    (inbox / 'f.md').write_text('bản', encoding='utf-8')
    return root


def fresh_out(name):
    folder = TMP / name
    folder.mkdir()
    return folder


def check_preserve():
    source = sandbox('ok')
    out = fresh_out('out-ok')
    (out / 'sandbox').mkdir()  # đã có sẵn: không ghi đè, phải dùng thư mục mới
    store_before = (source / 'state' / 'resonance.sqlite3').read_bytes()
    result = PL.preserve_sandbox(source, out, required=['resonance.sqlite3', 'server-1-A.log'])
    dest = Path(result['dest'])
    log_copy = (dest / 'logs' / 'server-1-A.log').read_text(encoding='utf-8')
    conn = sqlite3.connect(str(dest / 'state' / 'resonance.sqlite3'))
    copied_goals = conn.execute('SELECT id FROM goals').fetchall()
    conn.close()
    check(
        'bảo toàn: thư mục mới (không ghi đè thư mục có sẵn), kho chép bằng backup đọc được, brain và sổ usage',
        result['ok']
        and dest.name == 'sandbox-2'
        and copied_goals == [('g1',)]
        and (dest / 'brains' / 'Brain Default' / 'Inbox' / 'f.md').is_file()
        and (dest / 'state' / 'usage.json').is_file(),
        result,
    )
    check(
        'bảo toàn: log được che khoá và token, phần còn lại giữ nguyên',
        'Bearer abc' not in log_copy
        and 'sk-ant' not in log_copy
        and 'khởi động' in log_copy
        and 'xong' in log_copy,
        log_copy,
    )
    check(
        'bảo toàn: nguồn không bị sửa hay xoá',
        (source / 'state' / 'resonance.sqlite3').read_bytes() == store_before
        and (source / 'server-1-A.log').is_file(),
    )

    faulty = sandbox('fault')
    result = PL.preserve_sandbox(
        faulty,
        fresh_out('out-fault'),
        required=['resonance.sqlite3'],
        fault=lambda item: item == 'resonance.sqlite3',
    )
    check(
        'bước lưu gặp lỗi: ok=False, ghi lỗi của đúng mục đó, nguồn còn nguyên',
        result['ok'] is False
        and any(
            item['name'] == 'resonance.sqlite3' and item.get('error') for item in result['items']
        )
        and (faulty / 'state' / 'resonance.sqlite3').is_file(),
        result,
    )

    missing = sandbox('missing')
    (missing / 'state' / 'resonance.sqlite3').unlink()
    result = PL.preserve_sandbox(missing, fresh_out('out-missing'), required=['resonance.sqlite3'])
    check('thiếu mục bắt buộc (kho): ok=False', result['ok'] is False)

    corrupt = sandbox('corrupt')
    (corrupt / 'state' / 'usage.json').write_bytes(b'{h\xc6\xa1ng')
    result = PL.preserve_sandbox(corrupt, fresh_out('out-corrupt'))
    check(
        'file hỏng được chép nguyên bytes, không sửa',
        (Path(result['dest']) / 'state' / 'usage.json').read_bytes() == b'{h\xc6\xa1ng',
    )

    deep_source = sandbox('deep')
    deep = (
        TMP
        / ('hs-' + 'd' * 60)
        / ('thu-muc-ho-so-' + 'x' * 60)
        / ('con-' + 'y' * 60)
        / ('chau-' + 'z' * 60)
    )
    os.makedirs(PL._xp(deep), exist_ok=True)
    result = PL.preserve_sandbox(
        deep_source, deep, required=['resonance.sqlite3', 'server-1-A.log']
    )
    check(
        f'bảo toàn khi thư mục hồ sơ nằm sâu (đường dẫn {len(str(deep)) + 60} ký tự, vượt 260 của Windows)',
        result['ok'] is True
        and os.path.isfile(PL._xp(Path(result['dest']) / 'state' / 'resonance.sqlite3')),
        result,
    )

    preserved = {'ok': True}
    outside, inside = TMP / 'hs', source / 'out'
    check(
        'dọn sandbox: chỉ khi dry, kỹ thuật đạt, bảo toàn đủ, hồ sơ nằm ngoài sandbox',
        PL.may_delete_sandbox('dry', 'pending_content_review', preserved, source, outside) is True,
    )
    for label, args in (
        ('real luôn giữ', ('real', 'pending_content_review', preserved, source, outside)),
        ('technical_failed giữ', ('dry', 'technical_failed', preserved, source, outside)),
        (
            'nhánh nghiệp vụ chưa đạt giữ',
            ('dry', 'business_incomplete', preserved, source, outside),
        ),
        ('bảo toàn lỗi giữ', ('dry', 'pending_content_review', {'ok': False}, source, outside)),
        (
            'hồ sơ nằm trong sandbox giữ',
            ('dry', 'pending_content_review', preserved, source, inside),
        ),
    ):
        check(f'không dọn: {label}', PL.may_delete_sandbox(*args) is False)


check_preserve()


# ═════════ Review cổng vòng 2: ghi hồ sơ cuối là một phần của kết luận ═════════
def finish(
    name,
    mode,
    acceptance,
    fault=None,
    branch='pass_first',
    delete=None,
    patch_write=None,
    no_out=False,
):
    """Chạy `finalize_record` thật trên dữ liệu mẫu của pha kết thúc (không engine). Trả kết quả cùng mọi kênh."""
    root = TMP / f'fin-{name}'
    base, out = root / 'sandbox', root / 'hs'
    base.mkdir(parents=True)
    if not no_out:
        out.mkdir()
    (base / 'keep.txt').write_text('bằng chứng', encoding='utf-8')
    rep = {
        'mode': mode,
        'scenario': 'main',
        'acceptance': acceptance,
        'acceptance_why': [],
        'branch': branch,
        'ledger_status': 'verified',
        'engine_turns_logged': 0,
        'engine_turns_status': 'verified',
        'model_turns': {'background_real': 0},
    }
    preserved = {'ok': True, 'dest': str(out / 'sandbox')}
    if delete is None:
        delete = PL.may_delete_sandbox(mode, acceptance, preserved, base, out)
    stdout, stderr = io.StringIO(), io.StringIO()
    if patch_write:
        writer = patch.object(Path, 'write_text', patch_write)
    else:
        writer = contextlib.nullcontext()
    with writer, contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        deleted = PL.finalize_record(
            rep,
            mode,
            'main',
            base,
            out,
            preserved,
            delete,
            {'maker': 1, 'reviewer': 1},
            fault=fault,
        )
    report_file = out / f'a5-pilot-{mode}-main.json'
    recovery_file = out / 'a5-pilot-recovery.txt'
    saved = json.loads(report_file.read_text(encoding='utf-8')) if report_file.exists() else None
    recovery = recovery_file.read_text(encoding='utf-8') if recovery_file.exists() else None
    printed = stdout.getvalue()
    line = next((x for x in printed.splitlines() if x.startswith('A5_PILOT ')), '')
    head = json.loads(line[len('A5_PILOT ') :].partition(' PRESERVE ')[0]) if line else {}
    return {
        'rep': rep,
        'exit': PL.EXIT_CODES.get(rep['acceptance'], 1),
        'deleted': deleted,
        'saved': saved,
        'rec': recovery,
        'line': head,
        'stdout': printed,
        'stderr': stderr.getvalue(),
        'base': base,
    }


real_write_text = Path.write_text
flaky_state = {'n': 0}


def flaky_write(path, *args, **kw):
    """Lần ghi đầu vào báo cáo dry bị lỗi, các lần sau ghi bình thường."""
    if path.name == 'a5-pilot-dry-main.json' and flaky_state['n'] == 0:
        flaky_state['n'] = 1
        raise OSError('ổ đĩa tạm khoá')
    return real_write_text(path, *args, **kw)


def check_final_record():
    result = finish('real-ok', 'real', 'pending_content_review')
    check(
        'đối chứng real: lưu đủ: giữ kết luận và mã thoát 0; real giữ sandbox, ghi đường khôi phục; báo cáo khớp dòng',
        result['exit'] == 0
        and result['saved']['acceptance'] == 'pending_content_review'
        and result['deleted'] is False
        and result['rec']
        and result['line']['acceptance'] == 'pending_content_review'
        and result['line']['sandbox_kept'] is True
        and result['saved']['sandbox_kept'] is True
        and result['saved']['report_saved'] is True,
        result['rep'],
    )
    result = finish('dry-ok', 'dry', 'pending_content_review')
    check(
        'đối chứng dry: lưu đủ: mã thoát 0, được dọn, không cần đường khôi phục',
        result['exit'] == 0
        and result['deleted'] is True
        and result['rec'] is None
        and result['saved']['sandbox_kept'] is False
        and result['line']['sandbox_kept'] is False,
    )
    for mode in ('real', 'dry'):
        result = finish(f'{mode}-report', mode, 'pending_content_review', fault='report')
        rep = result['rep']
        check(
            f'{mode}: ghi báo cáo cuối lỗi sau kết quả đạt: technical_failed, mã thoát 1, giữ sandbox, không có báo '
            'cáo nói đạt, đường khôi phục ghi lại kết luận mới, stdout và stderr đều kèm đường sandbox',
            result['exit'] == 1
            and rep['acceptance'] == 'technical_failed'
            and result['deleted'] is False
            and rep['sandbox_kept'] is True
            and result['saved'] is None
            and 'technical_failed' in (result['rec'] or '')
            and str(result['base']) in result['stdout']
            and str(result['base']) in result['stderr']
            and 'KHÔNG GHI ĐƯỢC HỒ SƠ CUỐI' in result['stderr']
            and result['line']['acceptance'] == 'technical_failed'
            and result['line']['sandbox_kept'] is True
            and result['line']['report_saved'] is False
            and rep['branch'] == 'pass_first'
            and any('báo cáo cuối' in why for why in rep['acceptance_why']),
            rep,
        )
    result = finish('real-recovery', 'real', 'pending_content_review', fault='recovery')
    check(
        'real: ghi đường khôi phục lỗi: technical_failed, mã thoát 1; báo cáo (ghi sau) nói technical_failed, không nói đạt',
        result['exit'] == 1
        and result['saved']['acceptance'] == 'technical_failed'
        and result['deleted'] is False
        and any('đường khôi phục' in why for why in result['saved']['acceptance_why']),
        result['saved'],
    )
    result = finish(
        'biz-recovery', 'real', 'business_incomplete', fault='recovery', branch='review_unknown'
    )
    check(
        'nghiệp vụ chưa đạt cộng ghi đường khôi phục lỗi: không giữ mã thoát 2, thành technical_failed mã 1, nhánh giữ nguyên',
        result['exit'] == 1
        and result['saved']['acceptance'] == 'technical_failed'
        and result['saved']['branch'] == 'review_unknown',
    )
    result = finish('tech-report', 'dry', 'technical_failed', fault='report', branch='maker_error')
    check(
        'lỗi kỹ thuật vốn có cộng ghi báo cáo lỗi: vẫn thất bại, mã thoát 1, giữ sandbox',
        result['exit'] == 1
        and result['deleted'] is False
        and result['rep']['acceptance'] == 'technical_failed'
        and result['rep']['branch'] == 'maker_error',
    )
    result = finish('flaky', 'dry', 'pending_content_review', patch_write=flaky_write)
    check(
        'ghi báo cáo lỗi một lần rồi được: lần hai ghi technical_failed (lỗi đã xảy ra), không bao giờ nói đạt',
        result['saved']
        and result['saved']['acceptance'] == 'technical_failed'
        and result['exit'] == 1
        and result['deleted'] is False
        and 'technical_failed' in (result['rec'] or ''),
        result['saved'],
    )
    result = finish('no-out', 'real', 'pending_content_review', no_out=True)
    check(
        'nơi lưu hồ sơ không ghi được: technical_failed, mã thoát 1, stdout và stderr có đường sandbox để khôi phục',
        result['exit'] == 1
        and result['saved'] is None
        and str(result['base']) in result['stderr']
        and result['deleted'] is False,
    )
    check(
        'ca dry chèn lỗi ghi: chỉ có ở dry, đúng ba ca',
        PL.dry_fault('real', 'report_fault') is None
        and PL.dry_fault('dry', 'report_fault') == 'report'
        and PL.dry_fault('dry', 'recovery_fault') == 'recovery'
        and PL.dry_fault('dry', 'main_pass') is None,
    )


check_final_record()


# ═════════ Lưu ý 2: kiểm nguồn trước khi có thể gọi model ═════════
def check_source_preflight():
    repo = TMP / 'repo'
    repo.mkdir()

    def git(*args):
        done = subprocess.run(['git', *args], cwd=str(repo), capture_output=True, text=True)
        return done.stdout.strip()

    git('init', '-q')
    git('config', 'user.email', 't@example.com')
    git('config', 'user.name', 't')
    (repo / 'a.txt').write_text('a', encoding='utf-8')
    git('add', 'a.txt')
    git('commit', '-q', '-m', 'a')
    head = git('rev-parse', 'HEAD')

    def passes(root, sha):
        return PL.preflight_source(root, sha)['ok']

    check('nguồn: đúng SHA, cây sạch: đạt', passes(repo, head) is True)
    check('nguồn: SHA khác: không đạt', passes(repo, '0' * 40) is False)
    check('nguồn: thiếu SHA đã duyệt: không đạt', passes(repo, '') is False)
    (repo / 'a.txt').write_text('b', encoding='utf-8')
    check(
        'nguồn: file đã track bị sửa (kể cả chính bộ chạy): không đạt',
        passes(repo, head) is False,
    )
    git('checkout', '--', 'a.txt')
    (repo / 'la.txt').write_text('x', encoding='utf-8')
    check('nguồn: có file lạ chưa track: không đạt', passes(repo, head) is False)
    check('nguồn: không phải git: không đạt', passes(TMP / 'khong-phai-git', head) is False)


check_source_preflight()

print(f'\n{len(failures)} FAIL: {failures}' if failures else '\nOK')
raise SystemExit(1 if failures else 0)
