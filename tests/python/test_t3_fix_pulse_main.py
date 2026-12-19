"""T3 review, part P: main.py's spontaneous post, propose and enqueue paths act only in scope.

    python tests/run.py t3_fix_pulse_main -v

- P P2-1: `_pulse_post`, `_pulse_propose`, `_pulse_enqueue`, `_learn_send` and the judge's send
  hook (`_judge_send`) post only into an ACTIVE team where the agent is a CURRENT member. Before
  the fix an agent that had left a team (or whose team was paused or archived) could still post
  proactive messages into it.

No model is ever called: a guard STOPS the test at once if any path builds a real engine.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-fix-pm-')
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
BR = Path(tempfile.mkdtemp(prefix='naota-fix-pm-brain-'))
_agent_file = BR / 'agents' / 'lan.md'
_agent_file.parent.mkdir()
_agent_file.write_text(
    '---\nname: Lan\nrole: Trợ lý\n---\nBạn là Lan.\n', encoding='utf-8', newline='\n'
)

import main  # noqa: E402
import resonance_store as RS  # noqa: E402
import team_store  # noqa: E402

fails = []


def check(name, cond, extra=''):
    tail = ''
    if not cond:
        fails.append(name)
        if extra:
            tail = '  ' + str(extra)[:400]
    print(('ok   ' if cond else 'FAIL ') + name + tail)


class RealEngineUsed(AssertionError):
    """Raised when any code path tries to build a real model engine."""


def _no_real_engine(*a, **k):
    raise RealEngineUsed('test tried to build a REAL engine')


main.team_engine.build = _no_real_engine
for _attr in ('claude_engine', 'CodexCLI', '_pulse_engine_for', '_team_engine_for'):
    setattr(main, _attr, _no_real_engine)
main._TEAM_API.deps.spawn = lambda coro: coro.close()

BK = main._brain_key(str(BR))
KEY = main._resonance_store().agent_set_enabled(RS.Principal('owner', 'owner', BK), 'lan', True)[
    'agent_key'
]

ss = main.get_store()
teams = main._TEAM_API.teams()
TID = team_store.new_team_id()
TSID = ss.create_session(brain=BK, channel=f'team:{TID}')
teams.create_team(BK, 'Đội A', '', TSID, team_id=TID)
teams.add_member(TID, KEY, 'lan')
CTX = f'team:{TID}'
PROACTIVE = {'proactive': True}
JOB = {'title': 'Việc', 'brief': 'b'}
REVISE = {'reply_to': 1, 'review': 'revise'}


def team_log():
    return ss.team_messages_after(TSID, 0, 500)


def post(text='x'):
    return main._pulse_post(KEY, CTX, text, PROACTIVE)


def learn():
    return main._learn_send(KEY, CTX, 'Bản sửa', REVISE)


first = post('Tin chủ động khi còn là thành viên')
check(
    'còn là thành viên của nhóm đang hoạt động: đăng được', first and first.get('message_id'), first
)

# ---- after leaving the team ----
teams.remove_member(TID, KEY)
before = len(team_log())
judge_ctx = {'agent_key': KEY, 'context_ref': CTX, 'decision_id': 1}
for label, outcome in (
    ('rời nhóm: _pulse_post không đăng', post()),
    ('rời nhóm: _pulse_propose không đăng', main._pulse_propose(KEY, CTX, JOB, 'task:1')),
    ('rời nhóm: _pulse_enqueue không xếp việc', main._pulse_enqueue(KEY, CTX, JOB, 'task:1')),
    ('rời nhóm: _learn_send không đăng', learn()),
    (
        'rời nhóm: hàm gửi của phán xử không đăng',
        main._judge_send(judge_ctx, {'draft': 'Nháp'}, 'send'),
    ),
):
    check(label, outcome is None)
grew = len(team_log()) - before
check('rời nhóm: không có tin mới nào trong nhóm', grew == 0, grew)
check('rời nhóm: không được enqueue (can_enqueue)', main._pulse_can_enqueue(KEY, CTX) is False)

# ---- still a member, but the team is paused or archived ----
teams.add_member(TID, KEY, 'lan')
for status in ('paused', 'archived'):
    teams.update(TID, status=status)
    before = len(team_log())
    check(f'nhóm {status}: _pulse_post không đăng', post() is None)
    check(f'nhóm {status}: _learn_send không đăng', learn() is None)
    check(f'nhóm {status}: không có tin mới', len(team_log()) == before)
teams.update(TID, status='active')
check('nhóm hoạt động trở lại: đăng được', post('y') is not None)

# ---- P P3: a job queued by a sweep leaves the same admin trail as open_job ----
teams.set_leader(TID, KEY)
queued = main._pulse_enqueue(KEY, CTX, {'title': 'Rà việc cũ', 'brief': 'b'}, 'task:9')
opened = [e for e in teams.events(TID) if e.get('kind') == 'job_opened']
notices = [
    m
    for m in team_log()
    if m.get('author_kind') == 'system' and (m.get('meta') or {}).get('kind') == 'job_opened'
]
check(
    'lượt quét xếp việc: ghi team_events job_opened (nguồn pulse) và tin hệ thống',
    queued and opened and notices and 'Rà việc cũ' in notices[-1]['content'],
    (queued, opened[-1:], notices[-1:]),
)

# ---- L P2-2: a DM revision goes into the SOURCE session, with reply_to and the review mark ----
SRC = ss.create_session(brain=BK, channel='agent:lan')
REPORT = ss.create_session(brain=BK, channel='agent:lan')
main._pulse_dm_session = lambda key: (REPORT, 'lan')
answered = ss.append_message(SRC, 'assistant', 'Câu trả lời bị phản hồi')
meta = {
    'session_id': SRC,
    'reply_to': answered,
    'review': 'revise',
    'source_ref': 'wr:5',
    'decision_id': 9,
}
sent = main._learn_send(KEY, f'dm:{KEY}', 'Bản sửa ngắn hơn', meta)
check(
    'bản sửa chat riêng vào đúng phiên nguồn (không phải phiên báo cáo)',
    sent and sent['session_id'] == SRC,
    sent,
)
row = ss.team_message(SRC, int(sent['message_id'])) if sent else None
check(
    'bản sửa chat riêng có reply_to tới tin bị phản hồi',
    row and int(row.get('reply_to') or 0) == answered,
    row,
)
row_meta = (row or {}).get('meta') or {}
check(
    'bản sửa chat riêng mang dấu lượt xem xét (meta review, decision_id)',
    row and (row_meta.get('review'), row_meta.get('decision_id')) == ('revise', 9),
    row,
)
stranger = ss.create_session(brain=BK, channel='web')
sent = main._learn_send(KEY, f'dm:{KEY}', 'Bản sửa 2', {'session_id': stranger, **REVISE})
check(
    'phiên nguồn không phải chat riêng của trợ lý: về phiên báo cáo, không đăng vào phiên lạ',
    sent and sent['session_id'] == REPORT,
    sent,
)

if fails:
    print(f'\n{len(fails)} FAIL')
    raise SystemExit(1)
print('\nOK')
