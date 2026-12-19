"""Bộ chạy nhóm chat (team T1, phần 5): định tuyến tin, giao việc, nhờ hỗ trợ, trần, khởi động lại.

Chạy: python tests/run.py team_runner

Không gọi model thật: mọi câu trả lời lấy từ một engine dựng sẵn kịch bản. Phủ các ca TC6-TC13,
TC17-TC23 của bản thiết kế team chat và các khối NAOTA_TEAM viết sai.
"""

import _paths  # noqa: F401  (đặt server/ vào sys.path, phải đứng trước tempfile)
import asyncio
import contextlib
import json
import os
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-runner-')
STATE = Path(os.environ['NAOTA_STATE_DIR'])

import sessions  # noqa: E402
import task_store  # noqa: E402
import team_store  # noqa: E402
import team_runner as TR  # noqa: E402

fails = []

# agent key -> (slug, tên hiển thị)
AGENTS = {
    'ag_lan': ('lan', 'Lan'),
    'ag_minh': ('minh', 'Minh'),
    'ag_hoa': ('hoa', 'Hoa'),
    'ag_tu': ('tu', 'Tú'),
}


def check(name, cond, extra=''):
    print(('ok   ' if cond else 'FAIL ') + name + (f'  {extra}' if extra and not cond else ''))
    if not cond:
        fails.append(name)


def directive(**op):
    """One NAOTA_TEAM block the way a model would append it to its answer."""
    return f'\n<!-- NAOTA_TEAM: {json.dumps(op, ensure_ascii=False)} -->'


def plan_text(lead, *assignments):
    """A leader plan: the lead sentence, then one assign block per (agent, brief) pair."""
    blocks = ''.join(
        directive(op='assign', agent=agent, brief=brief) for agent, brief in assignments
    )
    return lead + blocks


def ask(lead, agent, question):
    """A work or help answer that ends by asking a teammate."""
    return lead + directive(op='request_help', agent=agent, question=question)


def run(coro):
    return asyncio.run(coro)


async def wait_until(condition, attempts):
    """Poll every 10 ms until condition() holds: a busy machine needs longer than any fixed sleep."""
    for _ in range(attempts):
        if condition():
            return
        await asyncio.sleep(0.01)


class Gauge:
    """How many scripted answers are in flight right now, and the most seen at once."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.now = 0
        self.peak = 0

    def enter(self):
        self.now += 1
        self.peak = max(self.peak, self.now)

    def leave(self):
        self.now -= 1

    def __repr__(self):
        return f'Gauge(now={self.now}, peak={self.peak})'


class ScriptedEngine:
    """Engine stand-in. Answers queue up per (agent, role); an answer is a string, an exception to
    raise, or an async callable that gets the request and returns the text."""

    def __init__(self):
        self.queued = {}
        self.calls = []
        self.unreachable = set()

    def say(self, agent, role, *answers):
        self.queued.setdefault((agent, role), []).extend(answers)

    def engine_for(self, team, agent_key, role):
        if agent_key in self.unreachable:
            raise RuntimeError('database is locked')

        async def reply(req):
            self.calls.append(req)
            pending = self.queued.get((agent_key, role)) or []
            answer = pending.pop(0) if pending else f'{agent_key} {role} xong'
            if isinstance(answer, Exception):
                raise answer
            if callable(answer):
                answer = await answer(req)
            return {'text': answer, 'tokens_in': 11, 'tokens_out': 7}

        return 'fake', 'fake-model', reply

    def by(self, agent=None, role=None):
        return [
            call
            for call in self.calls
            if (agent is None or call['agent_key'] == agent)
            and (role is None or call['role'] == role)
        ]


class World:
    """A private set of stores in its own folder, plus a runner wired to a scripted engine."""

    def __init__(self, name):
        folder = STATE / name
        folder.mkdir()
        self.ss = sessions.SessionStore(db_path=folder / 'sessions.db')
        self.ts = task_store.TaskStore(folder / 'kanban.sqlite3')
        self.tm = team_store.TeamStore(folder / 'team.sqlite3')
        self.fake = ScriptedEngine()
        self.published = []
        self.inbox = []
        self.gone = set()
        self.runner = TR.TeamRunner(
            teams=self.tm,
            tasks=self.ts,
            sessions=self.ss,
            engine_for=self.fake.engine_for,
            agent_info=self._agent_info,
            publish=self.published.append,
            notify=lambda team_id, text: self.inbox.append((team_id, text)),
        )

    def _agent_info(self, brain, key):
        if key in self.gone or key not in AGENTS:
            return None
        slug, display = AGENTS[key]
        return {'slug': slug, 'name': display, 'system': f'Bạn là {display}.'}

    def team(self, name, members=('ag_lan', 'ag_minh', 'ag_hoa'), leader='ag_lan'):
        team_id = team_store.new_team_id()
        session_id = self.ss.create_session(brain='B', channel=f'team:{team_id}', title=name)
        self.tm.create_team('B', name, 'mô tả ' + name, session_id, team_id=team_id)
        for key in members:
            self.tm.add_member(team_id, key, AGENTS[key][0])
        if leader:
            self.tm.set_leader(team_id, leader)
        return self.tm.get(team_id)

    def messages(self, team):
        return self.ss.get_team_messages_page(team['session_id'], limit=200)['messages']

    def agent_messages(self, team):
        return [m for m in self.messages(team) if m['author_kind'] == 'agent']

    def job_messages(self, team, job, author=None):
        return [
            m
            for m in self.messages(team)
            if m['task_id'] == job['task_id'] and (author is None or m['author_ref'] == author)
        ]

    def job(self, team_id, text, key, mentions=None):
        return self.runner.submit(team_id, text, mentions=mentions, as_job=True, client_msg_id=key)

    def task(self, job):
        return self.ts.get_task(job['task_id'])

    def waiting(self, team_id):
        return self.ts.team_queue(team_id)['waiting']

    def drain(self):
        """One dispatcher pass that waits for every job it started."""
        return run(self.runner.dispatch_once(wait=True))

    def reply(self, submitted):
        return run(self.runner.run_replies(submitted))

    def speakers(self):
        return [call['agent_key'] for call in self.fake.calls]

    def trail(self):
        return [(call['agent_key'], call['role']) for call in self.fake.calls]

    def forget_calls(self):
        self.fake.calls.clear()


def routing_cases():
    """TC6-TC9 and D2: who answers a chat message, and what never turns into a job."""
    w = World('route')
    team = w.team('Ra mắt')
    tid = team['team_id']

    greeting = w.runner.submit(tid, 'Chào cả nhóm', client_msg_id='c1')
    check(
        'TC6 tin không @: trưởng nhóm trả lời',
        greeting['replies'] == ['ag_lan'] and greeting['created'],
    )
    w.reply(greeting)
    check(
        'TC6 đúng một lượt, của trưởng nhóm',
        w.speakers() == ['ag_lan'] and w.fake.calls[0]['role'] == 'leader_reply',
    )
    newest = w.messages(team)[-1]
    check(
        'TC6 câu trả lời có tác giả là agent',
        newest['author_kind'] == 'agent'
        and newest['author_ref'] == 'ag_lan'
        and newest['reply_to'] == greeting['message_id'],
    )
    check(
        'lượt trò chuyện ghi sổ lượt có token, đã chốt',
        [(t['role'], t['status'], t['tokens_in']) for t in w.tm.turns(tid)]
        == [('leader_reply', 'ok', 11)],
    )
    check(
        'đăng tin qua WS',
        any(e.get('type') == 'team_message' and e.get('team_id') == tid for e in w.published),
    )

    leaderless = w.team('Không trưởng', leader=None)
    unanswered = w.runner.submit(leaderless['team_id'], 'Có ai không', client_msg_id='c1')
    w.reply(unanswered)
    check(
        'TC6 nhóm chưa có trưởng nhóm: 0 lượt, có ghi chú',
        unanswered['replies'] == []
        and 'no_leader' in unanswered['notes']
        and len(w.fake.calls) == 1,
    )

    w.forget_calls()
    w.reply(w.runner.submit(tid, 'Minh ơi', mentions=['ag_minh'], client_msg_id='c2'))
    check(
        'TC7 một @: chỉ người được @ trả lời',
        w.speakers() == ['ag_minh'] and w.fake.calls[0]['role'] == 'member_reply',
    )

    w.forget_calls()
    w.fake.say('ag_minh', 'member_reply', 'Minh nói: số liệu tuần là 42')
    # Many @ normally answer side by side; reply_parallel 0 brings back one-after-another.
    w.tm.set_caps(tid, {'reply_parallel': 0})
    w.reply(w.runner.submit(tid, 'Hai bạn xem', mentions=['ag_minh', 'ag_hoa'], client_msg_id='c3'))
    check('TC7 lần lượt: đúng thứ tự @', w.speakers() == ['ag_minh', 'ag_hoa'])
    check(
        'TC7 lần lượt: người sau thấy câu trả lời của người trước',
        'số liệu tuần là 42' in w.fake.calls[1]['prompt'],
    )
    w.tm.set_caps(tid, {'reply_parallel': 1})

    stored = len(w.messages(team))
    crowd = ['ag_minh', 'ag_hoa', 'ag_lan', 'ag_tu']
    try:
        w.runner.submit(tid, 'Đông quá', mentions=crowd, client_msg_id='c4')
        check('TC7 quá trần @: từ chối gửi', False)
    except TR.TeamError as ex:
        check(
            'TC7 quá trần @: từ chối gửi, nói rõ trần, không lưu tin',
            '3' in str(ex) and len(w.messages(team)) == stored,
        )

    w.tm.remove_member(tid, 'ag_hoa')
    w.forget_calls()
    with_leaver = w.runner.submit(
        tid, 'Hai bạn', mentions=['ag_hoa', 'ag_minh'], client_msg_id='c5'
    )
    w.reply(with_leaver)
    # The note is read by the owner, so it names the person, never the agent key: a key holds "_",
    # and the composer would hide the whole sentence.
    check(
        'TC7 @ người đã rời: bỏ qua người đó, có ghi chú bằng tên, người hợp lệ vẫn trả lời',
        with_leaver['replies'] == ['ag_minh']
        and any('không còn trong nhóm' in n and 'ag_hoa' not in n for n in with_leaver['notes']),
        with_leaver['notes'],
    )
    w.tm.add_member(tid, 'ag_hoa', 'hoa')

    w.forget_calls()
    w.fake.say('ag_lan', 'leader_reply', 'Để @Hoa @ag_hoa làm nhé')
    w.reply(w.runner.submit(tid, 'Ai làm?', client_msg_id='c6'))
    check('TC8 chữ @ trong câu trả lời của agent không đánh thức ai', w.speakers() == ['ag_lan'])

    check('TC9 tin thường không tạo việc', len(w.waiting(tid)) == 0)
    w.forget_calls()
    resent = w.runner.submit(tid, 'Chào cả nhóm', client_msg_id='c1')
    w.reply(resent)
    check(
        'TC9 gửi lại cùng client_msg_id: không thêm tin, không thêm lượt',
        resent['created'] is False and resent['replies'] == [] and w.fake.calls == [],
    )
    launch = w.job(tid, 'Soạn kế hoạch ra mắt', 'j1')
    launch_again = w.job(tid, 'Soạn kế hoạch ra mắt', 'j1')
    queued = w.waiting(tid)
    check(
        'TC9 Giao việc tạo đúng một việc; gửi lại không tạo thêm',
        launch['task_id']
        and launch_again['task_id'] == launch['task_id']
        and len(queued) == 1
        and launch['replies'] == [],
    )

    # D2: a leader may only PROPOSE a job; it becomes a card, and only the owner's click makes a job.
    proposal = directive(op='propose_job', title='Bản tin tuần', brief='Soạn bản tin tuần')
    w.fake.say('ag_lan', 'leader_reply', 'Nên làm bản tin tuần.' + proposal)
    w.reply(w.runner.submit(tid, 'Tuần này làm gì?', client_msg_id='c7'))
    card = w.messages(team)[-1]
    check(
        'D2 đề xuất việc thành thẻ, chưa có việc',
        card['meta'].get('proposal', {}).get('title') == 'Bản tin tuần'
        and 'NAOTA_TEAM' not in card['content']
        and len(w.waiting(tid)) == 1,
    )
    accepted = w.runner.accept_proposal(tid, card['id'])
    check(
        'D2 chủ bấm Tạo việc: một việc, bấm lại không thêm',
        accepted
        and w.runner.accept_proposal(tid, card['id']) == accepted
        and len(w.waiting(tid)) == 2,
    )
    w.ts.team_cancel(accepted)
    w.ts.team_cancel(launch['task_id'])


def leader_plan_cases():
    """TC10 (the leader splits a job) and TC11 (a job @ one or more members directly)."""
    w = World('general')
    team = w.team('Ra mắt')
    tid = team['team_id']
    w.fake.say(
        'ag_lan', 'plan', plan_text('Chia việc.', ('ag_minh', 'Viết nội dung'), ('hoa', 'Làm ảnh'))
    )
    w.fake.say('ag_minh', 'work', 'Nội dung xong')
    w.fake.say('ag_hoa', 'work', 'Ảnh xong')
    w.fake.say('ag_lan', 'synthesize', 'Tổng hợp: nội dung và ảnh đã xong')
    launch = w.job(tid, 'Soạn kế hoạch ra mắt', 'j1')
    check('TC10 điều phối nhận đúng việc', w.drain() == [launch['task_id']])

    # Both Work steps share one wave, so between them any order is fine; plan opens, synthesis closes.
    order = w.trail()
    check(
        'TC10 thứ tự lượt: plan, hai bước Làm (cùng đợt), synthesize',
        len(order) == 4
        and order[0] == ('ag_lan', 'plan')
        and sorted(order[1:3]) == [('ag_hoa', 'work'), ('ag_minh', 'work')]
        and order[3] == ('ag_lan', 'synthesize'),
        order,
    )
    finished = w.task(launch)
    check(
        'TC10 việc xong, kết quả là bản tổng hợp',
        finished['status'] == 'done' and 'Tổng hợp' in finished['result'],
    )
    from_agents = w.agent_messages(team)
    authors = [m['author_ref'] for m in from_agents]
    check(
        'TC10 mỗi tin có tác giả, nhãn việc, bước, vai',
        all(
            m['task_id'] == launch['task_id'] and m['step_id'] and m['meta'].get('role')
            for m in from_agents
        )
        and authors[0] == 'ag_lan'
        and authors[-1] == 'ag_lan'
        and sorted(authors[1:3]) == ['ag_hoa', 'ag_minh'],
    )
    closing = from_agents[-1]['meta']
    check(
        'TC10 bản tổng hợp gắn nhãn Kết quả việc',
        closing.get('job_result') is True and closing.get('applied') is True,
    )
    check(
        'TC10 khối chỉ dẫn không lọt vào tin',
        all('NAOTA_TEAM' not in m['content'] for m in from_agents),
    )
    check(
        'TC10 brief của bước đến đúng người làm',
        'Viết nội dung' in w.fake.by('ag_minh', 'work')[0]['prompt']
        and 'Làm ảnh' in w.fake.by('ag_hoa', 'work')[0]['prompt'],
    )
    check(
        'TC10 bước cùng đợt được báo đồng đội đang làm song song',
        'Hoa' in w.fake.by('ag_minh', 'work')[0]['prompt']
        and 'CÙNG LÚC' in w.fake.by('ag_hoa', 'work')[0]['prompt'],
    )
    synthesis_prompt = w.fake.calls[3]['prompt']
    check(
        'TC10 tổng hợp thấy kết quả các bước',
        'Nội dung xong' in synthesis_prompt and 'Ảnh xong' in synthesis_prompt,
    )
    check('TC10 lượt không cầm khoá bận sau khi xong', all(w.tm.busy_of(k) is None for k in AGENTS))

    # A plan that hands nothing out: the leader did it, and the plan itself is the result.
    w.forget_calls()
    w.fake.say('ag_lan', 'plan', 'Việc nhỏ, em làm luôn: xong rồi')
    naming = w.job(tid, 'Đặt tên chiến dịch', 'j2')
    w.drain()
    check(
        'kế hoạch không giao ai: một lượt, việc xong',
        len(w.fake.calls) == 1 and w.task(naming)['status'] == 'done',
    )

    w.forget_calls()
    direct = w.job(tid, 'Minh viết bài', 'j3', mentions=['ag_minh'])
    check(
        'TC11 việc @ vẫn vào hàng chung',
        [t['id'] for t in w.waiting(tid)] == [direct['task_id']],
    )
    w.drain()
    check(
        'TC11 bắt đầu bằng work của người được @, trưởng nhóm không làm lại',
        w.trail() == [('ag_minh', 'work')] and w.task(direct)['status'] == 'done',
    )

    w.forget_calls()
    w.job(tid, 'Hai bạn làm', 'j4', mentions=['ag_minh', 'ag_hoa'])
    w.drain()
    order = w.trail()
    check(
        'TC11 nhiều @: mỗi người một work (cùng đợt, thứ tự tự do) rồi trưởng nhóm tổng hợp',
        len(order) == 3
        and sorted(order[:2]) == [('ag_hoa', 'work'), ('ag_minh', 'work')]
        and order[2] == ('ag_lan', 'synthesize'),
        order,
    )


def help_cases():
    """TC12: asking a teammate, asking back, the depth limit and the no-progress stop."""
    w = World('help')
    team = w.team('Hỗ trợ', members=('ag_lan', 'ag_minh', 'ag_hoa', 'ag_tu'))
    tid = team['team_id']

    w.fake.say(
        'ag_minh',
        'work',
        ask('Cần số liệu.', 'ag_hoa', 'Doanh thu tháng 9?'),
        'Bài viết dùng doanh thu 120 triệu',
    )
    w.fake.say('ag_hoa', 'help', 'Doanh thu tháng 9 là 120 triệu')
    report = w.job(tid, 'Minh viết báo cáo', 'h1', mentions=['ag_minh'])
    w.drain()
    asked_and_back = [('ag_minh', 'work'), ('ag_hoa', 'help'), ('ag_minh', 'work')]
    check('TC12 A nhờ B, B trả lời, A làm tiếp', w.trail() == asked_and_back)
    check(
        'TC12 câu hỏi đến B, câu trả lời của B đến lượt tiếp của A',
        'Doanh thu tháng 9?' in w.fake.calls[1]['prompt']
        and '120 triệu' in w.fake.calls[2]['prompt']
        and w.task(report)['status'] == 'done',
    )

    w.forget_calls()
    w.fake.say('ag_minh', 'work', ask('Hỏi Hoa.', 'ag_hoa', 'Ảnh?'), 'Xong bài')
    w.fake.say('ag_hoa', 'help', ask('Hỏi lại Minh.', 'ag_minh', 'Ảnh nào?'))
    second = w.job(tid, 'Minh làm bài 2', 'h2', mentions=['ag_minh'])
    w.drain()
    help_reply = [m for m in w.job_messages(team, second) if m['meta'].get('role') == 'help'][0]
    check(
        'TC12 B nhờ ngược A bị chặn, có ghi chú, không thêm lượt',
        w.trail() == asked_and_back
        and any('ngược' in n for n in help_reply['meta'].get('notes', [])),
    )

    w.forget_calls()
    w.fake.say('ag_minh', 'work', ask('Hỏi Hoa.', 'ag_hoa', 'q1'), 'A xong')
    w.fake.say('ag_hoa', 'help', ask('Hỏi Tú.', 'ag_tu', 'q2'), 'B xong')
    w.fake.say('ag_tu', 'help', ask('Hỏi Lan.', 'ag_lan', 'q3'))
    w.job(tid, 'Minh làm bài 3', 'h3', mentions=['ag_minh'])
    w.drain()
    check(
        'TC12 độ sâu 3 bị chặn: Tú không nhờ tiếp được',
        not w.fake.by('ag_lan')
        and w.trail()
        == [
            ('ag_minh', 'work'),
            ('ag_hoa', 'help'),
            ('ag_tu', 'help'),
            ('ag_hoa', 'help'),
            ('ag_minh', 'work'),
        ],
    )

    w.forget_calls()
    same_question = ask('Hỏi Hoa.', 'ag_hoa', 'q')
    w.fake.say('ag_minh', 'work', same_question, same_question)
    looping = w.job(tid, 'Minh làm bài 4', 'h4', mentions=['ag_minh'])
    w.drain()
    stuck = w.task(looping)
    check(
        'TC12 hai lượt liền của cùng bước ra cùng kết quả: chặn no_progress',
        stuck['status'] == 'team_blocked' and stuck['block_kind'] == 'no_progress',
        str((stuck['status'], stuck['block_kind'])),
    )


def cap_cases():
    """TC13 (per-job turn and step caps, no daily cap) and TC18 (a blocked job steps aside)."""
    w = World('caps')
    team = w.team('Trần')
    tid = team['team_id']
    two_way_split = plan_text('Chia.', ('ag_minh', 'a'), ('ag_hoa', 'b'))

    w.tm.set_caps(tid, {'task_turns': 2})
    w.fake.say('ag_lan', 'plan', two_way_split)
    big = w.job(tid, 'Việc lớn', 'k1')
    w.drain()
    big_task = w.task(big)
    check(
        'TC13 chạm trần lượt mỗi việc: cap_reached, không gọi thêm',
        big_task['status'] == 'team_blocked'
        and big_task['block_kind'] == 'cap_reached'
        and len(w.fake.calls) == 2
        and w.tm.count_task_turns(big['task_id']) == 2,
    )
    check('TC18 việc bị chặn có tin hộp thư', any(entry[0] == tid for entry in w.inbox))

    w.tm.set_caps(tid, {'task_turns': 12, 'task_steps': 2})
    w.forget_calls()
    w.fake.say('ag_lan', 'plan', two_way_split)
    bigger = w.job(tid, 'Việc lớn 2', 'k2')
    w.drain()
    bigger_task = w.task(bigger)
    check(
        'TC13 chạm trần bước mỗi việc: cap_reached',
        bigger_task['status'] == 'team_blocked'
        and bigger_task['block_kind'] == 'cap_reached'
        and len(w.tm.steps(bigger['task_id'])) <= 2,
    )

    w.tm.set_caps(tid, {'task_steps': 8, 'daily_turns': len(w.tm.turns(tid))})
    w.forget_calls()
    late_chat = w.runner.submit(tid, 'Còn lượt không?', client_msg_id='k3')
    w.reply(late_chat)
    # Since 17/11/2026 a team has no daily turn cap: the value sent is dropped and the message
    # still gets its answer.
    check(
        'TC13 không còn trần lượt ngày: số gửi lên không lưu, tin có trả lời',
        w.tm.get(tid)['caps']['daily_turns'] is None
        and late_chat['created']
        and late_chat['replies']
        and 'daily_cap' not in late_chat['notes']
        and w.fake.calls,
        (late_chat['replies'], late_chat['notes'], len(w.fake.calls)),
    )

    w.forget_calls()
    w.inbox.clear()
    w.fake.say('ag_minh', 'work', RuntimeError('engine hỏng'))
    broken = w.job(tid, 'Việc A', 'b1', mentions=['ag_minh'])
    healthy = w.job(tid, 'Việc B', 'b2', mentions=['ag_hoa'])
    w.drain()
    w.drain()
    check(
        'TC18 việc lỗi rời chỗ chạy, việc sau vẫn chạy',
        w.task(broken)['status'] == 'team_blocked'
        and w.task(broken)['block_kind'] == 'failed'
        and w.task(healthy)['status'] == 'done',
    )
    check(
        'TC18 lượt lỗi sau mốc engine vẫn tính',
        [t['status'] for t in w.tm.turns(tid) if t['task_id'] == broken['task_id']] == ['error'],
    )
    inbox_before = len(w.inbox)
    blocked_count = len(w.ts.team_queue(tid)['blocked'])
    hour = 3600
    check(
        'TC18 nhắc sau 24 giờ: mỗi việc bị chặn một lần',
        w.runner.remind_blocked(now=time.time() + 25 * hour) == blocked_count
        and w.runner.remind_blocked(now=time.time() + 26 * hour) == 0
        and len(w.inbox) == inbox_before + blocked_count
        and blocked_count >= 1,
    )
    reminders = w.inbox[inbox_before:]
    check(
        'tin nhắc xưng hô trung tính (bạn), không cố định anh',
        all('chờ bạn' in entry[1] and ' anh ' not in entry[1] for entry in reminders),
        str(reminders),
    )
    w.fake.say('ag_minh', 'work', 'Lần này được')
    w.runner.unblock(broken['task_id'], 'retry')
    w.drain()
    check('gỡ chặn chạy lại bước: việc xong', w.task(broken)['status'] == 'done')


def late_change_cases():
    """TC19 and TC20: a member leaves, the leader changes, the brief is amended or the job is
    cancelled while a turn is in progress."""
    w = World('late')
    # These cases fire an event between two steps, so the steps have to run one at a time.
    w.runner.job_parallel = 1
    team = w.team('Muộn')
    tid = team['team_id']

    async def hoa_removes_minh(req):
        w.tm.remove_member(tid, 'ag_minh')
        return 'Phần của Hoa xong'

    w.fake.say(
        'ag_lan',
        'plan',
        plan_text('Chia.', ('ag_hoa', 'b'), ('ag_minh', 'a')),
        plan_text('Giao lại cho Hoa.', ('ag_hoa', 'a')),
    )
    w.fake.say('ag_hoa', 'work', hoa_removes_minh)
    first = w.job(tid, 'Việc 1', 'l1')
    w.drain()
    check(
        'TC19 bỏ thành viên trước mốc engine: không gọi, hoàn lượt, trưởng nhóm phân công lại',
        not w.fake.by('ag_minh')
        and w.trail()
        == [
            ('ag_lan', 'plan'),
            ('ag_hoa', 'work'),
            ('ag_lan', 'plan'),
            ('ag_hoa', 'work'),
            ('ag_lan', 'synthesize'),
        ]
        and w.task(first)['status'] == 'done'
        and [t['status'] for t in w.tm.turns(tid) if t['agent_key'] == 'ag_minh'] == ['refunded'],
        str(w.trail()),
    )
    w.tm.add_member(tid, 'ag_minh', 'minh')
    w.forget_calls()

    async def minh_leaves(req):
        w.tm.remove_member(tid, 'ag_minh')
        return 'Minh làm xong nhưng đã rời'

    w.fake.say('ag_minh', 'work', minh_leaves)
    second = w.job(tid, 'Việc 2', 'l2', mentions=['ag_minh'])
    w.drain()
    late = w.job_messages(team, second, author='ag_minh')[0]
    check(
        'TC19 bỏ thành viên sau mốc engine: kết quả lưu, applied=0, có nhãn; việc trực tiếp vào assignee_removed',
        late['meta']['applied'] is False
        and late['meta']['status'] == 'member_left'
        and w.task(second)['block_kind'] == 'assignee_removed',
    )
    w.tm.add_member(tid, 'ag_minh', 'minh')
    w.forget_calls()

    async def leader_swapped(req):
        w.tm.set_leader(tid, 'ag_hoa')
        return plan_text('Chia.', ('ag_minh', 'a'))

    w.fake.say('ag_lan', 'plan', leader_swapped)
    w.fake.say('ag_hoa', 'plan', 'Hoa tự làm: xong')
    third = w.job(tid, 'Việc 3', 'l3')
    w.drain()
    stale_plan = w.job_messages(team, third, author='ag_lan')[0]
    check(
        'TC19 đổi trưởng nhóm giữa lượt điều phối: kế hoạch cũ không áp dụng, trưởng nhóm mới điều phối',
        stale_plan['meta']['applied'] is False
        and stale_plan['meta']['status'] == 'leader_changed'
        and not w.fake.by('ag_minh')
        and w.fake.by('ag_hoa', 'plan')
        and w.task(third)['status'] == 'done'
        and any(e['kind'] == 'coordinator_changed' for e in w.tm.events(tid)),
    )

    w.tm.set_leader(tid, None)
    unled = w.job(tid, 'Việc 4', 'l4')
    w.drain()
    check(
        'TC19 không có trưởng nhóm: việc chung vào no_leader, không âm thầm mất',
        w.task(unled)['block_kind'] == 'no_leader',
    )
    direct = w.job(tid, 'Việc 5', 'l5', mentions=['ag_minh'])
    w.drain()
    check(
        'TC19 không có trưởng nhóm: việc @ trực tiếp vẫn chạy', w.task(direct)['status'] == 'done'
    )
    w.tm.set_leader(tid, 'ag_lan')
    check(
        'chọn trưởng nhóm mới: việc no_leader về hàng',
        w.runner.resume_no_leader(tid) == 1 and w.task(unled)['status'] == 'team_queued',
    )
    w.ts.team_cancel(unled['task_id'])
    w.forget_calls()

    async def amended(req):
        w.ts.team_amend(req['task_id'], 'thêm bản tiếng Anh')
        return 'Bài theo yêu cầu cũ'

    w.fake.say('ag_minh', 'work', amended, 'Bài theo yêu cầu mới')
    revised = w.job(tid, 'Việc 6', 'l6', mentions=['ag_minh'])
    w.drain()
    earliest = w.job_messages(team, revised)[0]['meta']
    check(
        'TC20 sửa yêu cầu giữa bước: kết quả cũ applied=0 nhãn theo yêu cầu cũ, làm lại theo bản mới',
        earliest['status'] == 'old_revision'
        and earliest['applied'] is False
        and 'tiếng Anh' in w.fake.calls[1]['prompt']
        and w.task(revised)['result'] == 'Bài theo yêu cầu mới',
    )
    w.forget_calls()

    async def cancelled(req):
        w.ts.team_cancel(req['task_id'])
        return 'Xong nhưng đã huỷ'

    w.fake.say('ag_lan', 'plan', cancelled)
    dropped = w.job(tid, 'Việc 7', 'l7')
    w.drain()
    latest = w.job_messages(team, dropped)[-1]['meta']
    check(
        'TC20 huỷ giữa bước: kết quả đến sau lưu với nhãn, không chạy thêm',
        len(w.fake.calls) == 1
        and latest['status'] == 'late_cancelled'
        and w.task(dropped)['status'] == 'cancelled',
    )


def two_team_cases():
    """TC21-TC23: one agent in two teams at once, with no context leaking between them."""
    w = World('busy')
    team_x = w.team('Nhóm X')
    team_y = w.team('Nhóm Y', members=('ag_hoa', 'ag_minh'), leader='ag_hoa')
    x_id, y_id = team_x['team_id'], team_y['team_id']
    w.ss.append_team_message(
        team_y['session_id'], 'user', 'BÍ MẬT NHÓM Y', author_kind='owner', client_msg_id='y0'
    )
    private = w.ss.create_session(brain='B', channel='web')
    w.ss.append_message(private, 'user', 'CHUYỆN RIÊNG CỦA CHỦ')
    release_x = asyncio.Event()
    timeline = []

    async def minh_held_in_x(req):
        timeline.append(('start', req['team_id']))
        await release_x.wait()
        timeline.append(('end', req['team_id']))
        return 'Minh xong ở ' + req['team_id']

    async def minh_quick(req):
        timeline.append(('start', req['team_id']))
        return 'Minh xong ở ' + req['team_id']

    w.fake.say('ag_minh', 'work', minh_held_in_x, minh_quick)

    async def overlap_both_teams():
        w.job(x_id, 'Việc X', 'x1', mentions=['ag_minh'])
        await w.runner.dispatch_once(wait=False)
        await asyncio.sleep(0.05)
        w.job(y_id, 'Việc Y', 'y1', mentions=['ag_minh'])
        await w.runner.dispatch_once(wait=False)
        # Wait on the event itself: under load Y's turn takes several thread hops to begin.
        await wait_until(lambda: ('start', y_id) in timeline, 300)
        busy_in_y = w.runner.busy_view(y_id)
        release_x.set()
        await w.runner.wait_jobs()
        return busy_in_y

    busy_in_y = run(overlap_both_teams())
    # The busy lock is held per thread (agent + team) and tool turns share a TOOL_SLOTS-wide slot of
    # the folder, so Minh's Work step in Y begins while the one in X is still open.
    check(
        'TC21 cùng agent làm việc ở hai nhóm cùng lúc',
        timeline[:2] == [('start', x_id), ('start', y_id)] and ('end', x_id) in timeline,
        str(timeline),
    )
    check(
        'TC21 khoá bận theo mạch: nhóm Y không thấy agent bị nhóm X giữ',
        busy_in_y == {},
        str(busy_in_y),
    )
    check(
        'TC21 mỗi kết quả về đúng nhóm',
        [m['content'] for m in w.agent_messages(team_x)] == ['Minh xong ở ' + x_id]
        and [m['content'] for m in w.agent_messages(team_y)] == ['Minh xong ở ' + y_id],
    )
    x_call = [c for c in w.fake.calls if c['team_id'] == x_id][0]
    x_context = x_call['prompt'] + x_call['system']
    check(
        'TC22 lời nhắc nhóm X không chứa tin nhóm Y, chat riêng',
        'BÍ MẬT NHÓM Y' not in x_context
        and 'CHUYỆN RIÊNG' not in x_context
        and 'Nhóm X' in x_call['prompt'],
    )
    check('TC21 mạch thành viên riêng theo nhóm', x_call['thread'] == f'teammate:{x_id}:ag_minh')
    # Chat replies, plans and syntheses are text only; Work and Help steps carry the member's tools.
    check(
        'TC23 lượt trò chuyện, lập kế hoạch, tổng hợp chỉ chữ: không có công cụ (không naota_goal)',
        all(
            c.get('tools') == [] and not c.get('tool_turn')
            for c in w.fake.calls
            if c['role'] not in TR.TOOL_ROLES
        ),
    )
    check(
        'TC23 lượt Làm/Hỗ trợ của việc có bộ công cụ của trợ lý',
        all(
            c.get('tools') is None and c.get('tool_turn')
            for c in w.fake.calls
            if c['role'] in TR.TOOL_ROLES
        ),
    )

    w.tm.set_caps(x_id, {'busy_wait_s': 0.05})
    w.fake.say('ag_minh', 'work', 'không bao giờ tới')
    # A hold on the whole agent (pulse, review) still stops every team turn of that agent.
    check(
        'dòng giữ trọn agent chặn lượt nhóm',
        w.tm.acquire_busy('ag_minh', 'pulse', 'tu_pulse', lease_s=60),
    )
    check('nhóm X thấy agent đang bị giữ trọn', w.runner.busy_view(x_id).get('ag_minh') == 'pulse')

    async def wait_past_lease():
        held = w.job(x_id, 'Chờ Minh', 'x2', mentions=['ag_minh'])
        await w.runner.dispatch_once(wait=False)
        await w.runner.wait_jobs()
        return held

    held = run(wait_past_lease())
    w.tm.release_busy('ag_minh', 'tu_pulse')
    check(
        'chờ khoá bận quá hạn: agent_busy_long, lượt hoàn',
        w.task(held)['block_kind'] == 'agent_busy_long'
        and [t['status'] for t in w.tm.turns(x_id) if t['task_id'] == held['task_id']]
        == ['refunded'],
    )


def parallel_reply_cases():
    """One agent replies in two teams at once; inside one team it stays one at a time; the engine
    slot cap still applies."""
    w = World('parallel')
    team_x = w.team('Song song X', members=('ag_lan', 'ag_minh'), leader='ag_lan')
    team_y = w.team('Song song Y', members=('ag_hoa', 'ag_minh'), leader='ag_hoa')
    x_id, y_id = team_x['team_id'], team_y['team_id']
    live = Gauge()

    def held_answer(gate):
        async def answer(req):
            live.enter()
            try:
                await asyncio.wait_for(gate.wait(), 2)
            finally:
                live.leave()
            return 'Minh trả lời ở ' + req['team_id']

        return answer

    async def overlap_probe(gate, submitted):
        """Start every reply, wait for the first to begin, then give a second one room to start."""
        pending = [asyncio.ensure_future(w.runner.run_replies(s)) for s in submitted]
        await wait_until(lambda: live.now >= 1, 300)
        await asyncio.sleep(0.2)
        in_flight = live.now
        gate.set()
        return in_flight, await asyncio.gather(*pending)

    async def two_teams():
        gate = asyncio.Event()
        w.fake.say('ag_minh', 'member_reply', held_answer(gate), held_answer(gate))
        in_x = w.runner.submit(x_id, 'Minh ơi bên X', mentions=['ag_minh'], client_msg_id='px1')
        in_y = w.runner.submit(y_id, 'Minh ơi bên Y', mentions=['ag_minh'], client_msg_id='py1')
        pending = [asyncio.ensure_future(w.runner.run_replies(s)) for s in (in_x, in_y)]
        await wait_until(lambda: live.now == 2, 100)
        busy_in_y = w.runner.busy_view(y_id)
        gate.set()
        return await asyncio.gather(*pending), busy_in_y

    outs, busy_in_y = run(two_teams())
    check('cùng agent trả lời ở hai nhóm CÙNG LÚC', live.peak == 2, live)
    check('hai lượt đều đăng tin', all(o and o[0].get('message_id') for o in outs), outs)
    check('nhóm Y không báo agent bận ở nhóm X', busy_in_y == {}, busy_in_y)
    check('lượt xong thì không còn dòng khoá nào', w.tm.busy_of('ag_minh') is None)

    live.reset()

    async def same_team():
        gate = asyncio.Event()
        w.fake.say('ag_minh', 'member_reply', held_answer(gate), held_answer(gate))
        first = w.runner.submit(x_id, 'Câu một', mentions=['ag_minh'], client_msg_id='px2')
        second = w.runner.submit(x_id, 'Câu hai', mentions=['ag_minh'], client_msg_id='px3')
        in_flight, _ = await overlap_probe(gate, (first, second))
        return in_flight

    check(
        'cùng agent trong CÙNG nhóm vẫn một lượt một lúc (một mạch)',
        run(same_team()) == 1 and live.peak == 1,
        live,
    )

    live.reset()
    w.runner.engine_slots_api = 1

    async def one_engine_slot():
        gate = asyncio.Event()
        w.fake.say('ag_lan', 'leader_reply', held_answer(gate))
        w.fake.say('ag_hoa', 'leader_reply', held_answer(gate))
        to_lan = w.runner.submit(x_id, 'Lan ơi', client_msg_id='px4')
        to_hoa = w.runner.submit(y_id, 'Hoa ơi', client_msg_id='py4')
        return await overlap_probe(gate, (to_lan, to_hoa))

    in_flight, outs = run(one_engine_slot())
    check(
        'trần theo engine: một chỗ thì hai nhóm lần lượt, không mất lượt nào',
        in_flight == 1 and live.peak == 1 and all(o and o[0].get('message_id') for o in outs),
        (in_flight, live, outs),
    )
    limits = {row['key']: row['value'] for row in w.runner.limits_table(x_id)}
    # 17/11/2026: no cap on parallel teams unless one is set.
    check(
        'bảng giới hạn có trần theo engine và số nhóm song song',
        limits.get('engine_slots_api') == 1
        and limits.get('engine_slots_cli') == TR.ENGINE_SLOTS_CLI
        and limits.get('max_parallel_teams') is None
        and TR.MAX_PARALLEL_TEAMS == 0,
        limits,
    )
    check(
        'engine gói đăng ký dùng trần CLI, engine khác dùng trần API',
        w.runner.slots_for('anthropic-cli') == TR.ENGINE_SLOTS_CLI
        and w.runner.slots_for('openrouter') == 1,
    )


def cancel_mid_turn_cases():
    """TC20: cancelling a job while its turn is inside the engine."""
    w = World('cancel')
    team = w.team('Huỷ')
    tid = team['team_id']

    async def never_answers(req):
        await asyncio.Event().wait()

    w.fake.say('ag_minh', 'work', never_answers)
    endless = w.job(tid, 'Việc dài', 'q1', mentions=['ag_minh'])

    async def cancel_while_in_engine():
        await w.runner.dispatch_once(wait=False)
        # Wait until the turn has actually reached the engine; the I/O runs on a worker thread, so a
        # fixed 50 ms nap is too short on a busy machine.
        await wait_until(lambda: w.fake.by('ag_minh'), 500)
        previous = w.runner.cancel_job(endless['task_id'])
        await w.runner.wait_jobs()
        return previous

    previous = run(cancel_while_in_engine())
    check(
        'TC20 huỷ giữa lượt: ngắt lượt, lượt tính một lần (interrupted), bước huỷ, nhả khoá, không đăng kết quả',
        previous == 'team_running'
        and w.task(endless)['status'] == 'cancelled'
        and [t['status'] for t in w.tm.turns(tid)] == ['interrupted']
        and [s['status'] for s in w.tm.steps(endless['task_id'])] == ['cancelled']
        and w.tm.busy_of('ag_minh') is None
        and not w.agent_messages(team),
    )
    idle = w.job(tid, 'Việc chờ', 'q2')
    check(
        'huỷ việc chờ (không chạy): trả trạng thái trước',
        w.runner.cancel_job(idle['task_id']) == 'team_queued',
    )


def restart_cases():
    """TC17: the process dies with a step claimed, before or after the engine was reached."""
    w = World('restart')
    team = w.team('Restart')
    tid = team['team_id']

    def claimed_by_dead_worker(job, agent):
        w.ts.claim_team_next(tid, 'old-worker')
        w.runner.start_job_steps(job['task_id'])
        step = w.tm.next_queued_step(job['task_id'])
        w.tm.claim_step(step['step_id'])
        turn = w.tm.reserve_turn(tid, job['task_id'], step['step_id'], agent, 'work')
        return step['step_id'], turn

    early = w.job(tid, 'Trước mốc', 'r1', mentions=['ag_minh'])
    early_step, early_turn = claimed_by_dead_worker(early, 'ag_minh')
    w.tm.acquire_busy('ag_minh', tid, early_turn)
    recovered = w.runner.recover()
    check(
        'TC17 restart trước mốc engine: hoàn lượt, bước về chờ, việc tiếp tục',
        w.tm.turn(early_turn)['status'] == 'refunded'
        and w.tm.step(early_step)['status'] == 'queued'
        and early['task_id'] in recovered['resumed']
        and w.tm.busy_of('ag_minh') is None,
    )
    run(w.runner.resume_jobs(recovered['resumed']))
    check('TC17 việc tiếp tục chạy xong', w.task(early)['status'] == 'done')

    late = w.job(tid, 'Sau mốc', 'r2', mentions=['ag_hoa'])
    late_step, late_turn = claimed_by_dead_worker(late, 'ag_hoa')
    w.tm.mark_engine(late_turn, 'fake', 'fake-model')
    w.forget_calls()
    recovered = w.runner.recover()
    # 16/11/2026, the owner asked that teams pick their work back up after every update: the job is
    # no longer parked for a Continue click, it goes on with a fresh step
    # (see tests/python/test_team_resume_after_restart.py).
    check(
        'TC17 restart sau mốc engine: lượt interrupted tính một lần, bước interrupted, việc tự làm tiếp bằng một bước mới',
        w.tm.turn(late_turn)['status'] == 'interrupted'
        and w.tm.step(late_step)['status'] == 'interrupted'
        and late['task_id'] in recovered['resumed']
        and w.task(late)['status'] == 'team_running'
        and [s['status'] for s in w.tm.steps(late['task_id'])].count('queued') == 1
        and w.fake.calls == [],
    )


def malformed_directive_cases():
    """Review Focus 5: broken or unknown NAOTA_TEAM blocks are dropped with a note."""
    w = World('badops')
    team = w.team('Khối sai')
    tid = team['team_id']
    junk = (
        'Chia.\n<!-- NAOTA_TEAM: {hỏng -->'
        + directive(op='fly')
        + directive(op='peter_feedback_placeholder_removed', message_id=1, note='x')
    )
    w.fake.say('ag_lan', 'plan', plan_text(junk, ('ag_nguoi_ngoai', 'x'), ('ag_minh', 'ok')))
    w.job(tid, 'Việc', 'z1')
    w.drain()
    plan = [m for m in w.messages(team) if m['meta'].get('role') == 'plan'][0]
    plan_notes = plan['meta'].get('notes', [])
    joined = ' '.join(plan_notes)
    # Pilot finding: an op name the model invented is never echoed to the owner, and two unknown
    # ops share a single note line.
    check(
        'khối hỏng, op lạ, giao người ngoài nhóm: bỏ op, ghi chú; op đúng vẫn chạy',
        'JSON' in joined
        and 'ag_nguoi_ngoai' in joined
        and 'fly' not in joined
        and 'peter_feedback' not in joined
        and plan_notes.count(TR.UNKNOWN_OP_NOTE) == 1
        and w.trail() == [('ag_lan', 'plan'), ('ag_minh', 'work')]
        and 'NAOTA_TEAM' not in plan['content'],
    )

    w.forget_calls()
    w.fake.say('ag_minh', 'member_reply', plan_text('Giao luôn.', ('ag_hoa', 'x')))
    w.reply(w.runner.submit(tid, 'Minh?', mentions=['ag_minh'], client_msg_id='z2'))
    check(
        'lượt trò chuyện không được giao việc hay nhờ người khác',
        len(w.fake.calls) == 1 and not w.waiting(tid),
    )


def review_fix_cases():
    """Fixes that came out of the final T1 review (I1-I4 and follow-ups)."""
    w = World('review')
    team = w.team('Review')
    tid = team['team_id']

    w.fake.say('ag_lan', 'plan', plan_text('Chia.', ('minh', 'a'), ('Hoa', 'b')))
    w.job(tid, 'Việc tên hiển thị', 'v1')
    w.drain()
    order = w.trail()
    check(
        'review I1: giao theo tên hiển thị (khác hoa thường) vẫn tới đúng người',
        order[0] == ('ag_lan', 'plan')
        and sorted(order[1:3]) == [('ag_hoa', 'work'), ('ag_minh', 'work')],
        str(order),
    )

    w.forget_calls()
    w.fake.say('ag_lan', 'plan', plan_text('Chia.', ('Người lạ', 'a')))
    stranger = w.job(tid, 'Việc giao người lạ', 'v2')
    w.drain()
    stranger_task = w.task(stranger)
    check(
        'review I1: kế hoạch có lệnh giao mà mọi lệnh đều bị bỏ thì việc bị chặn, không báo xong',
        stranger_task['status'] == 'team_blocked' and stranger_task['block_kind'] == 'failed',
        str((stranger_task['status'], stranger_task['block_kind'])),
    )
    w.ts.team_cancel(stranger['task_id'])

    w.forget_calls()

    async def amend_during_work(req):
        w.ts.team_amend(req['task_id'], 'thêm bản tiếng Anh')
        return 'Minh bản cũ'

    w.fake.say('ag_minh', 'work', amend_during_work, 'Minh bản mới')
    w.fake.say('ag_hoa', 'work', 'Hoa bản mới')
    pair_job = w.job(tid, 'Hai bạn làm', 'v3', mentions=['ag_minh', 'ag_hoa'])
    w.drain()
    redone = sorted(
        s['agent_key']
        for s in w.tm.steps(pair_job['task_id'])
        if s['kind'] == 'work' and s['status'] == 'done' and s['job_revision'] == 2
    )
    check(
        'review I2: sửa yêu cầu việc @ nhiều người: mọi người được giao đều làm lại theo bản mới',
        redone == ['ag_hoa', 'ag_minh'] and w.task(pair_job)['status'] == 'done',
        str(redone),
    )

    w.forget_calls()

    async def pause_during_plan(req):
        w.tm.update(tid, status='paused')
        return plan_text('Chia.', ('ag_minh', 'a'))

    w.fake.say('ag_lan', 'plan', pause_during_plan)
    paused_job = w.job(tid, 'Việc tạm dừng nhanh', 'v4')

    async def pause_then_resume():
        await w.runner.dispatch_once(wait=False)
        for _ in range(50):
            await asyncio.sleep(0.02)
            if all(job.done() for job in w.runner._jobs.values()):
                break
        w.tm.update(tid, status='active')
        await w.runner.resume_team(tid)
        await w.runner.wait_jobs()

    run(pause_then_resume())
    check(
        'review I3: tạm dừng rồi tiếp tục ngay: việc chạy tiếp tới xong, không kẹt',
        w.task(paused_job)['status'] == 'done',
        w.task(paused_job)['status'],
    )

    w.fake.unreachable = {'ag_hoa'}
    crash = w.job(tid, 'Hoa làm', 'v5', mentions=['ag_hoa'])
    w.drain()
    crash_task = w.task(crash)
    hoa_turns = [t['status'] for t in w.tm.turns(tid) if t['task_id'] == crash['task_id']]
    check(
        'review I4: lỗi bất ngờ trước mốc engine: hoàn lượt, việc bị chặn failed, bước không treo running',
        crash_task['status'] == 'team_blocked'
        and crash_task['block_kind'] == 'failed'
        and hoa_turns == ['refunded']
        and all(s['status'] != 'running' for s in w.tm.steps(crash['task_id'])),
        str((crash_task['status'], hoa_turns)),
    )
    w.fake.unreachable = set()
    w.ts.team_cancel(crash['task_id'])

    w.forget_calls()
    paused_chat = w.runner.submit(
        tid, 'Ai đó trả lời', mentions=['ag_minh', 'ag_hoa'], client_msg_id='v6'
    )
    w.tm.update(tid, status='paused')
    w.reply(paused_chat)
    check(
        'review: nhóm tạm dừng sau khi gửi: lượt trả lời chưa chạy thì không chạy, không tốn lượt',
        w.fake.calls == []
        and not [
            t for t in w.tm.turns(tid) if t['role'] == 'member_reply' and t['status'] != 'refunded'
        ],
    )
    w.tm.update(tid, status='active')

    same_question = ask('Hỏi Hoa.', 'ag_hoa', 'q')
    w.fake.say('ag_minh', 'work', same_question, same_question, 'Lần này có kết quả')
    repeat = w.job(tid, 'Minh lặp', 'v7', mentions=['ag_minh'])
    w.drain()
    stalled = [s for s in w.tm.steps(repeat['task_id']) if s['note'] and 'tiến triển' in s['note']]
    check(
        'review: bước không tiến triển không được áp dụng, thành bước lỗi để Chạy lại',
        w.task(repeat)['block_kind'] == 'no_progress'
        and stalled
        and stalled[0]['status'] == 'failed'
        and stalled[0]['applied'] is False,
        str(stalled),
    )
    w.runner.unblock(repeat['task_id'], 'retry')
    w.drain()
    check(
        'review: Chạy lại sau không tiến triển: chạy lại bước, việc xong với kết quả mới',
        w.task(repeat)['status'] == 'done' and w.task(repeat)['result'] == 'Lần này có kết quả',
        w.task(repeat)['result'],
    )

    async def cancelled_wait_keeps_no_lock():
        w.tm.acquire_busy('ag_tu', 'tm_khac', 'tu_khac', lease_s=60)
        patient_team = dict(team, caps=dict(team['caps'], busy_wait_s=5))
        waiter = asyncio.ensure_future(w.runner._acquire(patient_team, 'ag_tu', 'tu_x'))
        await asyncio.sleep(0.1)
        waiter.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiter
        return w.runner._lock_for(w.tm.busy_slot('ag_tu', tid)).locked()

    check(
        'review: huỷ lúc đang chờ khoá bận trong kho không giữ khoá trong tiến trình',
        run(cancelled_wait_keeps_no_lock()) is False,
    )
    w.tm.release_busy('ag_tu', 'tu_khac')


def wave_cases():
    """Several @ in one message answer together; a job's Work steps run in waves."""
    w = World('wave')
    team = w.team('Đợt')
    tid = team['team_id']
    live = Gauge()

    def slow(text, gate=None, *, startup_delay=0, rendezvous=False):
        """An answer that counts itself in flight. With a gate it waits for it (a rendezvous gate is
        opened by the second arrival); without one it just takes 0.1 s."""

        async def answer(req):
            if startup_delay:
                await asyncio.sleep(startup_delay)
            live.enter()
            try:
                if gate is None:
                    await asyncio.sleep(0.1)
                else:
                    if rendezvous and live.now == 2:
                        gate.set()
                    await asyncio.wait_for(gate.wait(), 10 if rendezvous else 2)
            finally:
                live.leave()
            return text

        return answer

    pair_chat = w.runner.submit(
        tid, 'Hai bạn xem giúp', mentions=['ag_minh', 'ag_hoa'], client_msg_id='w1'
    )

    async def both_answers_overlap():
        # Each answer waits for the other one, and Hoa starts late on purpose. A runner that
        # answers one by one times out here and misses the peak of two.
        both_started = asyncio.Event()
        w.fake.say('ag_minh', 'member_reply', slow('Minh trả lời', both_started, rendezvous=True))
        w.fake.say(
            'ag_hoa',
            'member_reply',
            slow('Hoa trả lời', both_started, startup_delay=0.2, rendezvous=True),
        )
        return await w.runner.run_replies(pair_chat)

    outs = run(both_answers_overlap())
    check(
        'nhiều @ trong một tin: trả lời CÙNG LÚC', live.peak == 2 and len(outs) == 2, (live, outs)
    )
    check(
        'cả hai lượt có kết cục done',
        [x['status'] for x in w.tm.replies_of(tid, pair_chat['message_id'])] == ['done', 'done'],
        w.tm.replies_of(tid, pair_chat['message_id']),
    )

    live.reset()

    async def cancel_both_replies():
        gate = asyncio.Event()
        w.fake.say('ag_minh', 'member_reply', slow('không tới', gate))
        w.fake.say('ag_hoa', 'member_reply', slow('không tới', gate))
        sub = w.runner.submit(tid, 'Rồi huỷ', mentions=['ag_minh', 'ag_hoa'], client_msg_id='w2')
        replying = asyncio.ensure_future(w.runner.run_replies(sub))
        await wait_until(lambda: live.now == 2, 100)
        replying.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await replying
        return sub

    halted = run(cancel_both_replies())
    rows = w.tm.replies_of(tid, halted['message_id'])
    check(
        'huỷ giữa lúc trả lời song song: mọi lượt thành lỗi có Thử lại, không treo',
        [x['status'] for x in rows] == ['error', 'error']
        and all(x['reason'] == 'interrupted' for x in rows),
        rows,
    )
    check(
        'huỷ xong không còn dòng khoá bận',
        w.tm.busy_of('ag_minh') is None and w.tm.busy_of('ag_hoa') is None,
    )

    # One step of a wave fails: its partner is still applied, Retry reruns only the failed step and
    # the synthesis then sees both results.
    w.forget_calls()
    live.reset()
    # The failing step is listed FIRST, which also proves clean results are applied before the
    # failure is handled.
    w.fake.say('ag_lan', 'plan', plan_text('Chia.', ('ag_hoa', 'phần B'), ('ag_minh', 'phần A')))
    w.fake.say('ag_minh', 'work', slow('Phần A xong'))
    w.fake.say('ag_hoa', 'work', RuntimeError('engine hỏng'))
    w.fake.say('ag_hoa', 'work', 'Phần B xong')
    w.fake.say('ag_lan', 'synthesize', 'Tổng hợp A và B')
    halves = w.job(tid, 'Việc chia đôi', 'w3')
    w.drain()
    by_owner = {(s['agent_key'], s['kind']): s for s in w.tm.steps(halves['task_id'])}
    check('đợt có một bước lỗi: việc dừng failed', w.task(halves)['block_kind'] == 'failed')
    check(
        'bước tốt cùng đợt vẫn được áp dụng, không thành đến muộn',
        by_owner[('ag_minh', 'work')]['status'] == 'done'
        and by_owner[('ag_minh', 'work')]['applied'] is True,
        by_owner,
    )
    w.runner.unblock(halves['task_id'], 'retry')
    w.drain()
    check(
        'Chạy lại: chỉ bước lỗi chạy lại, việc xong bằng bản tổng hợp hai kết quả',
        w.task(halves)['status'] == 'done'
        and len(w.fake.by('ag_minh', 'work')) == 1
        and len(w.fake.by('ag_hoa', 'work')) == 2
        and 'Phần A xong' in w.fake.by('ag_lan', 'synthesize')[0]['prompt']
        and 'Phần B xong' in w.fake.by('ag_lan', 'synthesize')[0]['prompt'],
        w.task(halves),
    )

    # Both steps of a wave fail: one parks the job for Retry, the other goes back to the queue
    # (nothing lost), and Retry redoes both.
    w.forget_calls()
    w.fake.say('ag_lan', 'plan', plan_text('Chia.', ('ag_minh', 'phần C'), ('ag_hoa', 'phần D')))
    w.fake.say('ag_minh', 'work', RuntimeError('hỏng 1'), 'Phần C xong')
    w.fake.say('ag_hoa', 'work', RuntimeError('hỏng 2'), 'Phần D xong')
    w.fake.say('ag_lan', 'synthesize', 'Tổng hợp C và D')
    double_fault = w.job(tid, 'Việc hai lỗi', 'w4')
    w.drain()
    work_steps = [s for s in w.tm.steps(double_fault['task_id']) if s['kind'] == 'work']
    check(
        'hai bước lỗi: một bước failed, bước kia về hàng chờ',
        sorted(s['status'] for s in work_steps) == ['failed', 'queued']
        and w.task(double_fault)['status'] == 'team_blocked',
        [(s['agent_key'], s['status']) for s in work_steps],
    )
    w.runner.unblock(double_fault['task_id'], 'retry')
    w.drain()
    synthesis = w.fake.by('ag_lan', 'synthesize')
    check(
        'Chạy lại sau hai lỗi: cả hai phần làm lại, tổng hợp đủ',
        w.task(double_fault)['status'] == 'done'
        and synthesis
        and 'Phần C xong' in synthesis[0]['prompt']
        and 'Phần D xong' in synthesis[0]['prompt'],
        (w.task(double_fault), w.trail()),
    )

    # Cancelling in the middle of a wave interrupts every running turn and cancels the job.
    w.forget_calls()
    live.reset()

    async def cancel_during_wave():
        gate = asyncio.Event()
        w.fake.say('ag_lan', 'plan', plan_text('Chia.', ('ag_minh', 'E'), ('ag_hoa', 'F')))
        w.fake.say('ag_minh', 'work', slow('không tới', gate))
        w.fake.say('ag_hoa', 'work', slow('không tới', gate))
        doomed = w.job(tid, 'Việc bị huỷ giữa đợt', 'w5')
        await w.runner.dispatch_once(wait=False)
        await wait_until(lambda: live.now == 2, 200)
        peak = live.peak
        w.runner.cancel_job(doomed['task_id'], 'chủ huỷ')
        await w.runner.wait_jobs()
        return doomed, peak

    doomed, peak = run(cancel_during_wave())
    check('hai bước Làm của một việc chạy cùng lúc', peak == 2, peak)
    doomed_turns = [t for t in w.tm.turns(tid) if t['task_id'] == doomed['task_id']]
    check(
        'huỷ giữa đợt: việc huỷ, hai lượt đang chạy đều bị ngắt và tính một lần',
        w.task(doomed)['status'] == 'cancelled'
        and sorted(t['status'] for t in doomed_turns if t['role'] == 'work')
        == ['interrupted', 'interrupted'],
        [t['status'] for t in doomed_turns],
    )
    check('huỷ xong không còn dòng khoá bận', all(w.tm.busy_of(k) is None for k in AGENTS))

    # NAOTA_TEAM_JOB_PARALLEL=1 brings back one Work step at a time.
    w.forget_calls()
    live.reset()
    w.runner.job_parallel = 1
    w.fake.say('ag_lan', 'plan', plan_text('Chia.', ('ag_minh', 'G'), ('ag_hoa', 'H')))
    w.fake.say('ag_minh', 'work', slow('G xong'))
    w.fake.say('ag_hoa', 'work', slow('H xong'))
    serial = w.job(tid, 'Việc lần lượt', 'w6')
    w.drain()
    check(
        'một chỗ mỗi việc: bước Làm chạy lần lượt',
        live.peak == 1 and w.task(serial)['status'] == 'done',
        live,
    )


def malformed_plan_cases():
    """Regression: a plan whose NAOTA_TEAM block is malformed must block, not finish as done."""
    w = World('malformed_plan')
    team = w.team('Malformed Plan')
    tid = team['team_id']

    def plan_message(job):
        return [m for m in w.job_messages(team, job) if m['meta'].get('role') == 'plan'][0]

    def roles():
        return [call['role'] for call in w.fake.calls]

    # 1. The block never closes (no "-->") and there is no usable assign.
    w.fake.say(
        'ag_lan',
        'plan',
        'Plan 3 parts.\n<!-- NAOTA_TEAM: {"op": "assign", "agent": "ag_minh", "brief": "do x"}}',
    )
    unclosed = w.job(tid, 'Unclosed plan directive', 'mp1')
    w.drain()
    unclosed_task = w.task(unclosed)
    unclosed_plan = plan_message(unclosed)
    unclosed_steps = w.tm.steps(unclosed['task_id'])
    check(
        'plan with unclosed NAOTA_TEAM directive blocks instead of finishing done',
        unclosed_task['status'] == 'team_blocked'
        and unclosed_task['block_kind'] == 'failed'
        and unclosed_steps[0]['status'] == 'failed'
        and not unclosed_plan['meta'].get('job_result')
        and 'NAOTA_TEAM' not in unclosed_plan['content']
        and any('-->' in n for n in unclosed_plan['meta'].get('notes', []))
        and roles() == ['plan'],
        (
            unclosed_task['status'],
            unclosed_task['block_kind'],
            unclosed_steps[0]['status'],
            unclosed_plan['meta'],
        ),
    )
    w.ts.team_cancel(unclosed['task_id'])

    # 2. The block closes but its JSON is broken, and again there is no usable assign.
    w.forget_calls()
    w.fake.say('ag_lan', 'plan', 'Plan.\n<!-- NAOTA_TEAM: {broken -->')
    bad_json = w.job(tid, 'Broken JSON plan directive', 'mp2')
    w.drain()
    bad_json_task = w.task(bad_json)
    bad_json_plan = plan_message(bad_json)
    bad_json_steps = w.tm.steps(bad_json['task_id'])
    check(
        'plan with invalid JSON NAOTA_TEAM directive and no assigns blocks instead of finishing done',
        bad_json_task['status'] == 'team_blocked'
        and bad_json_task['block_kind'] == 'failed'
        and bad_json_steps[0]['status'] == 'failed'
        and not bad_json_plan['meta'].get('job_result')
        and any('JSON' in n for n in bad_json_plan['meta'].get('notes', []))
        and roles() == ['plan'],
        (bad_json_task['status'], bad_json_task['block_kind'], bad_json_steps[0]['status']),
    )
    w.ts.team_cancel(bad_json['task_id'])

    # 3. An unclosed block on one line swallows the valid block after it, so the JSON parse fails
    # and the job blocks cleanly.
    w.forget_calls()
    w.fake.say(
        'ag_lan',
        'plan',
        'Plan.\n<!-- NAOTA_TEAM: {"op": "assign", "agent": "ag_minh", "brief": "a"}}\n'
        '<!-- NAOTA_TEAM: {"op": "assign", "agent": "ag_hoa", "brief": "b"} -->',
    )
    swallowed = w.job(tid, 'Swallowed plan directive', 'mp3')
    w.drain()
    swallowed_task = w.task(swallowed)
    check(
        'plan where unclosed directive breaks subsequent block blocks instead of finishing done',
        swallowed_task['status'] == 'team_blocked'
        and swallowed_task['block_kind'] == 'failed'
        and roles() == ['plan'],
        (swallowed_task['status'], swallowed_task['block_kind'], roles()),
    )
    w.ts.team_cancel(swallowed['task_id'])

    # 4. Plain text with no block marker at all still finishes as done.
    w.forget_calls()
    w.fake.say('ag_lan', 'plan', 'Small task, handled directly: finished.')
    plain = w.job(tid, 'Plain plan', 'mp4')
    w.drain()
    plain_task = w.task(plain)
    plain_plan = plan_message(plain)
    check(
        'plain-text plan without NAOTA_TEAM marker still finishes done',
        plain_task['status'] == 'done' and plain_plan['meta'].get('job_result') is True,
        (plain_task['status'], plain_plan['meta']),
    )


routing_cases()
leader_plan_cases()
help_cases()
cap_cases()
late_change_cases()
two_team_cases()
parallel_reply_cases()
cancel_mid_turn_cases()
restart_cases()
malformed_directive_cases()
review_fix_cases()
wave_cases()
malformed_plan_cases()

raise SystemExit(1 if fails else 0)
