"""T3 part J: teaching the judge with labels (design 7.6 and 2; GOAL 8.4, 12 case 21).

    python tests/run.py agent_judge_labels -v

- "Đáng lẽ nên nói" / "Nên im (chen ngang)" shift the threshold offset PER CONTEXT (clamped to
  ±0.25, 14 day half-life) and add a case; the content estimate is untouched (nothing is written
  to the Resonance store).
- With Resonance off a label is only stored and the threshold stays; only labels after
  `resumed_at` count; a direct call never teaches the judge.
- The `axis` of a T2 reaction reaches `agent_judge.label` through the feedback projector (changing
  or clearing the axis refunds the earlier shift).
- "Sao em không trả lời?" only POINTS AT the latest silent decision.
- Through the real host (main.py): `GET /agents/{slug}/judge`, `POST /agents/{slug}/judge/label`;
  building a real engine stops the test at once.
"""

import asyncio
import os
import sys
import tempfile
import time
import types
from pathlib import Path

os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
import _paths  # noqa: E402,F401  - private temp dir, removed on exit (see _paths.py)

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-judge-labels-')

from _judge_world import World, batch, check, finish, keys_in  # noqa: E402

ROLES = {'lan': 'Điều phối', 'minh': 'Quảng cáo', 'hoa': 'Kho hàng'}
DAY = 86400.0
EPSILON = 1e-6
TEAM_CTX = 'team:tm_x'

world = World('axis', roles=ROLES, enabled=('minh',))
minh, hoa, lan = world.k('minh'), world.k('hoa'), world.k('lan')


def near(value, target):
    return abs(value - target) < EPSILON


def only_minh_speaks(prompt):
    outcomes = {key: ('silent', 0.2) for key in keys_in(prompt)}
    if minh in outcomes:
        outcomes[minh] = ('speak', 0.9)
    return batch(**outcomes)


def minh_offset(context_ref=None):
    return world.js.get_offset(minh, context_ref or world.ctx, world.now[0])


def reaction_axis_shifts_context():
    """A reaction on the speak/silent axis becomes a label that shifts this context only.
    Returns Minh's volunteered decision for the later checks."""
    world.jeng.decide = only_minh_speaks
    world.now[0] = time.time() + 5  # past the resumed_at stamped when the world enabled Resonance
    world.send('Mọi người ơi ads tuần này thế nào?')
    volunteered = next(d for d in world.decisions('minh', 'message') if d['volunteer'])
    message_id = int(volunteered['message_ref'].split(':')[1])
    ledger_size = len(world.ledger.rows())

    def react(emoji, axis, nonce):
        world.runner.react(world.team_id, message_id, emoji, axis=axis, nonce=nonce)
        return world.js.get_decision(volunteered['id'])

    labelled = react(None, 'should_silent', 'ax1')
    check(
        "trục 'Nên im (chen ngang)' trên tin tự lên tiếng: nhãn applied, nguồn reaction",
        (labelled['label'], labelled['label_source'], labelled['label_effect'])
        == ('should_silent', 'reaction', 'applied'),
        labelled,
    )
    shift = minh_offset()
    check(
        'chen ngang nâng độ lệch ngưỡng +0.08 x 1.5 = +0.12 cho ĐÚNG ngữ cảnh nhóm',
        near(shift, 0.12),
        shift,
    )
    check(
        'ngưỡng của Minh ở nhóm này thành 0.72',
        world.judge.view(minh)['contexts'][0]['threshold'] == 0.72,
    )
    check('độ lệch ở ngữ cảnh khác không đổi', minh_offset(f'dm:{minh}') == 0.0)
    minh_cases = world.js.cases(minh, world.ctx)
    check(
        'thêm một ca (nhãn đúng: silent) trong đúng ngữ cảnh',
        len(minh_cases) == 1 and minh_cases[0]['label'] == 'silent',
        minh_cases,
    )
    check(
        'nhật ký changes ghi trước/sau của lần dịch',
        world.js.changes(minh)[0]['kind'] == 'label_shift',
    )
    check(
        'không đổi ước lượng nội dung: nhãn không thêm lượt hay sổ nào ở kho Cộng hưởng',
        len(world.ledger.rows()) == ledger_size,
    )
    cleared = react(None, '', 'ax2')
    check(
        'bỏ trục trên reaction: bỏ nhãn, hoàn phần đã dịch, bỏ ca',
        cleared['label'] == ''
        and abs(minh_offset()) < EPSILON
        and world.js.cases(minh, world.ctx) == [],
        cleared,
    )
    agreeing = react('love', 'should_speak', 'ax3')
    check(
        "nhãn đồng ý với quyết định (nói và 'Đáng lẽ nên nói'): không dịch, chỉ thêm ca",
        agreeing['label'] == 'should_speak'
        and agreeing['label_delta'] == 0
        and len(world.js.cases(minh, world.ctx)) == 1,
        agreeing,
    )
    return volunteered


def silent_case_and_resume_rules():
    """Decision history: a silent case that never produced a message, then a direct call."""
    hoa_silent = world.decisions('hoa', 'message')[0]
    stored = world.judge.label(hoa_silent['id'], 'should_speak', 'owner', at=world.now[0])
    check(
        'ca im không tin, Cộng hưởng của Hoa TẮT: nhãn stored_only, ngưỡng không đổi',
        stored['effect'] == 'stored_only'
        and world.js.get_offset(hoa, world.ctx, world.now[0]) == 0.0,
        stored,
    )
    world.gs.agent_set_enabled(world.owner, 'hoa', True)
    resumed = world.gs.resumed_at(hoa, world.ctx)
    early = world.judge.label(hoa_silent['id'], 'should_silent', 'owner', at=resumed - 10)
    check(
        'nhãn có trước resumed_at: stored_before_resume (bật lại không phát lại)',
        early['effect'] == 'stored_before_resume',
        early,
    )
    late = world.judge.label(hoa_silent['id'], 'should_speak', 'owner', at=resumed + 10)
    shift = world.js.get_offset(hoa, world.ctx, resumed + 10)
    check(
        "nhãn sau resumed_at: 'Đáng lẽ nên nói' trên ca im hạ ngưỡng -0.05 x 1.5",
        late['effect'] == 'applied' and near(shift, -0.075),
        (late, shift),
    )
    direct_call = world.decisions('lan', 'direct')[0]
    on_direct = world.judge.label(
        direct_call['id'], 'should_silent', 'owner', at=world.now[0] + 100
    )
    check(
        'lời gọi trực tiếp không dạy phán xử: stored_direct, không dịch',
        on_direct['effect'] == 'stored_direct'
        and world.js.get_offset(lan, world.ctx, world.now[0]) == 0.0,
        on_direct,
    )


def clamp_and_half_life(volunteered):
    context_ref = 'team:clamp'
    start = world.now[0]
    for index in range(6):
        fresh = world.js.add_decision(
            {
                'agent_key': minh,
                'context_ref': context_ref,
                'source_event': f'msg:{9000 + index}',
                'kind': 'message',
                'verdict': 'silent',
            },
            now=start,
        )
        world.judge.label(fresh, 'should_speak', 'owner', at=start + 10)
    clamped = world.js.get_offset(minh, context_ref, start + 10)
    check("kẹp: 6 nhãn 'nên nói' dừng ở -0.25", near(clamped, -0.25), clamped)
    check(
        'nửa đời 14 ngày: sau 14 ngày còn một nửa',
        near(world.js.get_offset(minh, context_ref, start + 10 + 14 * DAY), -0.125),
    )
    world.judge.set_offset(minh, context_ref, 0.9, 'review')
    check(
        'set_offset (phần L) cũng bị kẹp ±0.25 và ghi changes',
        world.js.get_offset(minh, context_ref, world.now[0]) == 0.25
        and world.js.changes(minh)[0]['kind'] == 'offset_set',
    )
    check(
        'nhãn sai giá trị bị từ chối',
        world.judge.label(volunteered['id'], 'maybe', 'owner')['reason'] == 'bad_label',
    )


def why_no_answer_hint():
    world.send('Sao Hoa không trả lời vậy?', mentions=['hoa'])
    last_owner = [m for m in world.messages() if m['author_kind'] == 'owner'][-1]
    hint = (last_owner.get('meta') or {}).get('judge_hint')
    check(
        "'Sao ... không trả lời?' chỉ GỢI Ý quyết định im gần nhất của người được nhắc (không tự sửa)",
        hint
        and hint['agent_key'] == hoa
        and world.js.get_decision(hint['decision_id'])['verdict'] in ('silent', 'wait'),
        hint,
    )


volunteered_decision = reaction_axis_shifts_context()
silent_case_and_resume_rules()
clamp_and_half_life(volunteered_decision)
why_no_answer_hint()

# ----- through the real host: decision history route and the fix button -----
BRAIN = Path(tempfile.mkdtemp(prefix='naota-judge-labels-brain-'))
(BRAIN / 'agents').mkdir()
for slug in ('lan', 'minh'):
    profile = f'---\nname: {slug.capitalize()}\nrole: Thành viên\n---\nBạn là {slug}.\n'
    (BRAIN / 'agents' / f'{slug}.md').write_text(profile, encoding='utf-8', newline='\n')
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


class RealEngineUsed(AssertionError):
    pass


def refuse_real_engine(*args, **kwargs):
    raise RealEngineUsed('test tried to build or call a REAL engine')


def block_real_engines():
    """Close every route to a real engine; hand back the original judge ask for the guard check."""
    main.team_engine.build = refuse_real_engine
    main._reply_policy_sandbox_engine = refuse_real_engine
    original_ask = main._agent_judge_ask
    main._agent_judge_ask = refuse_real_engine
    return original_ask


def host_label_routes():
    """Seeds Lan's decisions in the host's own stores, exercises the routes, returns Lan's key."""
    store = main._resonance_store()
    owner = main.resonance_store.Principal('owner', 'owner', main._brain_key(str(BRAIN)))
    lan_key = store.agent_register(owner, 'lan')['agent_key']
    store.agent_register(owner, 'minh')
    main._agent_judge().record_direct(lan_key, TEAM_CTX, 'msg:1')
    judge_store = main._agent_judge_store(create=False)
    silent_id = judge_store.add_decision(
        {
            'agent_key': lan_key,
            'context_ref': TEAM_CTX,
            'source_event': 'msg:2',
            'kind': 'message',
            'verdict': 'silent',
            'silence_code': 'no_signal',
        }
    )
    client = TestClient(main.app, base_url='http://127.0.0.1:8080')
    query = f'?brain={BRAIN}'

    def post_label(slug, body):
        return client.post(f'/agents/{slug}/judge/label{query}', json=body)

    listing = client.get(f'/agents/lan/judge{query}')
    contexts = (listing.json().get('judge') or {}).get('contexts') or []
    by_context = {c['context_ref']: c for c in contexts}
    team_rows = by_context.get(TEAM_CTX, {}).get('decisions', [])
    check(
        'GET /agents/{slug}/judge: 200, ngữ cảnh nhóm có cả ca im không tin',
        listing.status_code == 200
        and any(r['decision_id'] == silent_id and r['verdict'] == 'silent' for r in team_rows),
        listing.text[:300],
    )
    check('GET judge: luôn có ngữ cảnh chat riêng (nơi áp dụng)', f'dm:{lan_key}' in by_context)
    filtered = client.get(f'/agents/lan/judge{query}&context_ref=team:tm_x')
    check(
        'GET judge lọc một ngữ cảnh (hàng thành viên nhóm)',
        [c['context_ref'] for c in filtered.json()['judge']['contexts']] == [TEAM_CTX],
    )
    saved = post_label('lan', {'decision_id': silent_id, 'label': 'should_speak'})
    check(
        'POST label: 200, nhãn lưu (Cộng hưởng tắt: stored_only)',
        saved.status_code == 200
        and saved.json()['effect'] == 'stored_only'
        and judge_store.get_decision(silent_id)['label'] == 'should_speak',
        saved.text[:300],
    )
    foreign = post_label('minh', {'decision_id': silent_id, 'label': 'should_speak'})
    check(
        'POST label quyết định của trợ lý khác: 404',
        foreign.status_code == 404,
        foreign.status_code,
    )
    bad_label = post_label('lan', {'decision_id': silent_id, 'label': 'promote'})
    check('POST label sai nhãn: 400', bad_label.status_code == 400)
    check(
        'POST label thiếu mã: 400', post_label('lan', {'label': 'should_speak'}).status_code == 400
    )
    emptied = post_label('lan', {'decision_id': silent_id, 'label': ''})
    check(
        'POST label rỗng: bỏ nhãn',
        emptied.status_code == 200 and judge_store.get_decision(silent_id)['label'] == '',
    )
    return lan_key


def real_engine_guard(original_ask):
    """Shared guard: a real judge engine is never built inside a test."""
    check(
        '_paths đặt NAOTA_NO_REAL_JUDGE_ENGINE cho mọi test Python',
        os.environ.get('NAOTA_NO_REAL_JUDGE_ENGINE') == '1',
    )
    built = []
    main._reply_policy_sandbox_engine = lambda *a, **k: built.append(1) or refuse_real_engine()
    source = Path(main.__file__).read_text(encoding='utf-8')
    ask_body = source[
        source.index('async def _agent_judge_ask') : source.index('def _agent_judge_engine_label')
    ]
    check(
        '_agent_judge_ask kiểm chốt TRƯỚC khi dựng engine',
        ask_body.index('NAOTA_NO_REAL_JUDGE_ENGINE')
        < ask_body.index('_reply_policy_sandbox_engine('),
    )
    try:
        asyncio.run(original_ask('x', 'agent_judge', None))
        stopped = False
    except main.agent_judge.EngineUnavailable:
        stopped = True
    check(
        'có chốt: lượt phán xử dừng bằng EngineUnavailable (hoàn lượt), không dựng engine',
        stopped and built == [],
    )


def pulse_view_adapter(lan_key):
    """The adapter that registers the "judge" part into part P's pulse frame."""
    check(
        'chưa có phần P (agent_pulse_host): bộ chuyển không làm gì, không lỗi',
        'agent_pulse_host' in sys.modules or main._register_judge_view_part() is False,
    )
    parts = {}
    stand_in = types.ModuleType('agent_pulse_host')
    stand_in.register_view_part = lambda name, fn: parts.__setitem__(name, fn)
    sys.modules['agent_pulse_host'] = stand_in
    main._JUDGE_VIEW_REGISTERED[0] = False
    check(
        "có phần P: đăng ký đúng một phần tên 'judge'",
        main._register_judge_view_part() is True and list(parts) == ['judge'],
    )
    view = parts['judge'](lan_key)
    check(
        "phần 'judge' trả khung nhìn quyết định của đúng agent",
        view['name'] == 'judge'
        and view['agent_key'] == lan_key
        and any(c['context_ref'] == TEAM_CTX for c in view['contexts']),
        view,
    )
    check(
        'đăng ký một lần (gọi lại không đăng ký thêm)',
        main._register_judge_view_part() is True and len(parts) == 1,
    )
    del sys.modules['agent_pulse_host']


judge_ask_before_block = block_real_engines()
host_lan_key = host_label_routes()
real_engine_guard(judge_ask_before_block)
pulse_view_adapter(host_lan_key)
finish()
