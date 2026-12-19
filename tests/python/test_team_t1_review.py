"""Team chat T1: regression guard for code review round 1 (R1 to R5) and round 2 (R7 to R9).

    python tests/run.py team_t1_review -v

The reviews live in exports/reviews/PR-628-T1-code-r*-review.md. Every scenario goes through the
REAL factory `main._team_engine_for` (only `team_engine.build` is swapped for a fake engine that has
`query`) and real SQLite stores in a temp folder, so no model is ever called. R6 (downgrading and
upgrading the whole store set) lives in test_team_rollback.py because it needs the previous code.
Each group carries a valid control case too: the right path still ends "done", a valid lesson is
still stored, and so on.

The check labels stay word for word: test_team_acceptance_matrix.py looks them up in this file.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import gc
import os
import sqlite3
import tempfile
import threading
import time
import types
from pathlib import Path
from typing import NamedTuple
from unittest.mock import patch

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-review-')
SCRATCH = Path(tempfile.mkdtemp(prefix='naota-team-review-w-'))

import main  # noqa: E402
import sessions  # noqa: E402
import task_store  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402

failures = []


def verify(label, passed, detail=''):
    suffix = f'  {str(detail)[:400]}' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


def run(coro):
    return asyncio.run(coro)


def member_info(slug, name):
    return {
        'slug': slug,
        'name': name,
        'system': f'You are {name}.',
        'model': '',
        'model_provider': '',
    }


AGENTS = {'agent-one': member_info('one', 'One'), 'agent-two': member_info('two', 'Two')}
# Stable key -> agent info. Tests edit this to fake deleting an agent and recreating its slug.
IDENTITIES = dict(AGENTS)


def lookup_identity(root, key):
    return IDENTITIES.get(key)


class FakeEngine:
    """Looks like a real engine (`query`); `on_query` fires as the turn reaches the engine."""

    def __init__(self, events, on_query=None, available=True):
        self.events = events
        self.on_query = on_query
        self.available = available
        self.prompts = []

    def is_available(self):
        return self.available

    async def query(self, prompt):
        self.prompts.append(prompt)
        if self.on_query:
            self.on_query()
        for event in self.events:
            yield event


folder_counter = [0]


def next_folder(label):
    folder_counter[0] += 1
    return SCRATCH / f'{folder_counter[0]:02d}-{label}'


def write_agent_files(folder, keys):
    (folder / 'agents').mkdir(parents=True)
    for key in keys:
        info = AGENTS[key]
        (folder / 'agents' / f"{info['slug']}.md").write_text(
            f"---\nname: {info['name']}\nrole: Helper\n---\n", encoding='utf-8', newline='\n'
        )


class TeamWorld(NamedTuple):
    runner: TR.TeamRunner
    teams: team_store.TeamStore
    tasks: task_store.TaskStore
    chats: sessions.SessionStore
    team: dict
    folder: Path


def open_stores(folder):
    chats = sessions.SessionStore(db_path=folder / 'chat.db')
    tasks = task_store.TaskStore(folder / 'kanban.sqlite3')
    teams = team_store.TeamStore(folder / 'team.sqlite3')
    return chats, tasks, teams


def new_team(chats, teams, folder, name):
    team_id = team_store.new_team_id()
    session_id = chats.create_session(brain=str(folder), channel=f'team:{team_id}')
    teams.create_team(str(folder), name, '', session_id, team_id=team_id)
    return team_id


def build_world(label, engine_for=None, members=('agent-one', 'agent-two')):
    folder = next_folder(label)
    write_agent_files(folder, members)
    chats, tasks, teams = open_stores(folder)
    team_id = new_team(chats, teams, folder, label)
    for key in members:
        teams.add_member(team_id, key, AGENTS[key]['slug'])
    teams.set_leader(team_id, members[0])
    runner = TR.TeamRunner(
        teams=teams,
        tasks=tasks,
        sessions=chats,
        engine_for=engine_for or main._team_engine_for,
        agent_info=lookup_identity,
    )
    return TeamWorld(runner, teams, tasks, chats, teams.get(team_id), folder)


def memory_files_text(folder):
    files = (p for p in folder.glob('memory/agents/**/*') if p.is_file())
    return '\n'.join(p.read_text(encoding='utf-8') for p in files)


def scoped_lessons(prefix='team:'):
    """T3 part L: team-turn lessons land in the scoped lesson store (`agent_lessons`), not MEMORY.md."""
    import agent_lessons

    store = main._resonance_store()
    agent_lessons.ensure(store)
    with contextlib.closing(store._conn()) as conn:
        rows = conn.execute('SELECT * FROM agent_lessons WHERE scope LIKE ?', (prefix + '%',))
        return [dict(row) for row in rows]


def memory_text(folder):
    """All durable agent memory: MEMORY.md files plus the scoped lesson store (each case's marker is unique)."""
    lesson_texts = '\n'.join(row['text'] for row in scoped_lessons(''))
    return memory_files_text(folder) + '\n' + lesson_texts


def replace_engine_build(return_value=None, side_effect=None):
    """Swap `team_engine.build` (team turns no longer use `_resonance_engine`).

    The fake source keeps the old return shape, (engine or None, info), so the cases read the same:
    a None engine makes `build` raise TeamEngineUnavailable the way a text-only provider would.
    """
    queued = iter(side_effect) if isinstance(side_effect, list) else None

    def produce(system, tag):
        if queued is not None:
            return next(queued)
        if side_effect is not None:
            return side_effect(system, tag)
        return return_value

    def fake_build(spec, base, tag, settings=None, **_kw):
        engine, why = produce(getattr(base, 'system_prompt', ''), tag)
        if engine is None:
            reason = (why or {}).get('reason') or why
            raise main.team_engine.TeamEngineUnavailable(str(reason), spec.get('provider', ''))
        return engine

    # Work and Help steps use `build_tools` (the member's toolkit); every other turn uses `build`.
    return patch.multiple(main.team_engine, build=fake_build, build_tools=fake_build)


@contextlib.contextmanager
def fake_team_engines(**build_kwargs):
    with patch.object(main, '_team_agent_info', side_effect=lookup_identity):
        with replace_engine_build(**build_kwargs):
            yield


def agent_messages(chats, team):
    page = chats.get_team_messages_page(team['session_id'], limit=200)
    return [msg for msg in page['messages'] if msg['author_kind'] == 'agent']


def statuses(turns):
    return [turn['status'] for turn in turns]


def lock_is_held(runner, key='agent-one'):
    lock = runner._locks.get(key)
    return bool(lock and lock.locked())


def direct_job(
    label,
    events,
    *,
    effect=None,
    available=True,
    build=None,
    mention='agent-one',
    text='Viết tóm tắt',
):
    """Run one @-mentioned job through the real factory.

    `effect(world, job_id)` fires while the turn sits at the engine. `build` replaces the engine
    construction step altogether (for example to return None or to raise).
    """
    world = build_world(label)
    submitted = world.runner.submit(
        world.team['team_id'], text, mentions=[mention], as_job=True, client_msg_id=label
    )
    job_id = submitted['task_id']
    created = {}

    def engine_source(system, tag):
        if build is not None:
            return build()
        hook = (lambda: effect(world, job_id)) if effect else None
        engine = FakeEngine(events, hook, available)
        created['engine'] = engine
        return engine, {'reason': 'fake'}

    with fake_team_engines(side_effect=engine_source):
        run(world.runner.dispatch_once())
    return types.SimpleNamespace(
        world=world,
        job=job_id,
        task=world.tasks.get_task(job_id),
        turns=world.teams.turns(world.team['team_id']),
        msgs=agent_messages(world.chats, world.team),
        engine=created.get('engine'),
    )


class ScriptedReplies:
    """engine_for that records each request and answers from a list (then 'OK')."""

    def __init__(self, answers=None):
        self.requests = []
        self.answers = list(answers or [])

    def engine_for(self, team, key, role):
        async def answer(request):
            self.requests.append(request)
            return {'text': self.answers.pop(0) if self.answers else 'OK'}

        return 'fake', 'fake', answer


def final(content, **extra):
    return {'type': 'final', 'content': content, **extra}


# ============= R1: an engine error or empty result never becomes a product =============
BROKEN_OUTCOMES = {
    'final_error': [final('Engine failed', is_error=True, subtype='error_during_execution')],
    'auth_race': [final('Please run /login', auth_refresh_race=True)],
    'error_after_final': [final('Câu trả lời'), {'type': 'error', 'content': 'socket closed'}],
    'error_event': [{'type': 'error', 'content': 'rate limited'}, final('Câu trả lời')],
    'tool_call': [{'type': 'tool_call', 'name': 'Write', 'input': {}}, final('OK')],
    'tool_result': [{'type': 'tool_result', 'content': 'x'}, final('OK')],
    'empty_final': [final('')],
    'blank_final': [final('  \n ')],
    'no_final': [{'type': 'text', 'content': 'đang nghĩ'}],
}
# A Work step has the member's tools, so a tool call there is ordinary work (checked first), not an
# error. Chat replies stay text only; the reply case further down shows a tool call still breaks them.
TOOL_STEPS_OK = ('tool_call', 'tool_result')


def reply_once(world, text, msg_id):
    return run(
        world.runner.run_replies(
            world.runner.submit(world.team['team_id'], text, client_msg_id=msg_id)
        )
    )


def section_r1():
    for name in TOOL_STEPS_OK:
        outcome = direct_job(f'r1-{name}', BROKEN_OUTCOMES[name])
        verify(
            f'R1 {name}: lượt Làm có công cụ, gọi công cụ rồi trả final thì việc xong',
            outcome.task['status'] == 'done' and statuses(outcome.turns) == ['ok'],
            (outcome.task, outcome.turns),
        )
    for name, events in BROKEN_OUTCOMES.items():
        if name in TOOL_STEPS_OK:
            continue
        outcome = direct_job(f'r1-{name}', events)
        turns = outcome.turns
        # "rate limited" is temporary and the step made no tool call, so the job waits for its own
        # retry (team_retry) rather than the owner's Retry button. It is still never a product.
        kind = 'auto_retry' if name == 'error_event' else 'failed'
        verify(
            f"R1 {name}: việc không xong, bị chặn '{kind}'",
            outcome.task['status'] == 'team_blocked' and outcome.task['block_kind'] == kind,
            outcome.task,
        )
        verify(
            f"R1 {name}: lượt đã gọi model nên TÍNH (error, có mốc engine), không hoàn, không 'ok'",
            statuses(turns) == ['error'] and turns[0]['engine_at'] is not None,
            turns,
        )
        verify(f'R1 {name}: không có tin kết quả nào của agent', outcome.msgs == [], outcome.msgs)

    usage_then_final = [
        {'type': 'usage', 'input_tokens': 5, 'output_tokens': 3},
        final('Bản tóm tắt hợp lệ'),
    ]
    outcome = direct_job('r1-control', usage_then_final)
    verify(
        'R1 đối chứng: final hợp lệ thì việc xong, lượt ok, có token',
        outcome.task['status'] == 'done'
        and [(turn['status'], turn['tokens_in']) for turn in outcome.turns] == [('ok', 5)]
        and outcome.task['result'] == 'Bản tóm tắt hợp lệ',
    )
    recovered_stream = [
        {'type': 'error', 'content': 'mất mạch', 'resume_failed': True},
        final('Đã mồi lại, trả lời'),
    ]
    outcome = direct_job('r1-resume', recovered_stream)
    verify(
        'R1 đối chứng: lỗi mất mạch đã được engine mồi lại trong lượt không biến lượt tốt thành lỗi',
        outcome.task['status'] == 'done',
    )

    # Retry once the engine answers properly: the job completes.
    outcome = direct_job('r1-retry', BROKEN_OUTCOMES['final_error'])
    world = outcome.world
    with fake_team_engines(return_value=(FakeEngine([final('Lần này ổn')]), {})):
        world.runner.unblock(outcome.job, 'retry')
        run(world.runner.dispatch_once())
    verify(
        'R1 Chạy lại sau lỗi engine: việc xong, hai lượt đều tính (error rồi ok)',
        world.tasks.get_task(outcome.job)['status'] == 'done'
        and sorted(statuses(world.teams.turns(world.team['team_id']))) == ['error', 'ok'],
    )

    # A chat turn: an error final must not turn into a reply.
    world = build_world('r1-reply')
    with fake_team_engines(return_value=(FakeEngine(BROKEN_OUTCOMES['final_error']), {})):
        results = reply_once(world, 'Chào', 'r1-reply')
    verify(
        'R1 lượt trò chuyện final lỗi: kết cục error, không đăng câu trả lời, lượt tính',
        statuses(results) == ['error']
        and agent_messages(world.chats, world.team) == []
        and statuses(world.teams.turns(world.team['team_id'])) == ['error'],
    )
    # Chat replies are text only, so a tool call there still breaks the turn.
    world = build_world('r1-reply-tool')
    with fake_team_engines(return_value=(FakeEngine(BROKEN_OUTCOMES['tool_call']), {})):
        results = reply_once(world, 'Chào', 'r1-reply-tool')
    verify(
        'R1 lượt trò chuyện gọi công cụ: vẫn là lỗi (trò chuyện chỉ chữ), không đăng câu trả lời',
        statuses(results) == ['error'] and agent_messages(world.chats, world.team) == [],
    )

    text_only = TR.TextOnlyOutcome()
    for event in (
        {'type': 'text', 'content': 'a'},
        {'type': 'usage', 'input_tokens': 2, 'output_tokens': 1},
        final('Xong'),
    ):
        text_only.note(event)
    verify(
        'R1 hợp đồng chỉ chữ: final hợp lệ trả chữ và token',
        text_only.result() == {'text': 'Xong', 'tokens_in': 2, 'tokens_out': 1},
    )
    text_only = TR.TextOnlyOutcome()
    text_only.note(final('x', is_error=True, subtype='error_max_turns'))
    try:
        text_only.result()
        raised_kind = None
    except TR.EngineOutcomeError as exc:
        raised_kind = exc.kind
    verify(
        'R1 hợp đồng chỉ chữ: final is_error ném EngineOutcomeError(final_error)',
        raised_kind == 'final_error',
    )


# ============= R2: the next turn sees earlier history (bounded window, this team only) =============
def section_r2():
    replies = ScriptedReplies(['ANSWER_ONE: đã ghi nhận ngân sách.'])
    world = build_world('r2', replies.engine_for)
    reply_once(world, 'SOURCE_739: budget 73 million', 'a')
    reply_once(world, 'Divide that budget into three parts.', 'b')
    second_prompt = replies.requests[1]['prompt']
    verify(
        'R2 lượt thứ hai có tin gốc của chủ và câu trả lời trước',
        'SOURCE_739' in second_prompt and 'ANSWER_ONE' in second_prompt,
        second_prompt,
    )
    verify(
        'R2 câu trả lời trước của chính agent có nhãn (bạn), tin sau lượt trước có nhãn mới',
        'One (bạn)] ANSWER_ONE' in second_prompt and ' mới Chủ nhóm] Divide' in second_prompt,
        second_prompt,
    )

    # Scope control: another team in the same store must not leak in.
    other_team = new_team(world.chats, world.teams, world.folder, 'B')
    world.teams.add_member(other_team, 'agent-one', 'one')
    world.teams.set_leader(other_team, 'agent-one')
    run(
        world.runner.run_replies(
            world.runner.submit(other_team, 'SECRET_B chỉ của nhóm B', client_msg_id='sb')
        )
    )
    reply_once(world, 'Tiếp tục nhé', 'c')
    verify(
        'R2 không đưa dữ liệu nhóm khác vào prompt',
        'SECRET_B' not in replies.requests[-1]['prompt']
        and 'SECRET_B' in replies.requests[-2]['prompt'],
    )

    # Limits: at most the 20 latest messages and at most 8,000 characters.
    replies = ScriptedReplies()
    world = build_world('r2-cap', replies.engine_for)
    for index in range(25):
        world.chats.append_team_message(
            world.team['session_id'],
            'user',
            f'MSG_{index:02d}',
            author_kind='owner',
            client_msg_id=f'm{index}',
        )
    reply_once(world, 'Câu hỏi cuối', 'last')
    prompt = replies.requests[-1]['prompt']
    verify(
        'R2 trần 20 tin: tin cũ nhất ngoài cửa sổ bị bỏ, tin gần nhất còn',
        'MSG_05' not in prompt and 'MSG_06' in prompt and 'MSG_24' in prompt,
        prompt[-1500:],
    )
    world.chats.append_team_message(
        world.team['session_id'],
        'user',
        'BIG_' + 'x' * 9000,
        author_kind='owner',
        client_msg_id='big',
    )
    reply_once(world, 'SHORT_AFTER', 'short')
    prompt = replies.requests[-1]['prompt']
    verify(
        'R2 trần 8.000 ký tự: tin quá dài không vào cửa sổ, tin mới hơn vẫn có',
        'BIG_' not in prompt.split('\n\n')[0] and 'SHORT_AFTER' in prompt,
    )


# ============= R3: invalid output never reaches durable memory =============
LESSON_SUFFIX = '\nNAOTA_LESSON: when: {} | do: write the result down | evidence: this r3 test run'


def result_with_lesson(marker):
    return [final('Kết quả' + LESSON_SUFFIX.format(marker))]


def leave_team(world, job_id):
    world.teams.remove_member(world.team['team_id'], 'agent-one')


def cancel_job(world, job_id):
    world.tasks.team_cancel(job_id)


def amend_job(world, job_id):
    world.tasks.team_amend(job_id, 'thêm phần mới')


LATE_CHANGES = {'member_left': leave_team, 'cancelled': cancel_job, 'revision': amend_job}


def section_r3():
    outcome = direct_job('r3-control', result_with_lesson('GOOD_LESSON_101'))
    folder = outcome.world.folder
    verify(
        'R3 đối chứng: đầu ra hợp lệ ghi bài học vào bộ nhớ agent, tin sạch marker',
        'GOOD_LESSON_101' in memory_text(folder)
        and outcome.task['status'] == 'done'
        and 'NAOTA_LESSON' not in outcome.msgs[0]['content'],
    )
    good = [row for row in scoped_lessons() if 'GOOD_LESSON_101' in row['text']]
    verify(
        'R3 + T3: bài học của lượt nhóm vào phạm vi team:<id> (nguồn self, gắn lượt), không vào MEMORY.md',
        len(good) == 1
        and good[0]['scope'] == f"team:{outcome.world.team['team_id']}"
        and good[0]['source'] == 'self'
        and '"turn:' in good[0]['source_refs_json']
        and 'GOOD_LESSON_101' not in memory_files_text(folder),
        good,
    )

    # Nobody owns a team turn the way the owner owns a direct chat, so a NAOTA_RULE there is kept
    # only as a lesson with a situation and evidence; a bare one-liner (maybe echoed from another
    # member) is dropped.
    outcome = direct_job('r3-rule', [final('Kết quả\nNAOTA_RULE: RULE_202 luôn viết ngắn')])
    verify(
        'R3 NAOTA_RULE một câu trong lượt nhóm: bóc khỏi tin, KHÔNG ghi bộ nhớ (không có bằng chứng)',
        'RULE_202' not in memory_text(outcome.world.folder)
        and 'NAOTA_RULE' not in outcome.msgs[0]['content']
        and outcome.task['status'] == 'done',
        memory_text(outcome.world.folder),
    )
    shaped_rule = (
        'Kết quả\nNAOTA_RULE: when: RULE_203 summary '
        '| do: keep it short | evidence: the long draft was cut in this run'
    )
    outcome = direct_job('r3-rule-shaped', [final(shaped_rule)])
    verify(
        'R3 NAOTA_RULE có tình huống và bằng chứng trong lượt nhóm: ghi thành bài học phạm vi nhóm',
        'RULE_203' in memory_text(outcome.world.folder)
        and 'NAOTA_RULE' not in outcome.msgs[0]['content'],
    )

    # A reply turn answers the owner's own message, so a rule there is the owner's: kept as a team lesson.
    world = build_world('r3-rule-reply')
    owner_rule_engine = FakeEngine([final('Dạ\nNAOTA_RULE: RULE_204 luôn viết ngắn')])
    with fake_team_engines(return_value=(owner_rule_engine, {})):
        results = reply_once(world, 'Từ giờ viết ngắn thôi', 'r3-rule-reply')
    team_scope = f"team:{world.team['team_id']}"
    posted = agent_messages(world.chats, world.team)
    verify(
        'R3 NAOTA_RULE trong lượt trả lời tin của chủ nhóm: vẫn ghi thành bài học phạm vi nhóm, tin sạch marker',
        statuses(results) == ['done']
        and 'RULE_204' in memory_text(world.folder)
        and any(row['scope'] == team_scope for row in scoped_lessons() if 'RULE_204' in row['text'])
        and posted
        and 'NAOTA_RULE' not in posted[0]['content'],
        (results, memory_text(world.folder)),
    )

    for name, change in LATE_CHANGES.items():
        marker = f'LATE_{name.upper()}_739'
        outcome = direct_job(f'r3-{name}', result_with_lesson(marker), effect=change)
        first_msg = outcome.msgs[0] if outcome.msgs else {'meta': {}}
        verify(
            f'R3 {name}: đầu ra muộn KHÔNG ghi bài học vào bộ nhớ agent',
            marker not in memory_text(outcome.world.folder),
            memory_text(outcome.world.folder),
        )
        held = ' '.join(first_msg['meta'].get('held_lessons') or [])
        verify(
            f'R3 {name}: đầu ra muộn giữ làm bằng chứng trên tin (applied=false, bài học treo)',
            first_msg['meta'].get('applied') is False and marker in held,
            first_msg['meta'],
        )

    # The leader changes during the planning step (a shared job with no @).
    world = build_world('r3-leader')
    job_id = world.runner.submit(
        world.team['team_id'], 'Việc chung', as_job=True, client_msg_id='lead'
    )['task_id']
    planner = FakeEngine(
        result_with_lesson('LATE_LEADER_739'),
        lambda: world.teams.set_leader(world.team['team_id'], 'agent-two'),
    )
    new_leader = FakeEngine([final('Two tự làm xong')])
    with fake_team_engines(side_effect=[(planner, {}), (new_leader, {})]):
        run(world.runner.dispatch_once())
    verify(
        'R3 đổi trưởng nhóm giữa lượt điều phối: kế hoạch cũ không ghi bài học, trưởng nhóm mới làm tiếp',
        'LATE_LEADER_739' not in memory_text(world.folder)
        and world.tasks.get_task(job_id)['status'] == 'done',
    )

    # Delete the agent and recreate the SAME slug mid-turn: the old stable key no longer points at it.
    def recreate_same_slug(world, job_id):
        IDENTITIES.pop('agent-one', None)
        IDENTITIES['agent-one-new'] = dict(AGENTS['agent-one'])

    outcome = direct_job(
        'r3-recreate', result_with_lesson('LATE_RECREATE_739'), effect=recreate_same_slug
    )
    IDENTITIES.clear()
    IDENTITIES.update(AGENTS)
    verify(
        'R3 xoá rồi tạo lại cùng slug: bài học của mã cũ không vào bộ nhớ của agent mới',
        'LATE_RECREATE_739' not in memory_text(outcome.world.folder),
        memory_text(outcome.world.folder),
    )

    # No gap between check and write: while a removal holds the accept lock, acceptance waits for
    # it and then sees the member has gone.
    lock_taken = threading.Event()

    def remove_while_holding_lock(world, job_id):
        def holder():
            with world.runner.accept_lock:
                lock_taken.set()
                time.sleep(0.3)
                world.teams.remove_member(world.team['team_id'], 'agent-one')

        threading.Thread(target=holder, daemon=True).start()
        lock_taken.wait(2)

    outcome = direct_job(
        'r3-race', result_with_lesson('LATE_RACE_739'), effect=remove_while_holding_lock
    )
    verify(
        'R3 bỏ thành viên trong khoá chấp nhận: pha chấp nhận đợi khoá, thấy đã rời, không ghi bài học',
        'LATE_RACE_739' not in memory_text(outcome.world.folder)
        and outcome.msgs[0]['meta']['status'] == 'member_left',
        outcome.msgs,
    )

    # The same turn processed twice: the lesson is committed exactly once.
    world = build_world('r3-twice', ScriptedReplies().engine_for)
    team_id = world.team['team_id']

    def settled_turn(status):
        turn = world.teams.reserve_turn(team_id, None, None, 'agent-one', 'leader_reply')
        world.teams.mark_engine(turn, 'fake', 'fake')
        world.teams.settle_turn(turn, status)
        return turn

    ok_turn = settled_turn('ok')
    commits = []
    accepted = {'text': 'Trả lời', 'commit': lambda: commits.append(1), 'lessons': ['L']}
    for _ in range(2):
        world.runner._accept(
            team_id, 'agent-one', 'leader_reply', None, None, ok_turn, accepted, None, None
        )
    verify('R3 xử lý lặp cùng lượt: commit đúng một lần', commits == [1], commits)
    failed_turn = settled_turn('error')
    verify(
        "R3 lượt không 'ok' không giành được quyền ghi",
        world.teams.claim_commit(failed_turn) is False,
    )


# ============= R4: a turn whose engine was never built is not counted =============
def section_r4():
    def engine_missing():
        return None, {'reason': 'provider chưa sẵn sàng'}

    def build_crashes():
        raise RuntimeError('cấu hình hỏng')

    variants = (
        ('none', {'build': engine_missing}),
        ('unavailable', {'available': False}),
        ('build_raises', {'build': build_crashes}),
    )
    for name, options in variants:
        outcome = direct_job(f'r4-{name}', [final('không bao giờ tới')], **options)
        turns = outcome.turns
        verify(
            f'R4 {name}: lượt hoàn đúng một lần, không có mốc engine',
            statuses(turns) == ['refunded'] and turns[0]['engine_at'] is None,
            turns,
        )
        verify(
            f'R4 {name}: không lời gọi model nào',
            (outcome.engine is None) or outcome.engine.prompts == [],
        )
        verify(
            f'R4 {name}: việc bị chặn có lý do để Chạy lại, trần ngày không bị trừ',
            outcome.task['status'] == 'team_blocked'
            and 'engine' in (outcome.task['block_reason'] or '')
            and outcome.world.teams.count_team_turns(outcome.world.team['team_id'], 0) == 0,
            outcome.task,
        )

    # Cancelled while the engine is still being built (before the engine mark): refunded, not interrupted.
    unblock_build = threading.Event()

    def build_slowly():
        unblock_build.wait(5)
        return FakeEngine([final('x')]), {}

    world = build_world('r4-cancel')
    team_id = world.team['team_id']
    job_id = world.runner.submit(
        team_id, 'Việc', mentions=['agent-one'], as_job=True, client_msg_id='c'
    )['task_id']

    def turn_reserved_and_busy():
        reserved = [turn for turn in world.teams.turns(team_id) if turn['status'] == 'reserved']
        return reserved and world.teams.busy_of('agent-one')

    async def cancel_during_build():
        await world.runner.dispatch_once(wait=False)
        for _ in range(300):
            if turn_reserved_and_busy():
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        world.runner.cancel_job(job_id)
        await world.runner.wait_jobs()
        unblock_build.set()

    with fake_team_engines(side_effect=lambda system, tag: build_slowly()):
        run(cancel_during_build())
    verify(
        'R4 huỷ khi engine đang dựng: lượt hoàn (không interrupted), khoá bận nhả',
        statuses(world.teams.turns(team_id)) == ['refunded']
        and world.teams.busy_of('agent-one') is None,
        world.teams.turns(team_id),
    )

    # A restart while a turn is reserved but has not reached the engine: recovery refunds it once,
    # and a second recovery changes nothing.
    world = build_world('r4-restart')
    world.teams.reserve_turn(world.team['team_id'], None, None, 'agent-one', 'leader_reply')
    world.runner.recover()
    world.runner.recover()
    snapshot = [
        (turn['status'], turn['engine_at']) for turn in world.teams.turns(world.team['team_id'])
    ]
    verify(
        'R4 phục hồi sau restart: lượt chưa tới mốc hoàn đúng một lần',
        snapshot == [('refunded', None)],
    )


# ============= R5: blocking I/O stays off the event loop =============
def delayed(fn, seconds=0.25, log=None, name=''):
    """Wrap a store method so every call first sleeps `seconds` (and optionally logs when it ends)."""

    def wrapper(*args, **kwargs):
        time.sleep(seconds)
        result = fn(*args, **kwargs)
        if log is not None:
            log.append((name, time.monotonic()))
        return result

    return wrapper


async def longest_stall(make_coro):
    """Run `make_coro()` next to a 5 ms heartbeat; return (worst heartbeat gap in ms, result)."""
    gaps = []
    finished = asyncio.Event()
    # Collect garbage BEFORE measuring: a generation-2 sweep in a process that loaded all of `main`
    # stops every thread for about 130 ms and lands in the window at random, so any change in how
    # many objects get created would turn this red with no blocking I/O at all. The test watches
    # blocking I/O, not Python's collection schedule.
    gc.collect()

    async def heartbeat():
        while not finished.is_set():
            started_at = time.perf_counter()
            await asyncio.sleep(0.005)
            gaps.append(time.perf_counter() - started_at)

    beating = asyncio.create_task(heartbeat())
    await asyncio.sleep(0.02)
    result = await make_coro()
    finished.set()
    await beating
    return round(max(gaps) * 1000, 1), result


def hammer(worker, threads=8):
    pool = [threading.Thread(target=worker) for _ in range(threads)]
    for thread in pool:
        thread.start()
    for thread in pool:
        thread.join()


async def cancel_twice_after(task, first_wait, second_wait):
    await asyncio.sleep(first_wait)
    task.cancel()
    await asyncio.sleep(second_wait)
    task.cancel()


def section_r5():
    replies = ScriptedReplies()
    world = build_world('r5-reply', replies.engine_for)
    teams, chats = world.teams, world.chats
    with (
        patch.object(teams, 'reserve_turn', side_effect=delayed(teams.reserve_turn)),
        patch.object(teams, 'settle_turn', side_effect=delayed(teams.settle_turn)),
        patch.object(chats, 'append_team_message', side_effect=delayed(chats.append_team_message)),
    ):
        submitted = world.runner.submit(world.team['team_id'], 'Hello', client_msg_id='lag')
        stall, _ = run(longest_stall(lambda: world.runner.run_replies(submitted)))
    verify(
        'R5 lượt trả lời với kho chậm 250 ms mỗi ghi: event loop không bị chặn quá 100 ms',
        stall < 100,
        stall,
    )

    world = build_world('r5-job', ScriptedReplies().engine_for)
    teams, tasks = world.teams, world.tasks
    job_id = world.runner.submit(
        world.team['team_id'], 'Việc', mentions=['agent-one'], as_job=True, client_msg_id='j'
    )['task_id']
    with (
        patch.object(tasks, 'get_task', side_effect=delayed(tasks.get_task, 0.1)),
        patch.object(teams, 'claim_step', side_effect=delayed(teams.claim_step)),
        patch.object(teams, 'finish_step', side_effect=delayed(teams.finish_step)),
    ):
        stall, _ = run(longest_stall(lambda: world.runner.dispatch_once()))
    verify(
        'R5 việc nhóm với kho chậm: event loop không bị chặn, việc vẫn xong',
        stall < 100 and tasks.get_task(job_id)['status'] == 'done',
        (stall, tasks.get_task(job_id)['status']),
    )

    # Since 17/11/2026 teams have no daily turn cap. A daily cap of 1 sent in is not stored, so two
    # simultaneous turns both run. Counting and writing in one transaction is still checked on the
    # store underneath (daily cap and per-job cap, many threads).
    replies = ScriptedReplies()
    world = build_world('r5-cap', replies.engine_for)
    team_id = world.team['team_id']
    first = world.runner.submit(team_id, 'A', mentions=['agent-one'], client_msg_id='x1')
    second = world.runner.submit(team_id, 'B', mentions=['agent-two'], client_msg_id='x2')
    world.teams.set_caps(team_id, {'daily_turns': 1})

    async def both_replies():
        return await asyncio.gather(
            world.runner.run_replies(first), world.runner.run_replies(second)
        )

    with patch.object(
        world.teams, 'reserve_turn', side_effect=delayed(world.teams.reserve_turn, 0.1)
    ):
        results = run(both_replies())
    reply_statuses = sorted(result[0]['status'] for result in results)
    counted = [turn for turn in world.teams.turns(team_id) if turn['status'] != 'refunded']
    verify(
        'R5 hai lượt đồng thời, trần ngày 1 gửi lên (đã bỏ): cả hai lượt chạy, không lượt nào chạm trần',
        world.teams.get(team_id)['caps']['daily_turns'] is None
        and reply_statuses == ['done', 'done']
        and len(replies.requests) == 2
        and len(counted) == 2,
        (reply_statuses, len(replies.requests)),
    )

    shared_store = team_store.TeamStore(SCRATCH / 'r5-threads.sqlite3')
    daily_won, daily_refused = [], []

    def grab_daily():
        try:
            daily_won.append(
                shared_store.reserve_turn(
                    'tmX', None, None, 'a', 'leader_reply', daily_cap=3, day_start=0
                )
            )
        except team_store.TurnCapReached:
            daily_refused.append(1)

    hammer(grab_daily)
    verify(
        'R5 tám luồng giữ chỗ cùng lúc, trần 3: đúng 3 lượt, 5 lượt bị từ chối',
        len(daily_won) == 3 and len(daily_refused) == 5,
        (len(daily_won), len(daily_refused)),
    )
    job_won, job_refusals = [], []

    def grab_for_one_job():
        try:
            job_won.append(shared_store.reserve_turn('tmY', 't_y', None, 'a', 'work', task_cap=2))
        except team_store.TurnCapReached as exc:
            job_refusals.append(str(exc))

    hammer(grab_for_one_job)
    verify(
        'R5 tám luồng giữ chỗ cùng một việc, trần lượt mỗi việc 2: đúng 2 lượt, 6 lượt bị từ chối',
        len(job_won) == 2 and len(job_refusals) == 6 and set(job_refusals) == {'task_turns'},
        (len(job_won), job_refusals),
    )

    # Cancel (twice) while a worker thread writes the reserved turn: wait for the write, then refund;
    # no orphan turn and no stuck lock.
    replies = ScriptedReplies()
    world = build_world('r5-cancel', replies.engine_for)
    submitted = world.runner.submit(world.team['team_id'], 'Hello', client_msg_id='cc')

    async def cancel_during_reserve():
        task = asyncio.ensure_future(world.runner.run_replies(submitted))
        await cancel_twice_after(task, 0.05, 0.05)
        try:
            await task
            return 'finished'
        except asyncio.CancelledError:
            return 'cancelled'

    with patch.object(
        world.teams, 'reserve_turn', side_effect=delayed(world.teams.reserve_turn, 0.3)
    ):
        ending = run(cancel_during_reserve())
    verify(
        "R5 huỷ lặp khi đang giữ chỗ: lượt vừa ghi được hoàn, không còn 'reserved', không gọi engine, không kẹt khoá",
        ending == 'cancelled'
        and statuses(world.teams.turns(world.team['team_id'])) == ['refunded']
        and replies.requests == []
        and world.teams.busy_of('agent-one') is None
        and not lock_is_held(world.runner),
        (ending, world.teams.turns(world.team['team_id'])),
    )

    # Cancel while a worker thread settles the turn: settling finishes (no 'running' left behind),
    # and the busy row is released only AFTER settling completes.
    replies = ScriptedReplies()
    world = build_world('r5-settle', replies.engine_for)
    submitted = world.runner.submit(world.team['team_id'], 'Hello', client_msg_id='cs')
    timeline = []

    async def cancel_during_settle():
        task = asyncio.ensure_future(world.runner.run_replies(submitted))
        for _ in range(300):
            if replies.requests:
                break
            await asyncio.sleep(0.01)
        await cancel_twice_after(task, 0.05, 0.02)
        try:
            await task
        except asyncio.CancelledError:
            pass

    teams = world.teams
    with (
        patch.object(
            teams, 'settle_turn', side_effect=delayed(teams.settle_turn, 0.3, timeline, 'settle')
        ),
        patch.object(
            teams, 'release_busy', side_effect=delayed(teams.release_busy, 0, timeline, 'release')
        ),
    ):
        run(cancel_during_settle())
    order = [name for name, _ in timeline]
    verify(
        "R5 huỷ khi đang chốt lượt: lượt chốt 'ok' (không treo running), nhả khoá sau khi chốt xong",
        statuses(teams.turns(world.team['team_id'])) == ['ok']
        and order[:2] == ['settle', 'release']
        and teams.busy_of('agent-one') is None
        and not lock_is_held(world.runner),
        (teams.turns(world.team['team_id']), order),
    )

    # Cancel while a worker thread takes the busy row: the row just taken is undone and the
    # in-process lock is released.
    world = build_world('r5-busy', ScriptedReplies().engine_for)
    submitted = world.runner.submit(world.team['team_id'], 'Hello', client_msg_id='cb')

    async def cancel_during_busy():
        task = asyncio.ensure_future(world.runner.run_replies(submitted))
        await asyncio.sleep(0.1)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    with patch.object(
        world.teams, 'acquire_busy', side_effect=delayed(world.teams.acquire_busy, 0.3)
    ):
        run(cancel_during_busy())
    verify(
        'R5 huỷ khi đang lấy khoá bận: dòng khoá nhả, khoá trong tiến trình nhả, lượt hoàn',
        world.teams.busy_of('agent-one') is None
        and not lock_is_held(world.runner)
        and statuses(world.teams.turns(world.team['team_id'])) == ['refunded'],
        world.teams.turns(world.team['team_id']),
    )

    # The store errors while reserving: no row at all, the job is blocked with a reason, no stuck lock.
    world = build_world('r5-error', ScriptedReplies().engine_for)
    job_id = world.runner.submit(
        world.team['team_id'], 'Việc', mentions=['agent-one'], as_job=True, client_msg_id='e'
    )['task_id']
    locked_db = sqlite3.OperationalError('database is locked')
    with patch.object(world.teams, 'reserve_turn', side_effect=locked_db):
        run(world.runner.dispatch_once())
    blocked = world.tasks.get_task(job_id)
    verify(
        "R5 kho lỗi khi giữ chỗ: việc chặn 'failed' có lý do, không có lượt, không kẹt khoá",
        blocked['status'] == 'team_blocked'
        and 'database is locked' in blocked['block_reason']
        and world.teams.turns(world.team['team_id']) == []
        and not lock_is_held(world.runner),
        blocked,
    )

    gap, code = run(probe_message_route())
    verify(
        'R5 route gửi tin với kho phiên chậm 250 ms: 200 và event loop không bị chặn quá 100 ms',
        code == 200 and gap < 100,
        (gap, code),
    )


async def probe_message_route():
    """Hit the real write route (POST /teams/{id}/messages) while the session store is slow."""
    import httpx

    brain = SCRATCH / 'route-brain'
    write_agent_files(brain, ('agent-one', 'agent-two'))
    main._TEAM_API.deps.spawn = lambda coro: coro.close() if asyncio.iscoroutine(coro) else None

    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url='http://127.0.0.1:8080') as client:
        created = await client.post(
            f'/teams?brain={brain}',
            json={'name': 'Route', 'members': ['one'], 'leader_slug': 'one'},
        )
        team_id = created.json()['team']['team_id']
        store = main.get_store()
        with patch.object(
            store, 'append_team_message', side_effect=delayed(store.append_team_message)
        ):

            async def post_message():
                return await client.post(
                    f'/teams/{team_id}/messages?brain={brain}',
                    json={'text': 'Xin chào', 'client_msg_id': 'route-1'},
                )

            gap, response = await longest_stall(post_message)
        return gap, response.status_code


# ============= R7, R8, R9 (T1 review round 2): apply boundary, shared pool, recovery after a write =============
WAIT_S = 5  # seconds: every synchronous wait below is bounded instead of relying on a fixed sleep


class MultiWorld(NamedTuple):
    runner: TR.TeamRunner
    teams: team_store.TeamStore
    tasks: task_store.TaskStore
    chats: sessions.SessionStore
    team_list: list


def build_multi(label, engine_fn, count=1, members=1):
    """`count` teams with `members` agents each (agent-<team>-<i>); the first agent leads.

    The engine is an async function taking a fake request, and agent_info accepts any key.
    """
    folder = next_folder(label)
    folder.mkdir(parents=True)
    chats, tasks, teams = open_stores(folder)
    team_list = []
    for team_no in range(count):
        team_id = new_team(chats, teams, folder, f'{label}{team_no}')
        for member_no in range(members):
            teams.add_member(team_id, f'agent-{team_no}-{member_no}', f'a{team_no}{member_no}')
        teams.set_leader(team_id, f'agent-{team_no}-0')
        team_list.append(teams.get(team_id))
    runner = TR.TeamRunner(
        teams=teams,
        tasks=tasks,
        sessions=chats,
        engine_for=lambda *a: ('fake', 'fake', engine_fn),
        agent_info=lambda root, key: {'slug': key, 'name': key, 'system': 'Fake'},
    )
    return MultiWorld(runner, teams, tasks, chats, team_list)


def barrier_at_apply(runner, kinds):
    """Stop the first step of one of `kinds` at the door of `_apply_step`, i.e. after its output
    was accepted and posted but before it is applied."""
    arrived = threading.Event()
    let_go = threading.Event()
    real_apply = runner._apply_step

    def guarded(team, task, step, out):
        if step['kind'] in kinds and not arrived.is_set():
            arrived.set()
            if not let_go.wait(WAIT_S):
                raise TimeoutError('test barrier')
        return real_apply(team, task, step, out)

    return guarded, arrived, let_go


async def interfere_at_apply(runner, kinds, action):
    """Run the real dispatch; when a `kinds` step reaches the apply door, run `action` on a worker
    thread (as a route would), then let the step continue."""
    guarded, arrived, let_go = barrier_at_apply(runner, kinds)
    report = {}
    with patch.object(runner, '_apply_step', side_effect=guarded):
        dispatching = asyncio.ensure_future(runner.dispatch_once())
        reached = await asyncio.to_thread(arrived.wait, WAIT_S)
        try:
            if reached:
                report['action'] = await asyncio.to_thread(action)
        finally:
            let_go.set()
        await asyncio.wait_for(dispatching, 20)
    report['reached'] = reached
    return report


def answers_in_order(answers, committed=None):
    """A fake engine replying from `answers`; each reply's `commit` records its text in `committed`."""
    requests = []

    async def respond(request):
        requests.append(request)
        position = len(requests)
        text = answers[position - 1] if position <= len(answers) else f'EXTRA_{position}'

        def commit():
            if committed is not None:
                committed.append(text)

        return {'text': text, 'commit': commit, 'lessons': [f'L_{text}']}

    return respond, requests


def under_accept_lock(runner, operation):
    def locked():
        with runner.accept_lock:
            return operation()

    return locked


def submit_job(world, text, mentions=None):
    team_id = world.team_list[0]['team_id']
    options = {'mentions': mentions} if mentions else {}
    return world.runner.submit(team_id, text, as_job=True, client_msg_id='j', **options)['task_id']


def section_r7():
    # 1. The plan answers directly (assigns nobody) and the brief is amended between accept and
    #    apply (the reviewer's scenario).
    committed = []
    engine, requests = answers_in_order(['OLD_RESULT', 'NEW_RESULT'], committed)
    world = build_multi('r7-plan', engine)
    team = world.team_list[0]
    job_id = submit_job(world, 'Original brief')
    amend = under_accept_lock(
        world.runner, lambda: world.tasks.team_amend(job_id, 'NEW_REQUIREMENT')
    )
    report = run(interfere_at_apply(world.runner, ('plan',), amend))
    task = world.tasks.get_task(job_id)
    stale_posts = [
        msg for msg in agent_messages(world.chats, team) if msg['content'] == 'OLD_RESULT'
    ]
    verify(
        'R7 kế hoạch trả lời trực tiếp: tới cửa áp dụng, sửa yêu cầu thành công (bản 2)',
        report.get('reached') and report.get('action') == 2,
        report,
    )
    verify(
        'R7 kế hoạch: yêu cầu mới KHÔNG bị chốt bằng kết quả bản cũ; làm lại và chốt NEW_RESULT ở bản 2',
        task['status'] == 'done'
        and task['team_rev'] == 2
        and task['result'] == 'NEW_RESULT'
        and len(requests) == 2,
        (task['status'], task['team_rev'], task['result'], len(requests)),
    )
    first_step = [
        (step['job_revision'], step['status'], bool(step['applied']))
        for step in world.teams.steps(job_id)
    ][0]
    verify(
        'R7 kế hoạch: bước bản 1 không áp dụng; tin cũ còn làm bằng chứng (applied=false, old_revision)',
        first_step == (1, 'cancelled', False)
        and stale_posts
        and stale_posts[0]['meta']['applied'] is False
        and stale_posts[0]['meta']['status'] == 'old_revision'
        and not stale_posts[0]['meta'].get('job_result'),
        (world.teams.steps(job_id), stale_posts and stale_posts[0]['meta']),
    )
    verify(
        'R7 kế hoạch: bài học của kết quả cũ không ghi, của kết quả mới ghi đúng một lần',
        committed == ['NEW_RESULT'],
        committed,
    )

    # 2. Control: without an amendment revision 1 completes normally and its lesson is written once.
    committed = []
    engine, requests = answers_in_order(['OLD_RESULT'], committed)
    world = build_multi('r7-plan-control', engine)
    job_id = submit_job(world, 'Original brief')
    run(interfere_at_apply(world.runner, ('plan',), lambda: None))
    task = world.tasks.get_task(job_id)
    verify(
        'R7 đối chứng: không sửa thì bản 1 chốt OLD_RESULT, một lượt, bài học một lần',
        task['status'] == 'done'
        and task['team_rev'] == 1
        and task['result'] == 'OLD_RESULT'
        and len(requests) == 1
        and committed == ['OLD_RESULT'],
        (task, committed),
    )

    # 3. A work step (direct @) amended at the apply door: the assignee redoes it for the new revision.
    engine, requests = answers_in_order(['OLD_WORK', 'NEW_WORK'])
    world = build_multi('r7-work', engine)
    job_id = submit_job(world, 'Viết', mentions=['agent-0-0'])
    amend = under_accept_lock(world.runner, lambda: world.tasks.team_amend(job_id, 'thêm'))
    report = run(interfere_at_apply(world.runner, ('work',), amend))
    task = world.tasks.get_task(job_id)
    verify(
        'R7 bước làm: kết quả cũ không chốt bản 2; làm lại, chốt NEW_WORK',
        report.get('action') == 2
        and task['status'] == 'done'
        and task['team_rev'] == 2
        and task['result'] == 'NEW_WORK',
        (report, task['status'], task['result']),
    )

    # 4. A synthesis step amended at the apply door: the old synthesis is dropped, both members redo
    #    their parts and the synthesis runs again.
    engine, requests = answers_in_order(['W1', 'W2', 'OLD_SYNTH', 'W1b', 'W2b', 'NEW_SYNTH'])
    world = build_multi('r7-synth', engine, members=3)
    job_id = submit_job(world, 'Hai phần', mentions=['agent-0-1', 'agent-0-2'])
    amend = under_accept_lock(world.runner, lambda: world.tasks.team_amend(job_id, 'đổi hướng'))
    report = run(interfere_at_apply(world.runner, ('synthesize',), amend))
    task = world.tasks.get_task(job_id)
    verify(
        'R7 tổng hợp: tổng hợp bản cũ không chốt bản 2; chốt NEW_SYNTH sau khi làm lại',
        report.get('reached')
        and report.get('action') == 2
        and task['status'] == 'done'
        and task['team_rev'] == 2
        and task['result'] == 'NEW_SYNTH',
        (report, task['status'], task['result'], [req['role'] for req in requests]),
    )

    # 5. Completion wins the race: amending a job that is already done is refused (the route says 409).
    engine, requests = answers_in_order(['DONE_FIRST'])
    world = build_multi('r7-finish-first', engine)
    job_id = submit_job(world, 'Brief')
    run(world.runner.dispatch_once())
    with world.runner.accept_lock:
        revision = world.tasks.team_amend(job_id, 'muộn')
    finished = world.tasks.get_task(job_id)
    verify(
        'R7 hoàn tất thắng trước: sửa yêu cầu bị từ chối, việc giữ kết quả và bản 1',
        revision is None and finished['result'] == 'DONE_FIRST' and finished['team_rev'] == 1,
    )

    # 6. Cancelled at the apply door: the job is cancelled, has no result, the post becomes evidence.
    committed = []
    engine, requests = answers_in_order(['LATE_PLAN'], committed)
    world = build_multi('r7-cancel', engine)
    team = world.team_list[0]
    job_id = submit_job(world, 'Brief')
    run(interfere_at_apply(world.runner, ('plan',), lambda: world.runner.cancel_job(job_id)))
    task = world.tasks.get_task(job_id)
    post = agent_messages(world.chats, team)[0]
    verify(
        'R7 huỷ ở cửa áp dụng: việc huỷ, không chốt, tin thành bằng chứng late_cancelled, không ghi bài học',
        task['status'] == 'cancelled'
        and task['result'] != 'LATE_PLAN'
        and post['meta']['applied'] is False
        and post['meta']['status'] == 'late_cancelled'
        and committed == [],
        (task['status'], post['meta'], committed),
    )

    # 7. The member is removed at the apply door (direct @): nothing completes, blocked assignee_removed.
    committed = []
    engine, requests = answers_in_order(['LEFT_WORK'], committed)
    world = build_multi('r7-left', engine, members=2)
    team_id = world.team_list[0]['team_id']
    job_id = submit_job(world, 'Brief', mentions=['agent-0-1'])
    remove = under_accept_lock(
        world.runner, lambda: world.teams.remove_member(team_id, 'agent-0-1')
    )
    run(interfere_at_apply(world.runner, ('work',), remove))
    task = world.tasks.get_task(job_id)
    verify(
        'R7 bỏ thành viên ở cửa áp dụng: không chốt, chặn assignee_removed, không ghi bài học',
        task['status'] == 'team_blocked'
        and task['block_kind'] == 'assignee_removed'
        and committed == [],
        (task, committed),
    )

    # 8. The leader changes at the apply door (planning step): the old plan is dropped and the new
    #    leader coordinates.
    engine, requests = answers_in_order(['OLD_LEADER_PLAN', 'NEW_LEADER_PLAN'])
    world = build_multi('r7-leader', engine, members=2)
    team_id = world.team_list[0]['team_id']
    job_id = submit_job(world, 'Brief')
    swap = under_accept_lock(world.runner, lambda: world.teams.set_leader(team_id, 'agent-0-1'))
    run(interfere_at_apply(world.runner, ('plan',), swap))
    task = world.tasks.get_task(job_id)
    verify(
        'R7 đổi trưởng nhóm ở cửa áp dụng: kế hoạch cũ không chốt, trưởng nhóm mới chốt',
        task['status'] == 'done'
        and task['result'] == 'NEW_LEADER_PLAN'
        and requests[-1]['agent_key'] == 'agent-0-1',
        (task['status'], task['result']),
    )

    # 9. Compare-and-set in the store: finishing on an old revision is refused even without the runner's lock.
    world = build_multi('r7-cas', answers_in_order([])[0])
    team_id = world.team_list[0]['team_id']
    job_id = submit_job(world, 'Brief')
    world.tasks.claim_team_next(team_id, 'w')
    world.tasks.team_amend(job_id, 'bản 2')

    def finish_at(text, revision):
        try:
            return world.tasks.team_finish(job_id, text, expected_rev=revision)
        except TypeError as exc:
            return f'thiếu API: {exc}'

    stale = finish_at('OLD', 1)
    verify(
        'R7 CAS kho: team_finish(expected_rev=1) khi đã bản 2 không chốt',
        stale is None and world.tasks.get_task(job_id)['status'] == 'team_running',
        stale,
    )
    current = finish_at('NEW', 2)
    verify(
        'R7 CAS kho đối chứng: đúng bản thì chốt',
        current == 'team_running' and world.tasks.get_task(job_id)['result'] == 'NEW',
        current,
    )


def done_count(world):
    return sum(
        1
        for team in world.team_list
        for entry in world.tasks.team_history(team['team_id'])
        if entry['status'] == 'done'
    )


def pool_size(runner):
    return len(getattr(runner, '_pool', {}) or {})


def queue_one_job_per_team(world, parallel=2):
    world.runner.max_parallel_teams = parallel
    for team in world.team_list:
        world.runner.submit(team['team_id'], 'Một việc', as_job=True, client_msg_id='j')


async def shared_pool_case(concurrent):
    unblock = asyncio.Event()
    called_for = []

    async def held_engine(request):
        called_for.append(request['team_id'])
        await unblock.wait()
        return {'text': 'OK'}

    world = build_multi('r8-race' if concurrent else 'r8-seq', held_engine, count=4)
    runner = world.runner
    queue_one_job_per_team(world)
    if concurrent:
        both_inside = threading.Barrier(2)
        real_claim = runner._claim_batch

        def claim_together(*args):
            both_inside.wait(timeout=WAIT_S)
            return real_claim(*args)

        with patch.object(runner, '_claim_batch', side_effect=claim_together):
            dispatches = asyncio.gather(
                runner.dispatch_once(wait=False), runner.dispatch_once(wait=False)
            )
            await asyncio.wait_for(dispatches, 20)
    else:
        await runner.dispatch_once(wait=False)
        await runner.dispatch_once(wait=False)
    for _ in range(500):
        if len(called_for) >= len([job for job in runner._jobs.values() if not job.done()]):
            break
        await asyncio.sleep(0.01)
    # While the model runs, the pool lock must NOT be held across the engine call.
    pool_lock = getattr(runner, '_pool_lock', None)
    lock_free = pool_lock.acquire(blocking=False) if pool_lock is not None else None
    if lock_free:
        pool_lock.release()
    snapshot = {
        'jobs': len(runner._jobs),
        'running': len(world.tasks.team_running_tasks()),
        'calls': len(called_for),
        'pool_lock_free': lock_free,
    }
    unblock.set()
    await asyncio.wait_for(runner.wait_jobs(), 20)
    for _ in range(3):  # drain the remaining two jobs, at most two per round
        await asyncio.wait_for(runner.dispatch_once(), 20)
    snapshot['done'] = done_count(world) if hasattr(world.tasks, 'team_history') else None
    snapshot['pool_left'] = pool_size(runner)
    return snapshot


async def answer_ok(request):
    return {'text': 'OK'}


async def claim_error_case():
    world = build_multi('r8-error', answer_ok, count=3)
    runner = world.runner
    queue_one_job_per_team(world)
    real_start = runner.start_job_steps
    attempts = {'count': 0}

    def fails_on_second(task_id):
        attempts['count'] += 1
        if attempts['count'] == 2:
            raise sqlite3.OperationalError('database is locked')
        return real_start(task_id)

    error = None
    with patch.object(runner, 'start_job_steps', side_effect=fails_on_second):
        try:
            await runner.dispatch_once(wait=False)
        except sqlite3.OperationalError as exc:
            error = str(exc)
    state = {
        'err': error,
        'running': len(world.tasks.team_running_tasks()),
        'jobs': len(runner._jobs),
        'pool': pool_size(runner),
    }
    await runner.dispatch_once()
    state['after_running_done'] = done_count(world)
    return state


async def claim_cancel_case():
    world = build_multi('r8-cancel', answer_ok, count=2)
    runner = world.runner
    queue_one_job_per_team(world)
    claimed, proceed = threading.Event(), threading.Event()
    real_claim = world.tasks.claim_team_next

    def claim_and_pause(*args, **kwargs):
        result = real_claim(*args, **kwargs)
        claimed.set()
        proceed.wait(WAIT_S)
        return result

    with patch.object(world.tasks, 'claim_team_next', side_effect=claim_and_pause):
        dispatching = asyncio.ensure_future(runner.dispatch_once(wait=False))
        await asyncio.to_thread(claimed.wait, WAIT_S)
        dispatching.cancel()
        await asyncio.sleep(0)
        dispatching.cancel()
        proceed.set()
        try:
            await asyncio.wait_for(dispatching, 20)
            ending = 'finished'
        except asyncio.CancelledError:
            ending = 'cancelled'
    state = {
        'how': ending,
        'running': len(world.tasks.team_running_tasks()),
        'jobs': len(runner._jobs),
        'pool': pool_size(runner),
        'queued': sum(
            len(world.tasks.team_queue(t['team_id'])['waiting']) for t in world.team_list
        ),
    }
    await runner.dispatch_once()
    state['done'] = done_count(world)
    return state


def section_r8():
    raced = run(shared_pool_case(True))
    sequential = run(shared_pool_case(False))
    verify(
        'R8 hai dispatch đồng thời, bốn nhóm, trần 2: chỉ 2 việc chạy, 2 lời gọi engine',
        raced['calls'] == 2 and raced['running'] == 2 and raced['jobs'] == 2,
        raced,
    )
    verify(
        'R8 đối chứng tuần tự: 2 việc chạy',
        sequential['calls'] == 2 and sequential['running'] == 2,
        sequential,
    )
    verify('R8 khoá pool không bị giữ trong lúc model chạy', raced['pool_lock_free'] is True, raced)
    verify(
        'R8 sau khi xong: pool trả hết chỗ',
        raced['pool_left'] == 0 and sequential['pool_left'] == 0,
        (raced, sequential),
    )

    # An error midway through claiming: jobs claimed in that round go back to the queue, no slot
    # leaks, and the next round claims both.
    state = run(claim_error_case())
    verify(
        'R8 lỗi giữa lúc nhận việc: lỗi nổi lên, không việc nào kẹt team_running, không giữ chỗ',
        state['err'] and state['running'] == 0 and state['jobs'] == 0 and state['pool'] == 0,
        state,
    )
    verify(
        'R8 sau lỗi: lượt điều phối kế tiếp nhận đủ 2 việc và chạy xong',
        state['after_running_done'] == 2,
        state,
    )

    # Cancel the dispatch (twice) while a worker thread is claiming: the claimed job goes back to
    # the queue, no slot leaks and nothing is claimed twice.
    state = run(claim_cancel_case())
    verify(
        'R8 huỷ lặp khi đang nhận việc: việc về hàng chờ, không team_running mồ côi, không giữ chỗ',
        state['how'] == 'cancelled'
        and state['running'] == 0
        and state['jobs'] == 0
        and state['pool'] == 0
        and state['queued'] == 2,
        state,
    )
    verify(
        'R8 sau huỷ: điều phối kế tiếp chạy xong cả hai, mỗi việc một lần',
        state['done'] == 2,
        state,
    )


# Each group runs on its own: one that crashes (say, older code missing an API) becomes a FAIL for
# that group without hiding the others.
SECTIONS = (
    ('R1', section_r1),
    ('R2', section_r2),
    ('R3', section_r3),
    ('R4', section_r4),
    ('R5', section_r5),
    ('R7', section_r7),
    ('R8', section_r8),
)
for section_name, section in SECTIONS:
    try:
        section()
    except Exception as exc:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        verify(f'{section_name} chạy hết nhóm kiểm', False, f'{type(exc).__name__}: {exc}')

print(f"\n{'FAIL' if failures else 'PASS'} - test_team_t1_review: {len(failures)} lỗi")
raise SystemExit(1 if failures else 0)
