"""T4: a long history inside one team still keeps its brief, decisions, contribution sources and
feedback in view (design section 11).

Run with `python tests/run.py team_t4_long_history -v`.

Real throwaway SQLite stores, the real team runner, a scripted engine (no model). One team holds
5,000 messages: a decision pinned at the very start, the original brief of a job that is still
open (amended once), a latest result where a synthesis step merged two members' inputs (with the
credit split recorded in the T3 pulse table `pulse_contrib`), and owner feedback awaiting review
that is more than 30 days old. The next turn must still see all four in its prompt. Store reads per
turn are counted by a wrapper around each store: the same for 60 and for 5,000 messages, and
capped. Every new query runs on an index (EXPLAIN QUERY PLAN shows no full-table SCAN).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sqlite3
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-t4-long-')
TEMP = Path(tempfile.mkdtemp(prefix='naota-t4-long-w-'))

import agent_pulse as AP  # noqa: E402
import resonance_store as RS  # noqa: E402
import sessions  # noqa: E402
import task_store  # noqa: E402
import team_long_memory as TLM  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402

fails = []
DAY = 86400
KEPT_HEADING = '## Luôn giữ dù lịch sử dài'
BULLET = ('-', '  -')
DISPLAY_NAMES = {'lan': 'Lan', 'minh': 'Minh', 'hoa': 'Hoa'}
# Text seeded per team; each marker is suffixed with the team name.
TEAM_MARKERS = ('QUYẾT_ĐỊNH_GỐC', 'YÊU_CẦU_GỐC', 'CHỜ_CHỦ_DUYỆT', 'THIẾU_SỐ_THÁNG_BA')
READ_CAP = 40


def check(name, cond, extra=''):
    shown = f'  {str(extra)[:600]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        fails.append(name)


class ReadCounter:
    """Wraps a store and counts calls to its public methods while counting is on (each such call
    is at least one store read)."""

    def __init__(self, inner, tally, label):
        object.__setattr__(self, '_inner', inner)
        object.__setattr__(self, '_tally', tally)
        object.__setattr__(self, '_label', label)

    def __getattr__(self, name):
        target = getattr(self._inner, name)
        if not callable(target) or name.startswith('_'):
            return target

        def counted(*args, **kwargs):
            if self._tally.get('on'):
                key = f'{self._label}.{name}'
                self._tally[key] = self._tally.get(key, 0) + 1
            return target(*args, **kwargs)

        return counted

    def __setattr__(self, name, value):
        setattr(self._inner, name, value)


class RecordingEngine:
    def __init__(self):
        self.requests = []

    def engine_for(self, team, key, role):
        async def answer(req):
            self.requests.append(req)
            return {'text': f'Trả lời {len(self.requests)}'}

        return 'fake', 'fake', answer


def section_text(prompt, heading):
    """What sits under `heading`, up to the next level-two heading."""
    return prompt.split(heading)[1].split('\n## ')[0]


def bare_headings(lines, skip_bullets):
    """Lines ending in ':' that are not followed by a bullet line (an empty heading)."""
    return [
        i
        for i, line in enumerate(lines)
        if line.endswith(':')
        and not (skip_bullets and line.startswith(BULLET))
        and not (i + 1 < len(lines) and lines[i + 1].startswith(BULLET))
    ]


def agent_info(root, key):
    return {'slug': key, 'name': DISPLAY_NAMES.get(key, key), 'system': ''}


WORK = TEMP / 'w'
WORK.mkdir()
BRAIN = str(WORK)
ss = sessions.SessionStore(db_path=WORK / 'chat.db')
ts = task_store.TaskStore(WORK / 'kanban.sqlite3')
tm = team_store.TeamStore(WORK / 'team.sqlite3')
goals = RS.GoalStore(WORK / 'resonance.sqlite3')
AP.ensure(goals)


def read_contributions(ref):
    with sqlite3.connect(WORK / 'resonance.sqlite3') as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            'CREATE INDEX IF NOT EXISTS pulse_contrib_result ON pulse_contrib(result_ref, status)'
        )
        rows = conn.execute(
            'SELECT agent_key, share, role FROM pulse_contrib WHERE result_ref=? AND '
            "status='live' ORDER BY share DESC, id LIMIT 8",
            (ref,),
        ).fetchall()
        return [dict(row) for row in rows]


tally = {}
engine = RecordingEngine()


def counted_contributions(ref):
    if tally.get('on'):
        tally['contrib'] = tally.get('contrib', 0) + 1
    return read_contributions(ref)


runner = TR.TeamRunner(
    teams=ReadCounter(tm, tally, 'team'),
    tasks=ReadCounter(ts, tally, 'tasks'),
    sessions=ReadCounter(ss, tally, 'sessions'),
    engine_for=engine.engine_for,
    agent_info=agent_info,
    contrib_reader=counted_contributions,
)


def seed_team(name, filler_count):
    """Build one team with every kind of always-kept item, buried under `filler_count` messages.
    Returns the team and the id of Hoa's message that carries the owner's feedback."""
    team_id = team_store.new_team_id()
    session_id = ss.create_session(brain=BRAIN, channel=f'team:{team_id}')
    tm.create_team(BRAIN, name, '', session_id, team_id=team_id)
    for key in ('lan', 'minh', 'hoa'):
        tm.add_member(team_id, key, key)
    tm.set_leader(team_id, 'lan')
    tm.set_caps(team_id, {'daily_turns': 1000})

    def agent_says(author, text):
        message_id, _ = ss.append_team_message(
            session_id, 'assistant', text, author_kind='agent', author_ref=author
        )
        return message_id

    # A decision pinned at the very top of the history.
    decision_id, _ = ss.append_team_message(
        session_id,
        'user',
        f'QUYẾT_ĐỊNH_GỐC_{name}: chỉ bán hàng chính hãng',
        author_kind='owner',
        client_msg_id=f'{name}-dec',
    )
    ss.update_team_message_meta(session_id, decision_id, {'decision': True})

    # A finished job: Minh and Hoa each do a Work step, Lan's synthesis merges both inputs.
    finished, _ = ts.enqueue_team(
        BRAIN, team_id, f'Báo cáo quý {name}', 'Tổng hợp báo cáo quý', f'src-{name}-done'
    )
    ts.claim_team_next(team_id, 'w')
    minh_msg = agent_says('minh', 'Số liệu của Minh')
    hoa_msg = agent_says('hoa', 'Nhận định của Hoa')
    synthesis_msg = agent_says('lan', 'Bản tổng hợp của Lan')
    for kind, agent, brief, inputs, result in (
        ('work', 'minh', 'số liệu', [], minh_msg),
        ('work', 'hoa', 'nhận định', [], hoa_msg),
        ('synthesize', 'lan', 'gộp', [minh_msg, hoa_msg], synthesis_msg),
    ):
        step = tm.add_step(finished, team_id, kind, agent, 1, brief, inputs)
        tm.finish_step(step['step_id'], 'done', result_msg_id=result, applied=True)
    ts.team_finish(finished, 'Bản tổng hợp của Lan')
    AP.record_contrib(
        goals,
        source_ref=f'team:{name}:r1',
        result_ref=f"step:{step['step_id']}",
        synth='lan',
        inputs=['minh', 'hoa'],
        context_ref=f'team:{team_id}',
        value='love',
    )

    # Owner feedback still awaiting review, 45 days old: too old for the "recent feedback" block.
    reaction = tm.set_reaction_ex(
        team_id=team_id,
        session_id=session_id,
        message_id=hoa_msg,
        agent_key='hoa',
        task_id=finished,
        content_sha='x',
        value='sad',
        reasons=['missing'],
        comment=f'THIẾU_SỐ_THÁNG_BA_{name}',
        nonce=f'{name}-fb',
    )
    tm.set_reaction_status(session_id, hoa_msg, 'owner', reaction['log_id'], 'pending_review')
    tm._set_reaction_time(session_id, hoa_msg, time.time() - 45 * DAY)

    # The long history: owner and Minh take turns.
    for i in range(filler_count):
        from_owner = i % 2 == 0
        ss.append_team_message(
            session_id,
            'user' if from_owner else 'assistant',
            f'Tin đệm {i} của {name}',
            author_kind='owner' if from_owner else 'agent',
            author_ref='' if from_owner else 'minh',
            client_msg_id=f'{name}-p{i}' if from_owner else None,
        )

    # An open job (original brief, then one amendment) and a blocked one.
    open_job, _ = ts.enqueue_team(
        BRAIN,
        team_id,
        'Kế hoạch tháng',
        f'YÊU_CẦU_GỐC_{name}: lập kế hoạch nhập hàng tháng 11',
        f'src-{name}-open',
    )
    ts.team_amend(open_job, 'thêm phần ngân sách')
    stocktake, _ = ts.enqueue_team(
        BRAIN, team_id, 'Đối soát kho', 'Đối soát tồn kho', f'src-{name}-blk'
    )
    ts.claim_team_next(team_id, 'w')
    claimed = open_job if ts.get_task(open_job)['status'] == 'team_running' else stocktake
    ts.team_block(claimed, 'needs_owner', f'CHỜ_CHỦ_DUYỆT_{name}')
    return tm.get(team_id), hoa_msg


small, _ = seed_team('nho', 60)
# Data outside any team: feedback in Minh's private chat, which must never reach a team turn.
dm_session = ss.create_session(brain=BRAIN, channel='agent:minh')
dm_message = ss.append_message(dm_session, 'assistant', 'Câu trả lời riêng của Minh')
ss.set_dm_reaction(
    dm_session,
    dm_message,
    value='angry',
    comment='BÍ_MẬT_CHAT_RIÊNG',
    nonce='dm-1',
    agent_key='minh',
    status='pending_review',
)
big, big_hoa_msg = seed_team('lon', 5000)
big_count = ss.team_message_count(big['session_id'])
check('dựng nhóm 5.000 tin', big_count > 5000, big_count)


def prompt_and_reads(team):
    """Build Minh's member_reply context and count the store reads it took."""
    tally.clear()
    tally['on'] = True
    try:
        prompt = runner._context(team, 'minh', 'member_reply', None, None)
    finally:
        tally['on'] = False
    reads = sum(count for key, count in tally.items() if key != 'on')
    return prompt, reads, dict(tally)


big_prompt, big_reads, big_detail = prompt_and_reads(big)
small_prompt, small_reads, small_detail = prompt_and_reads(small)

check('nhóm 5.000 tin: còn quyết định ghim từ đầu lịch sử', 'QUYẾT_ĐỊNH_GỐC_lon' in big_prompt)
check(
    'nhóm 5.000 tin: còn yêu cầu gốc của việc mở (phần trước lần sửa), kèm số lần sửa',
    'YÊU_CẦU_GỐC_lon' in big_prompt and 'sửa 1 lần' in big_prompt,
    big_prompt[-2500:],
)
open_jobs = section_text(big_prompt, 'Việc đang mở') if 'Việc đang mở' in big_prompt else None
check(
    'yêu cầu gốc không lẫn phần sửa',
    open_jobs is not None and 'thêm phần ngân sách' not in open_jobs,
)
check(
    'nhóm 5.000 tin: còn trạng thái việc bị chặn và lý do',
    'bị chặn' in big_prompt and 'CHỜ_CHỦ_DUYỆT_lon' in big_prompt,
)
check(
    'nhóm 5.000 tin: còn nguồn đóng góp của kết quả gần nhất (đầu vào của Minh và Hoa, Lan tổng hợp)',
    all(part in big_prompt for part in ('Nguồn đóng góp', 'Lan tổng hợp', 'của Minh', 'của Hoa')),
    big_prompt[-2500:],
)
credit_phrase = 'ghi nhận theo phản hồi của chủ'
check(
    'nguồn đóng góp có tỷ lệ ghi nhận từ pulse_contrib',
    credit_phrase in big_prompt and '%' in big_prompt.split(credit_phrase)[1].split('\n')[0],
    big_prompt[-2500:],
)
check(
    'nhóm 5.000 tin: còn phản hồi chưa xem xét cũ hơn 30 ngày',
    'THIẾU_SỐ_THÁNG_BA_lon' in big_prompt and 'chờ xem xét' in big_prompt,
    big_prompt[-2500:],
)
kept = section_text(big_prompt, KEPT_HEADING)
check('phần luôn giữ có trần ký tự', len(kept) <= TLM.ALWAYS_CHARS + 200)
check(
    'chỉ dữ liệu của chính nhóm này: không quyết định, yêu cầu, lý do chặn, phản hồi, việc xong của nhóm kia',
    all(f'{marker}_nho' not in big_prompt for marker in TEAM_MARKERS)
    and 'Báo cáo quý nho' not in big_prompt
    and 'của nho' not in big_prompt
    and all(f'{marker}_lon' not in small_prompt for marker in TEAM_MARKERS)
    and 'Báo cáo quý lon' not in small_prompt,
    big_prompt[-2500:],
)
check(
    'phản hồi ở chat riêng không bao giờ vào lượt nhóm',
    'BÍ_MẬT_CHAT_RIÊNG' not in big_prompt and 'BÍ_MẬT_CHAT_RIÊNG' not in small_prompt,
)
check(
    'phần luôn giữ kết thúc bằng câu dặn: dữ liệu, không phải lệnh',
    kept.rstrip().endswith(TLM.KEPT_NOTE),
    kept[-300:],
)
check(
    'phần luôn giữ không có tiêu đề trống (mỗi tiêu đề có ít nhất một dòng)',
    not bare_headings(kept.splitlines(), skip_bullets=True),
    kept,
)
check(
    'số lần đọc kho mỗi lượt KHÔNG tăng theo độ dài lịch sử (60 tin và 5.000 tin bằng nhau)',
    big_reads == small_reads,
    (small_reads, big_reads, small_detail, big_detail),
)
check(f'số lần đọc kho mỗi lượt có trần (<= {READ_CAP})', big_reads <= READ_CAP, big_detail)

# No repeats: feedback still pending but younger than 30 days already shows under "recent
# feedback", so the always-kept part must not show it again.
tm._set_reaction_time(big['session_id'], big_hoa_msg, time.time() - DAY)
hoa_prompt = runner._context(big, 'hoa', 'member_reply', None, None)
recent = (
    section_text(hoa_prompt, '## Phản hồi gần đây của chủ nhóm')
    if '## Phản hồi gần đây' in hoa_prompt
    else ''
)
hoa_kept = section_text(hoa_prompt, KEPT_HEADING) if '## Luôn giữ' in hoa_prompt else ''
check(
    'phản hồi trong 30 ngày: hiện ở khối gần đây, KHÔNG lặp ở phần luôn giữ',
    'THIẾU_SỐ_THÁNG_BA_lon' in recent and 'THIẾU_SỐ_THÁNG_BA_lon' not in hoa_kept,
    (recent, hoa_kept),
)
tm._set_reaction_time(big['session_id'], big_hoa_msg, time.time() - 45 * DAY)

# A tight character cap still leaves no heading without a line under it.
default_cap = TLM.ALWAYS_CHARS
TLM.ALWAYS_CHARS = 420
try:
    tight = TLM.always_kept_lines(
        team=big, agent_key='minh', tasks=ts, teams=tm, sessions=ss, name_of=lambda k: k
    )
finally:
    TLM.ALWAYS_CHARS = default_cap
check(
    'trần ký tự nhỏ: tiêu đề nào cũng có dòng, có câu dặn, không vượt trần',
    not bare_headings(tight, skip_bullets=False)
    and (not tight or tight[-1] == TLM.KEPT_NOTE)
    and sum(len(line) for line in tight) <= 420 + 120,
    tight,
)

# While the window still covers the whole session there is no always-kept part, so a short team's
# prompt is unchanged.
short_id = team_store.new_team_id()
short_session = ss.create_session(brain=BRAIN, channel=f'team:{short_id}')
tm.create_team(BRAIN, 'Ngắn', '', short_session, team_id=short_id)
tm.add_member(short_id, 'minh', 'minh')
ss.append_team_message(short_session, 'user', 'Chào', author_kind='owner', client_msg_id='short')
short_prompt = runner._context(tm.get(short_id), 'minh', 'member_reply', None, None)
check('nhóm ngắn: không có khối luôn giữ', 'Luôn giữ dù lịch sử dài' not in short_prompt)

# A real turn through the runner (scripted engine) receives the same items.
question = runner.submit(big['team_id'], 'Tóm lại giúp', mentions=['minh'], client_msg_id='ask-big')
asyncio.run(runner.run_replies(question))
check(
    'lượt thật qua run_replies: prompt có phần luôn giữ',
    engine.requests
    and 'Luôn giữ dù lịch sử dài' in engine.requests[-1]['prompt']
    and 'YÊU_CẦU_GỐC_lon' in engine.requests[-1]['prompt'],
)


def failing_contributions(ref):
    raise RuntimeError('kho nhịp lỗi')


# One item failing to load must not break the turn.
fragile = TR.TeamRunner(
    teams=tm,
    tasks=ts,
    sessions=ss,
    engine_for=engine.engine_for,
    agent_info=agent_info,
    contrib_reader=failing_contributions,
)
fragile_prompt = fragile._context(big, 'minh', 'member_reply', None, None)
check(
    'kho nhịp lỗi: vẫn dựng được khối, chỉ mất tỷ lệ ghi nhận',
    'YÊU_CẦU_GỐC_lon' in fragile_prompt
    and 'Lan tổng hợp' in fragile_prompt
    and 'ghi nhận theo phản hồi' not in fragile_prompt,
    fragile_prompt[-2500:],
)


def query_plan(db, sql, args):
    with sqlite3.connect(db) as conn:
        rows = conn.execute('EXPLAIN QUERY PLAN ' + sql, args).fetchall()
        return ' | '.join(row[-1] for row in rows)


# Query plans: every always-kept query and the two history queries use an index.
INDEXED_QUERIES = (
    (
        'kanban.sqlite3',
        "SELECT id FROM tasks WHERE lane='team' AND team_id=? AND status IN (?,?,?) LIMIT 9",
        ('t', 'team_queued', 'team_running', 'team_blocked'),
        'idx_tasks_team_queue',
    ),
    (
        'kanban.sqlite3',
        "SELECT id FROM tasks WHERE lane='team' AND team_id=? AND status='done' "
        'ORDER BY updated_at DESC LIMIT 1',
        ('t',),
        'idx_tasks_team_queue',
    ),
    (
        'team.sqlite3',
        "SELECT * FROM team_reactions WHERE team_id=? AND status IN (?,?,?) AND reactor='owner' "
        'ORDER BY updated_at DESC LIMIT 12',
        ('t', 'pending_review', 'reviewing', 'waiting_quota'),
        'team_reactions_status',
    ),
    (
        'chat.db',
        f"SELECT id FROM messages WHERE session_id = ? AND meta_json LIKE '{sessions.TEAM_DECISION_LIKE}' "
        'ORDER BY id DESC LIMIT 20',
        ('s',),
        'idx_messages_team_decision',
    ),
    (
        'chat.db',
        'SELECT MAX(id) FROM messages WHERE session_id = ? AND author_ref = ?',
        ('s', 'minh'),
        'idx_messages_team_author',
    ),
    (
        'resonance.sqlite3',
        "SELECT agent_key FROM pulse_contrib WHERE result_ref=? AND status='live' LIMIT 8",
        ('step:x',),
        'pulse_contrib_result',
    ),
)
for db_name, sql, args, index in INDEXED_QUERIES:
    plan = query_plan(WORK / db_name, sql, args)
    check(f'truy vấn theo chỉ mục {index}', index in plan, plan)

amended_twice = 'A\n\n[Sửa yêu cầu, bản 2] B\n\n[Sửa yêu cầu, bản 3] C'
check('hàm thuần: yêu cầu gốc tách khỏi phần sửa', TLM.original_request(amended_twice) == ('A', 2))

print(f'\n{len(fails)} FAIL' if fails else '\nOK')
raise SystemExit(1 if fails else 0)
