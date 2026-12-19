"""T3: the seams between the adaptive pulse (P), the judge (J) and team learning (L), exercised
through the real main.py.

    python tests/run.py t3_integration -v

No model is ever called: a guard STOPS the test the moment any path tries to build a real engine
(team engine, chat, Resonance, judge). Checked: the pulse loop builds the judge, the
related_review / wait_unblocked / reaction_review reasons have someone serving them, the judge's
sender posts proactive messages into the right chat, and the pulse page's "judge" section works.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-t3-int-')
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
BRAIN = Path(tempfile.mkdtemp(prefix='naota-t3-int-brain-'))
agents_dir = BRAIN / 'agents'
agents_dir.mkdir()
lan_profile = '---\nname: Lan\nrole: Trợ lý\n---\nBạn là Lan.\n'
(agents_dir / 'lan.md').write_text(lan_profile, encoding='utf-8', newline='\n')

import main  # noqa: E402
import agent_judge  # noqa: E402
import agent_pulse_host  # noqa: E402
import resonance_store  # noqa: E402

failures = []


def check(label, passed, detail=''):
    tail = f'  {str(detail)[:400]}' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failures.append(label)


class RealEngineUsed(AssertionError):
    pass


def refuse_real_engine(*_args, **_kwargs):
    raise RealEngineUsed('test tried to build a REAL engine')


main.team_engine.build = refuse_real_engine
main.claude_engine = refuse_real_engine
main.CodexCLI = refuse_real_engine
check(
    'chốt phán xử không dựng engine thật đang bật cho test',
    os.environ.get('NAOTA_NO_REAL_JUDGE_ENGINE') == '1',
)

goals = main._resonance_store()
brain_key = main._brain_key(str(BRAIN))
lan = goals.agent_set_enabled(resonance_store.Principal('owner', 'owner', brain_key), 'lan', True)
lan_key = lan['agent_key']
lan_dm = f'dm:{lan_key}'


def judge():
    return main._AGENT_JUDGE[0]


pulse = main._pulse_host()
check(
    'vòng nhịp dựng bộ phán xử cùng lúc (sau khởi động lại lý do chờ có người phục vụ)',
    judge() is not None,
)
served_codes = set(agent_pulse_host._REASON_HANDLERS)
check(
    'lý do related_review và wait_unblocked có hàm phục vụ của bộ phán xử',
    {'related_review', 'wait_unblocked'} <= served_codes,
)
check("bộ phán xử có hàm gửi tin (không còn 'no_sender')", main._judge_send in judge()._senders)
check(
    'host nhịp nối payload phán xử của nhóm (judge_daily qua runner._judge_caps, review T3 J P1); chat riêng rỗng',
    pulse.deps.judge_payload(lan_dm) == {} and main._learn_judge_payload(lan_dm) == {},
)

pulse_view = agent_pulse_host.view(goals, lan_key)
sections = pulse_view['parts']
check(
    "trang nhịp có mục 'judge' của bộ phán xử, không lỗi chữ ký",
    'judge' in sections and 'error' not in (sections['judge'] or {}),
    sections.get('judge'),
)

chat_store = main.get_store()
dm_session = chat_store.create_session(brain=str(BRAIN), channel='agent:lan')
main._pulse_dm_session = lambda key: (dm_session, 'lan')
count_before = len(chat_store.get_messages(dm_session))
posted = main._judge_send(
    {'agent_key': lan_key, 'context_ref': lan_dm, 'decision_id': 7, 'source_event': 'goal:g1'},
    {'draft': 'Anh xem giúp mục tiêu g1'},
    'send',
)
dm_messages = chat_store.get_messages(dm_session)
newest = dm_messages[-1]
check(
    'hàm gửi của bộ phán xử đăng đúng một tin chủ động vào chat riêng của trợ lý',
    posted
    and len(dm_messages) == count_before + 1
    and newest['role'] == 'assistant'
    and 'mục tiêu g1' in newest['content'],
    (posted, dm_messages[-1:]),
)
blank_draft = main._judge_send(
    {'agent_key': lan_key, 'context_ref': lan_dm}, {'draft': ' '}, 'send'
)
check('hàm gửi bỏ qua bản nháp rỗng', blank_draft is None)

# ---- part L: reaction review, the lessons section, daily budget, its own sender ----
import asyncio  # noqa: E402
import agent_budget  # noqa: E402
import agent_ledger  # noqa: E402
import agent_review  # noqa: E402

check(
    'lý do reaction_review có hàm phục vụ của phần L',
    'reaction_review' in agent_pulse_host._REASON_HANDLERS,
)
lessons = sections.get('lessons')
check(
    "trang nhịp có mục 'lessons' của phần L (chữ ký fn(store, agent_key)), không lỗi",
    'lessons' in sections
    and 'error' not in (sections['lessons'] or {})
    and sections['lessons'].get('slug') == 'lan',
    lessons,
)
check(
    'hạn mức ngày import được và nối kho mặc định (P và J gọi lười try_spend(key, purpose))',
    all(
        agent_budget.try_spend(lan_key, purpose) == (True, '')
        for purpose in ('scan', 'proactive_judge')
    ),
)
main._learn_register_sender()
review_sender = agent_review.ReviewHost.on_judge_send
check(
    'bộ gửi riêng của lượt xem xét reaction đã đăng ký với bộ phán xử',
    any(getattr(sender, '__func__', None) is review_sender for sender in judge()._senders),
)
review_draft = main._judge_send(
    {'agent_key': lan_key, 'context_ref': lan_dm, 'decision_id': 8},
    {'draft': 'Bản sửa', 'origin': 'reaction_review'},
    'send',
)
check(
    'hàm gửi chung của phán xử bỏ qua tin của lượt xem xét reaction (không gửi hai lần)',
    review_draft is None,
)
answer_id = chat_store.append_message(dm_session, 'assistant', 'Câu trả lời của Lan')
reaction = chat_store.set_dm_reaction(
    dm_session, answer_id, value='sad', reasons=['too_long'], nonce='t3int-1', agent_key=lan_key
)
main._feedback_projector().project('dm', reaction['log_id'])
wake_reasons = agent_ledger.WakeReasons(goals)
pending_reviews = wake_reasons.reasons(agent_key=lan_key, code='reaction_review', status='pending')
check('reaction trên tin của trợ lý bật Auto tạo lý do reaction_review', len(pending_reviews) == 1)
review_result = {}
ledger_rows = []
if pending_reviews:
    review_result = asyncio.run(agent_review.default().serve_reaction_review(pending_reviews[0]))
    ledger_rows = agent_ledger.CallLedger(goals).rows(reason_ref=f"wr:{pending_reviews[0]['id']}")
check(
    'lượt xem xét qua main.py: chốt chặn engine thật, lượt hoàn, lý do giữ pending',
    review_result.get('outcome') == 'engine_error'
    and ledger_rows
    and ledger_rows[0]['status'] == 'refunded'
    and agent_ledger.WakeReasons(goals).get(pending_reviews[0]['id'])['status'] == 'pending',
    (review_result, ledger_rows),
)

check(
    'ghép T3: nhãn của chủ không mở cửa sổ quay lại (móc policy_change của phán xử là no-op có chủ đích)',
    judge().policy_change is main._judge_policy_change_noop,
)

verdict = 'FAIL' if failures else 'PASS'
print(f'\n{verdict} - test_t3_integration: {len(failures)} lỗi')
raise SystemExit(1 if failures else 0)
