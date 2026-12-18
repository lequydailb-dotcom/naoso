"""Resonance M2: the message id and the user's words survive the voice branches and the re-run turn (review).

    python tests/run.py resonance_mvp_handoff -v

More than an AST read: the WHOLE `run_turn`, `run_voice_turn` and `_start_resumed_turn` functions
are lifted out of main.py and run against fake services (voice brain, _do_turn, runtime). The fake
`_do_turn` calls the real naota_goal tool the way the main brain would, so the test can see that
the turn ledger and the tool get the right message id and the user's exact words (UI context block
stripped, no host note attached), and that one message creates only one goal. The setup follows
ChatGPT's independent check script from review round 2. No model, microphone or real voice service
is used.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import ast
import asyncio
import os
import sys
import tempfile
import time
import types
import uuid
from pathlib import Path

_STATE = tempfile.mkdtemp(prefix='naota-resonance-m2h-')
os.environ['NAOTA_STATE_DIR'] = _STATE

import localefmt  # noqa: E402
import luot_dang_chay  # noqa: E402
import nghe_sua  # noqa: E402
import plugins_host  # noqa: E402
import resonance as R  # noqa: E402
import resonance_store as RS  # noqa: E402
import sessions  # noqa: E402
import steer_inbox  # noqa: E402
import turn_context  # noqa: E402  - run_turn tags the turn identity for tool hooks
import voice_brain  # noqa: E402

_fails = []
LIFTED_FUNCTIONS = ('run_turn', 'run_voice_turn', '_start_resumed_turn')


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


def ignore(*_args):
    return None


async def ignore_async(*_args, **_kwargs):
    pass


BRAIN = str(Path(tempfile.mkdtemp(prefix='brain-h-')).resolve())
naota_principal = RS.Principal('agent', 'naota', BRAIN)
goals = RS.GoalStore()
import _resonance_agent as RA  # noqa: E402  - A1: the tool only runs in a turn of an enabled agent

RA.preapprove()  # A4: the owner allows the scope right after creating it (D1); see _resonance_agent.preapprove
enabled_agent = RA.enable(goals, BRAIN)
_, tool_routes = plugins_host.plugin_tools('full', BRAIN, scope_vault=False)
goal_tool = tool_routes['naota_goal']['call']

ORIGINAL = 'Theo dõi hồ sơ đến ngày 11/10/2026, cần đủ 10 hồ sơ.'
PROPOSAL = {
    'understanding': 'Theo dõi hồ sơ',
    'stage': 'delivery',
    'relevant_quote': 'Theo dõi hồ sơ',
    'criteria': [{'description': 'Anh xác nhận báo cáo', 'evaluator': 'human_confirmation'}],
    'horizon': {
        'kind': 'deadline',
        'at_iso': '2026-10-11T23:00:00+07:00',
        'from_user': True,
        'quote': 'đến ngày 11/10/2026',
    },
    'targets': [{'text': '10 hồ sơ', 'quote': 'cần đủ 10 hồ sơ'}],
}

session_store = sessions.SessionStore(str(Path(_STATE) / 'sessions.db'))
SID = session_store.get_or_create(None, brain=BRAIN, engine='test', model='test')
# What the page sends: a UI context block in front of the user's words.
PROMPT = '[NGỮ CẢNH GIAO DIỆN: trang=chat]\n\n' + ORIGINAL
MID = session_store.append_message(SID, 'user', PROMPT)

turns_seen = []
spawned_jobs = []
tool_replies = []


async def fake_do_turn(conv_sid, message, *_args, user_mid=0, user_text=None, **_kwargs):
    live_turn = luot_dang_chay.doan_luot(BRAIN) or {}
    turns_seen.append(
        {
            'live_mid': live_turn.get('msg_id'),
            'live_text': live_turn.get('user_text'),
            'mid': user_mid,
            'text': user_text,
            'message': message,
        }
    )
    tool_replies.append(await goal_tool({'op': 'create', **PROPOSAL}))
    return 'xong'


async def voice_brain_says_skip(*_args):
    yield 'NAOTA_BO_QUA: tạp âm'


async def voice_brain_ready(*_args):
    return types.SimpleNamespace(stream=voice_brain_says_skip, provider='test', model='test')


async def voice_brain_broken(*_args):
    raise RuntimeError('giả lập bộ não giọng không dùng được')


voice_proxy = types.SimpleNamespace(**vars(voice_brain))
voice_proxy.get_brain = voice_brain_ready
voice_proxy.xoa_loi_lan_nhanh = ignore
voice_proxy.ghi_loi_lan_nhanh = ignore
fake_runtime = types.SimpleNamespace(
    finish_job=ignore,
    get_job=ignore,
    register_job=lambda sid, task, *_args, **_kwargs: spawned_jobs.append(task),
)


def session_agent(*_args):
    # A1: resolving the session's agent has its own test (test_resonance_a1_turn_agent); here
    # the session belongs to the enabled agent.
    return {
        'key': enabled_agent['agent_key'],
        'slug': RA.SLUG,
        'config_version': enabled_agent['config_version'],
    }


namespace = dict(
    asyncio=asyncio,
    sys=sys,
    time=time,
    uuid=uuid,
    voice_brain=voice_proxy,
    nghe_sua=nghe_sua,
    turn_context=turn_context,
    localefmt=localefmt,
    store=session_store,
    send_raw=ignore_async,
    _persist_turn=ignore_async,
    _CHAT_RUNTIME=fake_runtime,
    context_runtime=types.SimpleNamespace(
        bind_trace=ignore, reset_trace=ignore, event_fields=lambda *_args: {}
    ),
    _CONTEXT_RUNTIME=types.SimpleNamespace(finish=ignore, note_error=ignore, start_turn=ignore),
    luot_dang_chay=luot_dang_chay,
    WEB_CHAT_PREFIX='web:',
    _brain_root=lambda brain: brain,
    _do_turn=fake_do_turn,
    _resonance_after_turn=ignore,
    _resonance_turn_agent=session_agent,
    _session_assistant=lambda *_args: '',
    # The engine outcome sent with turn_done (pilot 4) is tested in test_turn_engine_status.
    _engine_outcome_reset=ignore,
    _engine_outcome_exception=ignore,
    _engine_outcome_pop=lambda *_args: {},
    _engine_outcome_turn=ignore,
    _record_quality_shadow=ignore,
    tien_trinh_nen=types.SimpleNamespace(bo_tag=ignore),
    steer_inbox=steer_inbox,
)
main_tree = ast.parse((SERVER / 'main.py').read_text(encoding='utf-8'))
lifted = [
    next(
        node
        for node in ast.walk(main_tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name
    )
    for name in LIFTED_FUNCTIONS
]
exec(compile(ast.Module(body=lifted, type_ignores=[]), 'main-nested-handlers', 'exec'), namespace)


def check_turn(index, label):
    turn = turns_seen[index] if len(turns_seen) > index else {}
    check(
        f'{label}: sổ lượt và _do_turn nhận đúng id tin gốc',
        turn.get('live_mid') == MID and turn.get('mid') == MID,
    )
    check(
        f'{label}: lời người dùng đúng nguyên văn, đã bóc khối ngữ cảnh giao diện, không kèm ghi chú host',
        turn.get('live_text') == ORIGINAL and turn.get('text') == ORIGINAL,
    )
    check(
        f'{label}: tool naota_goal chạy được trong lượt (không bị từ chối vì thiếu id)',
        len(tool_replies) > index and not tool_replies[index].startswith('ERROR'),
    )


def open_goal_count():
    return len(goals.list_open(naota_principal))


async def run_scenarios():
    voice_turn = namespace['run_voice_turn']
    # The voice brain says skip (keep the original words): hand over to the main brain with the
    # heard-sentence note.
    await voice_turn(SID, PROMPT, BRAIN, 'tag', None, {}, user_mid=MID)
    check_turn(0, 'giọng nói, giữ câu gốc')
    check(
        'giọng nói, giữ câu gốc: prompt gửi bộ não chính CÓ ghi chú câu nghe, nhưng lời căn cứ thì không',
        len(turns_seen) > 0
        and voice_brain.GHI_CHU_CAU_NGHE in turns_seen[0]['message']
        and voice_brain.GHI_CHU_CAU_NGHE not in turns_seen[0]['text'],
    )
    # The voice brain is broken: fall back to the main brain.
    voice_proxy.get_brain = voice_brain_broken
    await voice_turn(SID, PROMPT, BRAIN, 'tag', None, {}, user_mid=MID)
    check_turn(1, 'giọng nói, rơi về bộ não chính')
    # Re-run after a quota stop, with the original turn's id and words.
    await namespace['_start_resumed_turn'](
        SID, PROMPT, BRAIN, 1, 'hết hạn mức', user_mid=MID, user_text=ORIGINAL
    )
    await asyncio.gather(*spawned_jobs)
    check_turn(2, 'chạy lại sau hạn mức')
    check(
        'ba lượt trên cùng một tin chỉ tạo MỘT mục tiêu',
        open_goal_count() == 1
        and goals.find_by_key(naota_principal, R.message_ref(SID, MID)) is not None,
    )
    # A turn with no id (a channel without support, or text the host opened itself): the tool
    # refuses and creates nothing.
    await namespace['run_turn'](SID, 'Theo dõi hồ sơ giúp anh', BRAIN, 'tag', None)
    check(
        'run_turn không có id tin: tool từ chối, không tạo mục tiêu',
        tool_replies[-1].startswith('ERROR') and open_goal_count() == 1,
    )


try:
    asyncio.run(run_scenarios())
finally:
    session_store._conn.close()

if _fails:
    print(f'\n{len(_fails)} FAIL:', _fails)
    sys.exit(1)
print('\nOK')
