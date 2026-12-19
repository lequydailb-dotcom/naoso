"""T3 review, part J, P2-2: the "no real judge engine in tests" latch has no side door.

    python tests/run.py t3_fix_judge_guard -v

Before the fix NAOTA_NO_REAL_JUDGE_ENGINE was only checked inside `main._agent_judge_ask`; an
engine handed in by the caller (`judge_proactive(engine=...)`, `ctx["ask"]`) or set through
`Judge(ask=...)` went straight to a model. Now `Judge._run_engine` and `_run_engine_claimed`
refuse ANY ask function not marked with `agent_judge.mark_test_fake`: the call slot is refunded
and nothing runs. Every engine below is a stand-in that counts its calls, so a broken latch
turns this test red instead of reaching a real model.
"""

import asyncio
import json
import os

os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)

from _judge_world import ROOT, World, batch, check, finish, keys_in  # noqa: E402
import agent_judge  # noqa: E402

check(
    '_paths đặt chốt NAOTA_NO_REAL_JUDGE_ENGINE=1',
    os.environ.get('NAOTA_NO_REAL_JUDGE_ENGINE') == '1',
)


class CallCounter:
    """An unmarked stand-in for the model ask function; it only counts calls (0 if the latch holds)."""

    def __init__(self, reply):
        self.calls = 0
        self.reply = reply

    async def __call__(self, prompt, purpose, started):
        self.calls += 1
        started()
        if callable(self.reply):
            return self.reply(prompt)
        return self.reply


SPEAK_VERDICT = json.dumps({'verdict': 'speak', 'score': 0.95, 'reason': 'x'})


def judge_direct(world, agent, draft, event, **extra):
    """Run judge_proactive for `agent` in its own DM context."""
    return asyncio.run(
        world.judge.judge_proactive(
            agent_key=agent, context_ref=f'dm:{agent}', draft=draft, source_event=event, **extra
        )
    )


# ---- 1. unmarked Judge(ask=...): the DM never calls it and the slot is refunded ----
solo = World('guard-dm', enabled=('lan',))
lan = solo.k('lan')
unmarked = CallCounter(SPEAK_VERDICT)
solo.judge.ask = unmarked
first = judge_direct(solo, lan, 'Nháp', 'g:1')
check('Judge(ask) chưa đánh dấu: không bao giờ được gọi', unmarked.calls == 0, unmarked.calls)
check(
    'Judge(ask) chưa đánh dấu: im với engine_unavailable',
    first['verdict'] == 'silent' and first['silence_code'] == 'engine_unavailable',
    first,
)
ledger_rows = solo.judge_calls()
check(
    'Judge(ask) chưa đánh dấu: dòng sổ được hoàn (không tính trần)',
    ledger_rows and all(row['status'] == 'refunded' for row in ledger_rows),
    ledger_rows,
)

# ---- 2. an unmarked engine= passed by the caller ----
solo.judge.ask = agent_judge.mark_test_fake(CallCounter(SPEAK_VERDICT))
injected = CallCounter(SPEAK_VERDICT)
second = judge_direct(solo, lan, 'Nháp 2', 'g:2', engine=injected)
check(
    'judge_proactive(engine=...) chưa đánh dấu: không gọi, im engine_unavailable',
    injected.calls == 0 and second['silence_code'] == 'engine_unavailable',
    (injected.calls, second),
)

# ---- 3. an unmarked ctx["ask"] for a team batch ----
crew = World(
    'guard-team',
    enabled=('lan', 'minh', 'hoa'),
    roles={'minh': 'doanh thu', 'hoa': 'doanh thu'},
)


def everyone_speaks(prompt):
    return batch(**{agent: ('speak', 0.9) for agent in keys_in(prompt)})


team_ask = CallCounter(everyone_speaks)
minh_card = {
    'agent_key': crew.k('minh'),
    'name': 'Minh',
    'role_text': 'doanh thu',
    'order': 1,
    'open_jobs': [],
    'recent_texts': [],
}
owner_message = {
    'id': 991,
    'text': 'Cả nhóm ơi doanh thu tháng này sao?',
    'author_kind': 'owner',
    'mentions': [],
}
team_context = {
    'team_id': crew.team_id,
    'team_name': 'Đội',
    'context_ref': crew.ctx,
    'kind': 'message',
    'source_event': 'msg:991',
    'root_ref': 'msg:991',
    'message': owner_message,
    'members': [minh_card],
    'caps': {'judge_daily': None, 'k': 1},
    'history': [{'who': 'Chủ', 'text': 'x'}],
    'ask': team_ask,
}
team_verdicts = asyncio.run(crew.judge.judge_team_message(team_context))
check("ctx['ask'] chưa đánh dấu: lô nhóm không gọi engine", team_ask.calls == 0, team_ask.calls)
all_unavailable = all(
    item['verdict'] == 'silent' and item['silence_code'] == 'engine_unavailable'
    for item in team_verdicts
)
check(
    "ctx['ask'] chưa đánh dấu: ứng viên im engine_unavailable, không ai tự lên tiếng",
    team_verdicts and all_unavailable,
    team_verdicts,
)

# ---- 4. a DM re-judged through an already claimed reason (_run_engine_claimed) ----
waiting = World('guard-claimed', enabled=('lan',))
waiting_lan = waiting.k('lan')
scripted = ['{"verdict":"wait","score":0.5,"reason":"đợi","wait_for":["owner_message"]}']
waiting.jeng.decide = lambda prompt: scripted.pop(0)
held = judge_direct(waiting, waiting_lan, 'Nháp chờ', 'g:4')
check('chuẩn bị: lần đầu chờ (engine giả đã đánh dấu chạy được)', held['verdict'] == 'wait', held)
late_ask = CallCounter(SPEAK_VERDICT)
waiting.judge.ask = late_ask
waiting.now[0] += 5
released = waiting.judge.release_waits(f'dm:{waiting_lan}', {'kind': 'owner_message'})
rejudged = asyncio.run(waiting.judge.process_released(released))
check(
    'xét lại qua lý do đã nhận: hàm hỏi chưa đánh dấu không được gọi',
    late_ask.calls == 0,
    late_ask.calls,
)
check(
    'xét lại qua lý do đã nhận: kết cục im, không gửi',
    all(item['verdict'] == 'silent' for item in rejudged),
    rejudged,
)

# ---- 5. a marked stand-in still runs ----
marked = CallCounter(SPEAK_VERDICT)
solo.judge.ask = agent_judge.mark_test_fake(marked)
fifth = judge_direct(solo, lan, 'Nháp 5', 'g:5')
check(
    'engine giả đã đánh dấu: được gọi đúng một lần và quyết định nói',
    marked.calls == 1 and fifth['verdict'] == 'speak',
    (marked.calls, fifth),
)
plain_blocked = agent_judge.real_engine_blocked(CallCounter(''))
marked_blocked = agent_judge.real_engine_blocked(agent_judge.mark_test_fake(CallCounter('')))
check(
    'real_engine_blocked: hàm thường bị chặn, hàm đã đánh dấu không',
    plain_blocked and not marked_blocked,
)


# ---- 6. the latch is set in one place and compared the same way ----
def source(*parts):
    return ROOT.joinpath(*parts).read_text(encoding='utf-8')


def comes_before(text, first_marker, later_marker):
    return text.index(first_marker) < text.index(later_marker)


runner = source('tests', 'run.py')
check(
    'tests/run.py đặt NAOTA_NO_REAL_JUDGE_ENGINE=1 cho MỌI tiến trình test',
    'NAOTA_NO_REAL_JUDGE_ENGINE="1"' in runner and 'NAOTA_NO_REAL_REVIEW_ENGINE="1"' in runner,
)
server_main = source('server', 'main.py')
ask_start = server_main.index('async def _agent_judge_ask')
ask_end = server_main.index('def _agent_judge_engine_label')
check(
    'main._agent_judge_ask so `== "1"` (cùng phép so với agent_judge và _learn_engine_for)',
    'os.environ.get("NAOTA_NO_REAL_JUDGE_ENGINE") == "1"' in server_main[ask_start:ask_end],
)
LATCH_LINE = "os.environ['NAOTA_NO_REAL_JUDGE_ENGINE'] = '1'"
LATCH_KEY = "os.environ['NAOTA_NO_REAL_JUDGE_ENGINE']"
phase8 = source('tests', 'python', 'test_adaptive_context_phase8.py')
check(
    'test_adaptive_context_phase8 đặt chốt trước khi nạp máy chủ',
    LATCH_LINE in phase8 and comes_before(phase8, LATCH_KEY, 'import config'),
)
pilot = source('tests', 'python', '_a5_pilot_server.py')
check(
    'pilot A5 dry đặt chốt trước khi nạp main',
    LATCH_LINE in pilot and comes_before(pilot, LATCH_KEY, 'import main'),
)

finish()
