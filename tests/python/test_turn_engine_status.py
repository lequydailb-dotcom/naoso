"""Each chat turn's `turn_done` frame carries how the ENGINE ended (Resonance pilot, run 4).

    python tests/run.py turn_engine_status -v

What went wrong in run 4: Claude Code could not refresh its login token ("Failed to refresh OAuth
token: another Claude Code process is refreshing it..."). That sentence went out like a normal
answer followed by `turn_done`, with no `error` frame, so the pilot runner believed the brain had
run and simply set no goal. The fix: the SDK mapper keeps `is_error`, `subtype` and a token-race
flag, and main records the engine outcome of the turn and attaches it to `turn_done` as
`engine_status` ("ok" | "error" | "unknown"). No model is called here.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import ast
import os
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-turn-engine-'))

import claude_sdk_engine  # noqa: E402
import claude_token_gate  # noqa: E402
import main  # noqa: E402
from claude_agent_sdk import ResultMessage  # noqa: E402

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


OAUTH_RACE = (
    'Failed to refresh OAuth token: another Claude Code process is refreshing it or exited mid-refresh. '
    'This is usually transient; retry in a minute, and if it persists close other Claude Code processes or '
    'sign in again'
)
OLD_RACE = 'OAuth refresh token was already used by another request'
OUTCOME_SESSION = 'conv-test'


def sdk_result(text, is_error, subtype='success'):
    return ResultMessage(
        subtype=subtype,
        duration_ms=10,
        duration_api_ms=0,
        is_error=is_error,
        num_turns=1,
        session_id='sess',
        total_cost_usd=0.0,
        usage={},
        result=text,
    )


def final_event(message):
    events = claude_sdk_engine.map_message(message)[0]
    return next(event for event in events if event['type'] == 'final')


def turn_outcome(events, raised=None):
    """Feed events (and maybe an exception) through main's outcome recorder and pop the result."""
    main._engine_outcome_reset(OUTCOME_SESSION)
    for event in events:
        main._engine_outcome_note(OUTCOME_SESSION, event)
    if raised is not None:
        main._engine_outcome_exception(OUTCOME_SESSION, raised)
    return main._engine_outcome_pop(OUTCOME_SESSION)


def status_of(events, raised=None):
    return turn_outcome(events, raised)['engine_status']


# The token-race detector is deliberately narrow.
is_race = claude_token_gate.la_loi_tranh_lam_moi
is_raw_race = claude_token_gate.la_loi_tho_tranh_lam_moi
expect('nhận đúng câu đua token của Claude Code bản mới', is_race(OAUTH_RACE))
expect("vẫn nhận mẫu cũ 'already used'", is_race('Refresh token already used'))
expect(
    'lỗi thô của lần 4 neo ở đầu; câu trích lỗi ở giữa thì không phải lỗi thô',
    is_raw_race('  ' + OAUTH_RACE) and not is_raw_race('Claude Code báo: ' + OAUTH_RACE),
)
expect(
    'không nhận câu có chữ OAuth hay refresh trơn',
    not is_race('Anh muốn refresh lại OAuth token của Gmail không?')
    and not is_race('OAuth token could not be refreshed'),
)

# The real SDK mapper: its final event carries machine-readable flags.
race_with_flag = final_event(sdk_result(OAUTH_RACE, True))
expect(
    'mapper: lỗi đăng nhập có is_error: final mang is_error và cờ đua token',
    race_with_flag['is_error'] is True and race_with_flag['auth_refresh_race'] is True,
)
race_without_flag = final_event(sdk_result(OAUTH_RACE, False))
expect(
    'mapper: câu đua token mà CLI không cắm is_error: vẫn mang cờ đua token',
    race_without_flag['is_error'] is False and race_without_flag['auth_refresh_race'] is True,
)
plain_final = final_event(sdk_result('Bản đầu đã xong.', False))
expect(
    'mapper: trả lời thường: không cờ lỗi',
    plain_final['is_error'] is False and plain_final['auth_refresh_race'] is False,
)

# Pilot 4 review, P2-1: a SUCCESSFUL answer must never be read as a login failure. The login probe
# is forced to "still signed in", the worst case, where the old dua_token branch also fires.
real_login_probe = claude_token_gate.con_dang_nhap
claude_token_gate.con_dang_nhap = lambda: True
try:
    innocent_answers = [
        (
            "câu thường có chữ 'already used'",
            'I have already used the supplied notes to prepare the checklist.',
        ),
        (
            'câu đang GIẢI THÍCH và trích lỗi OAuth',
            'Lượt trước lỗi vì Claude Code báo: ' + OAUTH_RACE + '. Em đã viết lại bản hướng dẫn.',
        ),
        ('câu đầu là tiêu đề, lỗi chỉ được nhắc ở sau', '# Hướng dẫn\n\nGhi chú: ' + OAUTH_RACE),
    ]
    for label, text in innocent_answers:
        event = final_event(sdk_result(text, False))
        expect(
            f'P2-1 {label}, is_error=False: không cờ đua token, nội dung giữ nguyên, engine_status ok',
            event['auth_refresh_race'] is False
            and event['dua_token'] is False
            and event['content'] == text
            and status_of([event]) == 'ok',
        )
    raw_race = final_event(sdk_result(OAUTH_RACE, False))
    expect(
        'P2-1 lỗi thô của lần 4 (mở đầu bằng thông báo CLI), không is_error: vẫn bị chặn',
        raw_race['auth_refresh_race'] is True and status_of([raw_race]) == 'error',
    )
    old_race_flagged = final_event(sdk_result(OLD_RACE, True))
    expect(
        "P2-1 lỗi cũ 'refresh token ... already used' có is_error: vẫn nhận là đua token",
        old_race_flagged['auth_refresh_race'] is True and status_of([old_race_flagged]) == 'error',
    )
    old_race_success = final_event(sdk_result(OLD_RACE, False))
    expect(
        'P2-1 cùng câu cũ nhưng CLI báo thành công: không tự suy ra lỗi',
        old_race_success['auth_refresh_race'] is False,
    )
finally:
    claude_token_gate.con_dang_nhap = real_login_probe

# How a whole turn's engine outcome is decided.
expect(
    'lần 4: final lỗi đăng nhập (có chữ) rồi turn_done: engine_status error',
    status_of([{'type': 'text', 'content': OAUTH_RACE}, race_with_flag]) == 'error',
)
expect(
    'lần 4: CLI không cắm is_error nhưng là câu đua token: vẫn error (dự phòng hẹp)',
    status_of([race_without_flag]) == 'error',
)
expect(
    'khung error rồi final thường: error',
    status_of([{'type': 'error', 'content': 'Claude hết lượt'}, plain_final]) == 'error',
)
resumed_thread = {'type': 'error', 'resume_failed': True, 'content': 'mạch cũ mất'}
expect('mất mạch đã mồi lại rồi final thường: ok', status_of([resumed_thread, plain_final]) == 'ok')
expect('ngoại lệ trong lượt: error', status_of([], raised=TimeoutError('hết giờ')) == 'error')
empty_turn = turn_outcome([])
expect(
    'không có final (hết giờ, bị huỷ, nhánh engine chưa báo): unknown',
    empty_turn['engine_status'] == 'unknown'
    and empty_turn['engine_error'] == {'source': 'no_final'},
)
expect(
    'đối chứng: lượt thành công: ok, không chi tiết lỗi, lượt hoàn tất',
    turn_outcome([plain_final])
    == {'engine_status': 'ok', 'engine_error': None, 'turn_status': 'completed'},
)
expect(
    'kết cục được xoá sau khi gửi (không rò sang lượt sau)',
    main._engine_outcome_pop(OUTCOME_SESSION)['engine_status'] == 'unknown',
)

# Pilot 4 review, P2-2: run the REAL body of run_turn, lifted out of main.py, against stub
# services, and cancel it before and after the final event.
import asyncio  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
import types  # noqa: E402
import uuid  # noqa: E402
import localefmt  # noqa: E402
import luot_dang_chay  # noqa: E402
import nghe_sua  # noqa: E402

sys.path.insert(0, str(Path(__file__).parent))
import _e2e_achieve_harness as harness  # noqa: E402
import _e2e_pilot_guard as pilot_guard  # noqa: E402

sent_frames = []


async def capture_frame(frame):
    sent_frames.append(frame)


async def do_nothing(*args, **kwargs):
    pass


def scripted_turn(mode):
    """A stand-in for _do_turn: maybe report a final, then cancel, fail or return."""

    async def fake_do_turn(conv_sid, *args, **kwargs):
        if mode in ('ok', 'cancel_after_final', 'error_after_final'):
            main._engine_outcome_note(conv_sid, plain_final)
        if mode.startswith('cancel'):
            raise asyncio.CancelledError()
        if mode == 'error_after_final':
            raise RuntimeError('lưu lượt hỏng')
        return 'xong'

    return fake_do_turn


import turn_context  # noqa: E402  - run_turn tags the turn identity for tool hooks


def noop(*args):
    return None


# Every global name the body of run_turn reaches for, with a harmless stand-in.
run_turn_globals = {
    'asyncio': asyncio,
    'sys': sys,
    'time': time,
    'uuid': uuid,
    'nghe_sua': nghe_sua,
    'localefmt': localefmt,
    'turn_context': turn_context,
    'store': types.SimpleNamespace(get_session=lambda sid: None),
    'send_raw': capture_frame,
    '_persist_turn': do_nothing,
    '_resonance_turn_agent': noop,
    # A1: the session's agent; test_resonance_a1_turn_agent covers it.
    '_session_assistant': lambda *args: '',
    '_CHAT_RUNTIME': types.SimpleNamespace(finish_job=noop),
    'context_runtime': types.SimpleNamespace(
        bind_trace=noop, reset_trace=noop, event_fields=lambda *args: {}
    ),
    '_CONTEXT_RUNTIME': types.SimpleNamespace(finish=noop, note_error=noop),
    'luot_dang_chay': luot_dang_chay,
    'WEB_CHAT_PREFIX': 'web:',
    '_brain_root': lambda brain: brain,
    '_resonance_after_turn': noop,
    '_record_quality_shadow': noop,
    'tien_trinh_nen': types.SimpleNamespace(bo_tag=noop),
    'steer_inbox': __import__('steer_inbox'),
    '_engine_outcome_reset': main._engine_outcome_reset,
    '_engine_outcome_exception': main._engine_outcome_exception,
    '_engine_outcome_turn': main._engine_outcome_turn,
    '_engine_outcome_pop': main._engine_outcome_pop,
}
main_tree = ast.parse(Path(main.__file__).read_text(encoding='utf-8'))
run_turn_node = next(
    node
    for node in ast.walk(main_tree)
    if isinstance(node, ast.AsyncFunctionDef) and node.name == 'run_turn'
)
exec(
    compile(ast.Module(body=[run_turn_node], type_ignores=[]), 'main-run_turn', 'exec'),
    run_turn_globals,
)


def play_turn(mode):
    """Run the lifted run_turn once; return its last turn_done frame and every frame sent."""
    sent_frames.clear()
    run_turn_globals['_do_turn'] = scripted_turn(mode)
    try:
        asyncio.run(
            run_turn_globals['run_turn'](
                'conv-rt', 'tin', 'brain-x', 'tag', None, user_mid=5, user_text='tin'
            )
        )
    except asyncio.CancelledError:
        pass
    done_frames = [frame for frame in sent_frames if frame.get('type') == 'turn_done']
    return (done_frames[-1] if done_frames else {}), list(sent_frames)


def pilot_gate(turn_done):
    """Push a turn_done frame through the pilot runner's gate; True when it lets the turn pass."""
    checks = harness.Checks(echo=lambda *_: None)
    ledger = pilot_guard.TurnLedger(Path(tempfile.mkdtemp(prefix='rt-l-')) / 't.json', 2)
    try:
        harness.chat_turn(
            checks, ledger, 'S1', lambda: ('sid', ['response', 'turn_done'], [], 'x', turn_done)
        )
    except harness.GateClosed:
        return False, checks
    return True, checks


done, frames_sent = play_turn('cancel_after_final')
expect(
    "P2-2 run_turn thật: huỷ SAU final: có tin 'Đã dừng', turn_done mang turn_status=cancelled",
    any(frame.get('type') == 'system' for frame in frames_sent)
    and done.get('turn_status') == 'cancelled',
)
expect(
    'P2-2 huỷ sau final: engine_status vẫn nói thật là engine đã trả final (ok), nhưng lượt không hoàn tất',
    done.get('engine_status') == 'ok',
)
passed_gate, gate_checks = pilot_gate(done)
expect(
    'P2-2 huỷ sau final: cổng bộ chạy TỪ CHỐI, ghi lỗi kỹ thuật',
    not passed_gate and len(gate_checks.fails) == 1,
)


def turn_summary(done_frame):
    return done_frame.get('engine_status'), done_frame.get('turn_status')


done, _frames = play_turn('cancel_before_final')
passed_gate, _checks = pilot_gate(done)
expect(
    'P2-2 huỷ TRƯỚC final: engine unknown, lượt cancelled, cổng từ chối',
    turn_summary(done) == ('unknown', 'cancelled') and not passed_gate,
)
done, _frames = play_turn('error_after_final')
passed_gate, _checks = pilot_gate(done)
expect(
    'P2-2 ngoại lệ sau final: engine error, lượt failed, cổng từ chối',
    turn_summary(done) == ('error', 'failed') and not passed_gate,
)
done, _frames = play_turn('ok')
passed_gate, gate_checks = pilot_gate(done)
expect(
    'P2-2 đối chứng: lượt hoàn tất bình thường: ok/completed, cổng cho qua',
    turn_summary(done) == ('ok', 'completed') and passed_gate and not gate_checks.fails,
)

# The wiring inside main: run_turn resets the outcome first and attaches it to turn_done, and the
# Claude branch records both final and error events.
main_source = Path(main.__file__).read_text(encoding='utf-8')
functions = {
    node.name: node
    for node in ast.walk(ast.parse(main_source))
    if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
}
run_turn_text = ast.get_source_segment(main_source, functions['run_turn']) or ''
expect(
    'run_turn: đặt lại kết cục engine trước khi chạy lượt',
    '_engine_outcome_reset(conv_sid)' in run_turn_text,
)
expect(
    'run_turn: ngoại lệ được ghi vào kết cục',
    '_engine_outcome_exception(conv_sid, failure)' in run_turn_text,
)
expect(
    'run_turn: huỷ được ghi vào kết cục lượt',
    '_engine_outcome_turn(conv_sid, "cancelled")' in run_turn_text,
)
expect(
    'run_turn: turn_done gửi kèm engine_status',
    '**_engine_outcome_pop(conv_sid)' in run_turn_text
    and run_turn_text.index('_engine_outcome_pop') > run_turn_text.index('"turn_done"'),
)
claude_branch = ast.get_source_segment(main_source, functions['_consume_claude']) or ''
expect(
    'nhánh Claude: ghi final và error vào kết cục engine',
    'elif etype in ("final", "error"):' in claude_branch
    and '_engine_outcome_note(t.sid, event)' in claude_branch,
)

print(f"\n{'FAIL' if failed_labels else 'OK'}: {len(failed_labels)} lỗi")
raise SystemExit(1 if failed_labels else 0)
