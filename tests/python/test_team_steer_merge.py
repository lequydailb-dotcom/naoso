"""Team chat steering (18/11/2026): an owner message typed while a member is still busy reaches that
member at once instead of queueing behind the earlier one.

Run with `python tests/run.py team_steer_merge`.

The owner asked for this in the team chat: a message added on top should land in the member's
context right away, so the deputy can change course; and an approval question that has been
answered should stop ringing by itself. What is pinned here:

1. A newer owner message to a member stops that member's unanswered reply to the earlier message,
   and one turn answers both with the newest last. The stopped reply ends `done` with reason
   `merged`, never as an error with a Try again button.
2. A reply whose answer has already come back (sealed) is left alone: it posts, and the newer
   message is answered after it.
3. A member busy in a tool step of a job reads the owner's words at its next tool call
   (steer_inbox), the waiting reply says so, and the reply turn after the step only confirms.
4. In the team settings the deputy row stands out (dashboard).
5. An approval notice is filed under its own key; a Reply (Ask) on the card, or any decision that
   closes the request, marks that notice read.

Only scripted engines, no model is called.
"""

from _paths import ROOT, SERVER  # also puts server/ on sys.path; must precede tempfile
import asyncio
import json
import os
import tempfile
import types
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-steer-')
STATE = Path(os.environ['NAOTA_STATE_DIR'])

import sessions  # noqa: E402
import steer_inbox  # noqa: E402
import task_store  # noqa: E402
import team_store  # noqa: E402
import team_runner as TR  # noqa: E402

fails = []

# agent key -> (slug, display name); An is the deputy of every team built here.
TEAM_AGENTS = {'ag_an': ('an', 'An'), 'ag_binh': ('binh', 'Binh')}
NEW_WORDS = ('teams.leader_role', 'teams.reply.steered', 'teams.reply.merged')


def check(name, cond, extra=''):
    shown = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        fails.append(name)


class GatedEngine:
    """Records each request. An agent with gates queued waits on the next gate before answering."""

    def __init__(self):
        self.calls = []
        self.gates = {}  # agent_key -> asyncio.Event list, one per upcoming call

    def engine_for(self, team, agent_key, role):
        async def answer(req):
            self.calls.append(req)
            pending = self.gates.get(agent_key) or []
            if pending:
                await pending.pop(0).wait()
            text = f'{agent_key} answer {len(self.calls)}'
            return {'text': text, 'tokens_in': 1, 'tokens_out': 1}

        return 'fake', 'fake-model', answer


def build_team(name):
    """Fresh stores in their own folder, a runner on the gated engine, and one team (An leads)."""
    folder = STATE / name
    folder.mkdir()
    ss = sessions.SessionStore(db_path=folder / 'sessions.db')
    ts = task_store.TaskStore(folder / 'kanban.sqlite3')
    tm = team_store.TeamStore(folder / 'team.sqlite3')
    engine = GatedEngine()

    def agent_info(brain, key):
        slug, display = TEAM_AGENTS[key]
        return {'slug': slug, 'name': display, 'system': f'You are {display}.'}

    runner = TR.TeamRunner(
        teams=tm,
        tasks=ts,
        sessions=ss,
        engine_for=engine.engine_for,
        agent_info=agent_info,
        publish=lambda ev: None,
        notify=lambda team_id, text: None,
    )
    team_id = team_store.new_team_id()
    session_id = ss.create_session(brain='B', channel=f'team:{team_id}', title=name)
    tm.create_team('B', name, '', session_id, team_id=team_id)
    for key, (slug, _display) in TEAM_AGENTS.items():
        tm.add_member(team_id, key, slug)
    tm.set_leader(team_id, 'ag_an')
    return types.SimpleNamespace(ss=ss, tm=tm, engine=engine, runner=runner, team=tm.get(team_id))


def agent_messages(ss, team):
    page = ss.get_team_messages_page(team['session_id'], limit=200)['messages']
    return [m for m in page if m.get('author_kind') == 'agent']


async def wait_for_condition(condition, attempts=400):
    for _ in range(attempts):
        if condition():
            return True
        await asyncio.sleep(0.01)
    return False


def merge_section():
    """1. The newer message stops the earlier reply; one turn answers both."""
    env = build_team('merge')
    runner, tm, engine = env.runner, env.tm, env.engine
    tid = env.team['team_id']

    async def two_messages_in_a_row():
        still_writing = asyncio.Event()
        engine.gates['ag_an'] = [still_writing]  # the first answer hangs, the model is mid-reply
        first = runner.submit(
            tid, 'Text on the images should be short and in English', client_msg_id='m1'
        )
        check('a fresh owner message may fold earlier ones', first.get('merge') is True, first)
        first_run = asyncio.ensure_future(runner.run_message(first))
        await wait_for_condition(lambda: len(engine.calls) == 1)
        second = runner.submit(tid, 'It is an international project', client_msg_id='m2')
        second_run = asyncio.ensure_future(runner.run_message(second))
        await asyncio.gather(first_run, second_run)
        return first, second

    first, second = asyncio.run(two_messages_in_a_row())
    stopped = tm.reply(tid, first['message_id'], 'ag_an')
    answered = tm.reply(tid, second['message_id'], 'ag_an')
    check(
        '1 the earlier reply ends done, reason merged, pointing at the newer message',
        stopped['status'] == 'done'
        and stopped['reason'] == 'merged'
        and stopped['detail'] == str(second['message_id']),
        stopped,
    )
    check(
        '1 the newer reply is answered',
        answered['status'] == 'done' and answered['result_msg_id'],
        answered,
    )
    check(
        '1 two model calls: the stopped one and the one that answers',
        len(engine.calls) == 2,
        len(engine.calls),
    )
    prompt = engine.calls[-1]['prompt']
    check(
        '1 the answering turn reads both messages, oldest first',
        'Text on the images should be short' in prompt
        and 'international project' in prompt
        and prompt.index('Text on the images') < prompt.index('international project'),
        prompt[-600:],
    )
    check('1 the answering turn is told the last message wins', 'LAST one is the newest' in prompt)
    posted = agent_messages(env.ss, env.team)
    check(
        '1 exactly one answer posted, as a reply to the newer message',
        len(posted) == 1 and posted[0]['reply_to'] == second['message_id'],
        [(m['id'], m['reply_to']) for m in posted],
    )
    turn_statuses = [t['status'] for t in tm.turns(tid)]
    check('1 the stopped turn is not counted as ok', turn_statuses.count('ok') == 1, turn_statuses)

    # Try again on an old message must never pull newer ones in, so it carries no `merge` flag.
    retried = runner.retry_reply(tid, first['message_id'], 'ag_an') or {}
    check('retry submitted carries no merge flag', 'merge' not in retried)


def sealed_section():
    """2. An answer that has already come back is posted, not thrown away."""
    env = build_team('sealed')
    runner, tm, engine = env.runner, env.tm, env.engine
    tid = env.team['team_id']

    async def answer_already_in():
        first = runner.submit(tid, 'First question', client_msg_id='s1')
        # The engine has answered (on_result sealed the turn) but posting is slow, and a newer
        # message shows up in that gap.
        holding = {}
        accept = runner._accept
        let_post = asyncio.Event()
        plain_io = runner._io

        async def io_that_holds_accept(fn, *args, **kw):
            if fn == accept and not holding:
                holding['held'] = True
                await let_post.wait()
            return await plain_io(fn, *args, **kw)

        runner._io = io_that_holds_accept
        first_run = asyncio.ensure_future(runner.run_message(first))
        await wait_for_condition(lambda: holding.get('held'))
        second = runner.submit(tid, 'Second question', client_msg_id='s2')
        second_run = asyncio.ensure_future(runner.run_message(second))
        await asyncio.sleep(0.05)
        let_post.set()
        await asyncio.gather(first_run, second_run)
        return first, second

    first, second = asyncio.run(answer_already_in())
    first_row = tm.reply(tid, first['message_id'], 'ag_an')
    check(
        '2 the sealed answer is posted (not merged)',
        first_row['status'] == 'done' and first_row['reason'] != 'merged',
        first_row,
    )
    check(
        '2 the newer message gets its own answer',
        len(agent_messages(env.ss, env.team)) == 2
        and tm.reply(tid, second['message_id'], 'ag_an')['status'] == 'done',
    )
    newest_prompt = engine.calls[-1]['prompt']
    check(
        '2 the newer turn only carries its own message',
        'First question' not in newest_prompt.split('The team owner just wrote')[-1],
        newest_prompt[-400:],
    )


def steer_section():
    """3. A running tool step reads the owner's message."""
    env = build_team('steer')
    runner, tm = env.runner, env.tm
    tid = env.team['team_id']
    words = 'Use English text on every image'
    tag = 'team-abc-turn1'

    async def message_during_step():
        step_req = {}
        with runner._steer_open(tid, 'ag_an', step_req):
            check(
                '3 the step gets its inbox key',
                step_req.get('steer_sid') == runner.steer_sid(tid, 'ag_an'),
            )
            steer_inbox.INBOX.attach_tag(step_req['steer_sid'], tag)
            check(
                '3 the Claude Code hook finds the step by its tag', steer_inbox.INBOX.has_tag(tag)
            )
            sent = runner.submit(tid, words, client_msg_id='t1')
            # While the step runs, the reply is queued and claimed: it is waiting on the member.
            attempt = tm.claim_reply(tid, sent['message_id'], 'ag_an')
            check(
                '3 the message is handed to the running step',
                runner._steer_into_step(tid, 'ag_an', sent['message_id'], words),
            )
            note = steer_inbox.INBOX.take_note_for_tag(tag)
            check("3 the step reads the owner's own words", words in note, note)
            await asyncio.sleep(0.05)
            await runner.wait_background()
            row = tm.reply(tid, sent['message_id'], 'ag_an')
            check(
                '3 the waiting reply says it was read mid-way',
                row['status'] == 'running' and row['reason'] == 'steered',
                row,
            )
            body = runner._reply_body(
                tid, 'ag_an', sent['message_id'], [(sent['message_id'], 'Use English text')]
            )
            check('3 the reply after the step only confirms', 'You already read' in body, body)
            tm.settle_reply(tid, sent['message_id'], 'ag_an', 'done', attempt=attempt)
        check(
            '3 the inbox closes with the step',
            not steer_inbox.INBOX.running(step_req['steer_sid'])
            and not steer_inbox.INBOX.has_tag(tag),
        )
        check(
            '3 no step running: nothing is handed over',
            not runner._steer_into_step(tid, 'ag_an', 999, 'x'),
        )

    asyncio.run(message_during_step())

    import claude_sdk_engine  # noqa: F401

    # The Claude engine file is held to its native form (test_plan_limits CANARY), so the team step
    # turns the steer hook on per engine in main._team_engine_for, and the hook reads by tag.
    main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
    claude_source = (SERVER / 'claude_sdk_engine.py').read_text(encoding='utf-8')
    check(
        '3 the team step switches the Claude steer hook on for its own engine only',
        'engine._steer_on = lambda _t=tag: steer_inbox.INBOX.has_tag(_t)' in main_source,
    )
    check(
        '3 the Claude steer hook reads the turn by its tag',
        'take_note_for_tag(self.tag)' in claude_source,
    )
    token = steer_inbox.INBOX.open('team:x:y')
    steer_inbox.INBOX.attach_tag('team:x:y', 'team-zzz-turn9')
    steer_inbox.INBOX.put('team:x:y', 'change the plan')
    check(
        '3 a note put for the step is read by the engine tag',
        'change the plan' in steer_inbox.INBOX.take_note_for_tag('team-zzz-turn9'),
    )
    steer_inbox.INBOX.close('team:x:y', token=token)
    check('3 closing the step forgets its tag', not steer_inbox.INBOX.has_tag('team-zzz-turn9'))


def dashboard_text(*parts):
    return (ROOT / 'dashboard' / Path(*parts)).read_text(encoding='utf-8')


def dashboard_section():
    """4. The deputy stands out, and the new reply states have words in both languages."""
    script = dashboard_text('teams.js')
    styles = dashboard_text('console.css')
    vi = json.loads(dashboard_text('i18n', 'vi.json'))
    en = json.loads(dashboard_text('i18n', 'en.json'))
    check(
        '4 the deputy row has its own class and badge',
        'tm-mrow-lead' in script
        and 'tm-lead-badge' in script
        and '.tm-mrow-lead' in styles
        and '.tm-lead-badge' in styles,
    )
    check(
        '4 the deputy is listed first among members',
        'other.agent_key === teamObj.leader_key' in script,
    )
    for key in NEW_WORDS:
        check(f'4 i18n {key} in vi and en', bool(vi.get(key)) and bool(en.get(key)))
    check(
        '4 merged replies keep one quiet line',
        "it.reason === 'merged'" in script and '.tm-reply-merged' in styles,
    )
    long_dashes = ('\u2014', '\u2013')
    check(
        'no em dash in the new words',
        not any(
            dash in str(catalog.get(key, ''))
            for catalog in (vi, en)
            for key in NEW_WORDS
            for dash in long_dashes
        ),
    )
    return script


def approval_section(script):
    """5. An answered approval request stops ringing."""
    env = build_team('approval')
    runner, team = env.runner, env.team
    sent, cleared = [], []
    runner._notify_fn = lambda team_id, text, ref='': sent.append((team_id, text, ref))
    runner.notice_done = cleared.append
    request = runner.approvals.create(
        team_id=team['team_id'],
        task_id='job1',
        step_id='st1',
        team_rev=1,
        requested_by='ag_an',
        kind='question',
        title='Swap 3 product photos',
        action='Replace the photos',
    )
    approval_id = request['approval_id']
    runner._approval_card(team, 'job1', 'st1', None, request)
    ref = TR.TeamRunner.approval_ref(approval_id)
    check('5 the approval notice is filed under its own key', sent and sent[-1][2] == ref, sent)
    check(
        '5 a Reply (Ask) on the card clears its notice',
        runner.approval_answered(team['team_id'], approval_id) and cleared == [ref],
        cleared,
    )
    check(
        '5 a card of another team is not touched',
        not runner.approval_answered('tm_other', approval_id),
    )
    cleared.clear()
    runner._refresh_card(team, runner.approvals.get(approval_id))
    check('5 a pending card that is redrawn keeps its notice', cleared == [], cleared)
    runner.approvals.close_task('job1', 'cancelled', 'job ended', ('pending',))
    runner._refresh_card(team, runner.approvals.get(approval_id))
    check('5 a closed request clears its notice', cleared == [ref], cleared)
    # Hosts whose notify takes no `ref` (older code, other tests) still receive the notice.
    delivered = []
    runner._notify_fn = lambda team_id, text: delivered.append(text)
    runner._notify(team['team_id'], 'hello', ref='x')
    check('5 a notify without ref still delivers', delivered == ['hello'], delivered)

    import inbox

    this_one = inbox.add('Team asks for approval: A', dedup=ref)
    other_one = inbox.add('Team asks for approval: B', dedup='team-approval:other')
    check(
        "5 the bell marks only that request's notice read",
        inbox.read_by_dedup(ref) == 1
        and inbox.lay(this_one['id']).get('read')
        and not inbox.lay(other_one['id']).get('read'),
    )
    check('5 an empty key clears nothing', inbox.read_by_dedup('') == 0)
    check('5 the dashboard sends the card id with a Reply', 'approval_id: data.ap' in script)
    main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
    check(
        "5 the host wires notify(ref) to the bell's dedup and clears it",
        'dedup=str(ref or "")' in main_source and 'notice_done=_team_notice_done' in main_source,
    )


merge_section()
sealed_section()
steer_section()
approval_section(dashboard_section())

print(f"\n{'FAIL' if fails else 'OK'}: {len(fails)} failed")
raise SystemExit(1 if fails else 0)
