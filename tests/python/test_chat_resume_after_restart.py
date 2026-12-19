"""When a restart interrupts a chat turn, that turn answers again on its own (owner, 16/11/2026).

    python tests/python/test_chat_resume_after_restart.py      (offline: a scripted Claude engine behind the real WebSocket)

Owner: "Những việc nào đang dang dở kể cả ở cộng sự, ở chat hay team và
workflow, khởi động lại server sau khi update cũng phải khởi động lại tất cả các
tiến trình". Previously, a question that was mid-answer when the server went down
just sat in the chat, unanswered and unexplained. The running turn is now written
to disk (turn_ledger.py), and the first page to connect after the restart runs it
again. Two cases are not rerun: the turn already acted on the outside world, or
restarts have interrupted the same question too often. In both, the chat stores a
single line explaining why.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-chat-resume-')
os.environ['BRAINS_DIR'] = tempfile.mkdtemp(prefix='naota-chat-resume-brains-')
os.environ.pop('NAOTA_RESUME_AFTER_RESTART', None)

import turn_ledger as TL  # noqa: E402
from chat_runtime import ChatRuntime  # noqa: E402

fails = []


def check(name, cond, extra='') -> None:
    note = ('  [' + str(extra)[:500] + ']') if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        fails.append(name)


def from_dead_process(session_id=None) -> None:
    """Stamp ledger rows as if a process that no longer exists had written them."""
    db = TL._conn()
    if session_id:
        db.execute("UPDATE turns SET boot='gone' WHERE session_id=?", (session_id,))
    else:
        db.execute("UPDATE turns SET boot='gone'")
    db.commit()


def ledger_rows_of(session_id):
    return [row for row in TL.rows() if row['session_id'] == session_id]


# Part 1: the ledger on its own.
TL.configure(Path(tempfile.mkdtemp(prefix='naota-turn-ledger-')) / 'turns.sqlite3')
TL.begin('s1', 11, 'Câu hỏi 1', 'câu 1', 'brain')
TL.begin('s2', 21, 'Câu hỏi 2', None, 'brain')
stored_turns = [
    (row['session_id'], row['user_mid'], row['user_message'], row['user_text']) for row in TL.rows()
]
check(
    'a running turn is on disk with the exact text it was given',
    stored_turns == [('s1', 11, 'Câu hỏi 1', 'câu 1'), ('s2', 21, 'Câu hỏi 2', None)],
    TL.rows(),
)
check('turns of this process are not cut turns', TL.take_cut() == [])
TL.end('s2')
check('a turn that ended leaves nothing', [row['session_id'] for row in TL.rows()] == ['s1'])
TL.mark_acted('s1')
TL.mark_acted('nobody')
check(
    'a turn that acted outside is marked; a session with no turn is ignored',
    [row['acted'] for row in TL.rows()] == [1],
)

from_dead_process()
cut = TL.take_cut()
expected_cut_fields = {
    'session_id': 's1',
    'user_mid': 11,
    'acted': 1,
    'resumes': 0,
    'brain': 'brain',
}
check(
    'after a restart the row is a cut turn, handed out with what it needs',
    len(cut) == 1 and all(cut[0][key] == value for key, value in expected_cut_fields.items()),
    cut,
)
check('it is handed out once: a second page gets nothing', TL.take_cut() == [])

TL.begin('s1', 11, 'Câu hỏi 1', 'câu 1', 'brain')
check(
    'the same question running again keeps its count of cuts and starts clean of the outside mark',
    [(row['resumes'], row['acted']) for row in TL.rows()] == [(1, 0)],
    TL.rows(),
)
from_dead_process()
check('a second cut reports one earlier resume', [row['resumes'] for row in TL.take_cut()] == [1])

TL.begin('s1', 12, 'Câu khác', None, 'brain')
check(
    'a new question of the same chat starts from zero',
    [(row['user_mid'], row['resumes']) for row in TL.rows()] == [(12, 0)],
    TL.rows(),
)

# A cancel that happens because the server is shutting down must not erase the
# row: the next process needs it to resume.
TL.closing = True
TL.end('s1')
check(
    'during shutdown a cancelled turn keeps its row for the next process',
    [row['session_id'] for row in TL.rows()] == ['s1'],
)
TL.closing = False

too_long_ago = time.time() - TL.MAX_AGE_S - 60
TL._conn().execute("UPDATE turns SET boot='gone', started_at=?", (too_long_ago,))
TL._conn().commit()
check(
    'a cut turn too old to answer is dropped, not handed out',
    TL.take_cut() == [] and TL.rows() == [],
    TL.rows(),
)

TL.begin('s3', 0, 'tiếp tục việc nền', None, 'brain')
TL.drop('s3')
check('drop forgets a row', TL.rows() == [])

os.environ['NAOTA_RESUME_AFTER_RESTART'] = '0'
check('the switch reads NAOTA_RESUME_AFTER_RESTART', TL.resume_on() is False)
os.environ.pop('NAOTA_RESUME_AFTER_RESTART', None)
check('and is on by default', TL.resume_on() is True)


# Part 2: ChatRuntime tells its host when a job starts and when it is over.
async def returns_at_once():
    return 1


async def runs_briefly() -> None:
    await asyncio.sleep(0.2)


finished_sessions = []


async def replace_a_running_job():
    """Returns what had finished while the newer job of chat 'b' was still going."""
    runtime = ChatRuntime()
    runtime.on_finish = finished_sessions.append

    runtime.register_job('a', asyncio.create_task(returns_at_once()), 'tag-a')
    await asyncio.sleep(0.05)
    older = asyncio.create_task(runs_briefly())
    runtime.register_job('b', older, 'tag-b-old')
    # A newer turn of chat 'b' arrives while the older one is still running.
    newer = asyncio.create_task(runs_briefly())
    runtime.register_job('b', newer, 'tag-b-new')
    older.cancel()
    await asyncio.sleep(0.05)
    finished_before_newer_ends = list(finished_sessions)
    await newer
    await asyncio.sleep(0.05)
    return finished_before_newer_ends


finished_mid_way = asyncio.run(replace_a_running_job())

started_turns = []


async def register_with_and_without_turn() -> None:
    runtime = ChatRuntime()
    runtime.on_start = lambda sid, turn: started_turns.append((sid, turn['user_mid']))
    runtime.register_job(
        'with-turn', asyncio.create_task(returns_at_once()), 't1', turn={'user_mid': 7}
    )
    runtime.register_job('no-turn', asyncio.create_task(returns_at_once()), 't2')
    await asyncio.sleep(0.05)


asyncio.run(register_with_and_without_turn())
check(
    'a job registered with its question reports it; a job without one (follow-up, voice lane) does not',
    started_turns == [('with-turn', 7)],
    started_turns,
)
check('a finished job reports its session', finished_mid_way == ['a'], finished_mid_way)
check(
    "an old job ending under a newer one of the same chat does not close the newer turn's row",
    finished_sessions == ['a', 'b'],
    finished_sessions,
)

# Part 3: the whole path over the real WebSocket.
import main  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

TL.configure(Path(os.environ['NAOTA_STATE_DIR']) / 'turn_ledger.sqlite3')
main.cfgmod.gate_active = lambda: False
client = TestClient(main.app, base_url='http://127.0.0.1')
store = main.get_store()
engine_prompts = []
queued_turns = {'turns': []}
LOCAL_HEADERS = {'host': '127.0.0.1:7777', 'origin': 'http://127.0.0.1:7777'}


class ScriptedClaude:
    """Stands in for the Claude engine: records each prompt and replays a queued turn."""

    def __init__(self, **kw) -> None:
        self.system_prompt = kw.get('system_prompt')
        self.model = None
        self.session_id = None
        self.effort = None
        self.mcp_config = None

    def reset_session(self) -> None:
        self.session_id = None

    def __getattr__(self, name) -> None:
        return

    async def query(self, prompt):
        engine_prompts.append(prompt if isinstance(prompt, str) else str(prompt))
        events = queued_turns['turns'].pop(0) if queued_turns['turns'] else []
        for event in events:
            yield dict(event)


main.claude_engine = lambda **kw: ScriptedClaude(**kw)
main._apply_mcp = lambda *a, **k: None


def final(text):
    return {
        'type': 'final',
        'content': text,
        'session_id': 'cs-1',
        'tokens_in': 5,
        'tokens_out': 1,
        'cost_usd': 0,
    }


def answer_turn(text):
    return [{'type': 'text', 'content': text}, final(text)]


def open_page(wait_done=True, seconds=20):
    """Connect like a freshly loaded page and collect frames until the turn ends or the pong."""
    stop_on = 'turn_done' if wait_done else 'pong'
    frames = []
    with client.websocket_connect('/ws', headers=LOCAL_HEADERS) as sock:
        sock.send_text(json.dumps({'action': 'ping'}))
        began = time.time()
        while time.time() - began < seconds:
            frame = json.loads(sock.receive_text())
            frames.append(frame)
            if frame.get('type') == stop_on:
                break
    return frames


def plant_cut_turn(text, acted=0, resumes=0, answered=False):
    """A chat whose last question was interrupted by a restart in an earlier process."""
    session_id = store.create_session(brain='brain', channel='web')
    question_mid = store.append_message(session_id, 'user', text)
    if answered:
        store.append_message(session_id, 'assistant', 'Đã trả lời rồi.')
    TL.begin(session_id, question_mid, text, text, 'brain')
    TL._conn().execute(
        "UPDATE turns SET boot='gone', acted=?, resumes=? WHERE session_id=?",
        (acted, resumes, session_id),
    )
    TL._conn().commit()
    return session_id


def last_message(session_id):
    return (store.get_messages(session_id) or [{}])[-1]


# A normal turn that runs to the end clears its own row.
sid = store.create_session(brain='brain', channel='web')
queued_turns['turns'] = [answer_turn('Chào anh.')]
with client.websocket_connect('/ws', headers=LOCAL_HEADERS) as sock:
    sock.send_text(json.dumps({'message': 'chào', 'brain': 'brain', 'session_id': sid}))
    began = time.time()
    while time.time() - began < 20:
        if json.loads(sock.receive_text()).get('type') == 'turn_done':
            break
time.sleep(0.3)
check(
    'a turn that ran to its end is not in the ledger any more',
    not ledger_rows_of(sid),
    TL.rows(),
)

# An interrupted question is answered when the next page connects.
engine_prompts.clear()
sid = plant_cut_turn('Tóm tắt doanh thu tuần này')
queued_turns['turns'] = [answer_turn('Tuần này 12 triệu.')]
frames = open_page()
check(
    'the cut question reaches the engine again without anyone typing',
    any('Tóm tắt doanh thu tuần này' in prompt for prompt in engine_prompts),
    engine_prompts,
)
system_frames = [frame for frame in frames if frame.get('type') == 'system']
check(
    'the page is told what is happening',
    any(
        frame.get('session_id') == sid and 'khởi động lại' in str(frame.get('content'))
        for frame in system_frames
    ),
    system_frames,
)
history = store.get_messages(sid)
check(
    'the answer is stored right under the question, which is not stored twice',
    [(msg['role'], msg['content']) for msg in history[:2]]
    == [('user', 'Tóm tắt doanh thu tuần này'), ('assistant', 'Tuần này 12 triệu.')]
    and sum(1 for msg in history if msg['role'] == 'user') == 1,
    history,
)
time.sleep(0.3)
check('and its row is closed', not ledger_rows_of(sid), TL.rows())

# Cases that must not run again.
engine_prompts.clear()
sid = plant_cut_turn('Gửi báo giá cho khách A', acted=1)
frames = open_page(wait_done=False)
check(
    'a turn that already did something outside does NOT run again',
    engine_prompts == [],
    engine_prompts,
)
check(
    'the chat keeps one line saying why, and the row is gone',
    last_message(sid).get('role') == 'assistant'
    and 'ra ngoài' in last_message(sid).get('content', '')
    and not ledger_rows_of(sid),
    last_message(sid),
)

engine_prompts.clear()
sid = plant_cut_turn('Câu làm máy chủ chết', resumes=TL.MAX_RESUMES)
open_page(wait_done=False)
check(
    'a question restarts keep cutting stops being run again, with the reason stored',
    engine_prompts == [] and 'nhiều lần' in last_message(sid).get('content', ''),
    last_message(sid),
)

engine_prompts.clear()
sid = plant_cut_turn('Câu đã có trả lời', answered=True)
open_page(wait_done=False)
check(
    'a question that is no longer the last message is left alone',
    engine_prompts == []
    and last_message(sid).get('content') == 'Đã trả lời rồi.'
    and not ledger_rows_of(sid),
    last_message(sid),
)

engine_prompts.clear()
sid = plant_cut_turn('Câu khi tắt tự chạy lại')
os.environ['NAOTA_RESUME_AFTER_RESTART'] = '0'
try:
    open_page(wait_done=False)
finally:
    os.environ.pop('NAOTA_RESUME_AFTER_RESTART', None)
check(
    'NAOTA_RESUME_AFTER_RESTART=0: nothing runs again, as before',
    engine_prompts == [] and last_message(sid).get('role') == 'user',
    last_message(sid),
)

# Part 4: how the pieces are wired in the source.
hub_src = (SERVER / 'mcp_hub.py').read_text(encoding='utf-8')
main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
mark_at = hub_src.index('turn_ledger.mark_acted(')
check(
    'the hub marks a chat turn before any call that is not a read',
    mark_at < hub_src.index('outcome = await once_ledger.run(')
    and "if cls == 'read':" in hub_src[mark_at - 400 : mark_at],
)
import mcp_hub  # noqa: E402
import once_ledger  # noqa: E402
import turn_context  # noqa: E402

images_sent = []


async def send_image(args):
    images_sent.append(dict(args))
    return 'đã gửi'


async def call_twice_in(context, call, args):
    token = turn_context.bind(context)
    try:
        return await call(args), await call(args)
    finally:
        turn_context.reset(token)


async def plugin_calls():
    call = mcp_hub._outside_plugin_call('zalo_send_image', send_image)
    TL.begin('chat-plugin', 5, 'gửi ảnh', None, 'brain')
    chat_context = turn_context.make(
        'dashboard', chat_id='chat-plugin', la_chu=True, session_id='chat-plugin'
    )
    chat_results = await call_twice_in(chat_context, call, {'threadId': '1', 'path': 'a.png'})
    team_context = turn_context.make('team', chat_id='tm', job='team:t1:abc')
    team_results = await call_twice_in(team_context, call, {'threadId': '2', 'path': 'b.png'})
    return chat_results, team_results


(chat_first, chat_again), (team_first, team_again) = asyncio.run(plugin_calls())
check(
    'a chat turn that calls an outside plugin tool is marked, and the call itself goes straight through each time',
    [row['acted'] for row in ledger_rows_of('chat-plugin')] == [1]
    and chat_first == chat_again == 'đã gửi'
    and [sent['threadId'] for sent in images_sent[:2]] == ['1', '1'],
    (TL.rows(), images_sent),
)
check(
    'a team step records it once: the step running again gets the old result instead of sending twice',
    team_first == 'đã gửi'
    and team_again.startswith(once_ledger.DONE_NOTE)
    and [sent['threadId'] for sent in images_sent] == ['1', '1', '2'],
    (team_again, images_sent),
)
TL.drop('chat-plugin')
check(
    'the hub wraps only plugin tools whose strongest level is full',
    "if entry.get('call') and entry.get('effect') == 'danger':" in hub_src
    and "entry['call'] = _outside_plugin_call(name, entry['call'])" in hub_src,
)


def main_slice(start_marker, end_marker):
    return main_src[main_src.index(start_marker) : main_src.index(end_marker)]


ledger_hooks = [
    'turn=ledger_row)',
    '_CHAT_RUNTIME.on_start = _ledger_begin',
    'def _ledger_begin(sid, turn):\n    turn_ledger.begin(',
    'turn_ledger.begin(sid, int(row["user_mid"]), row["user_message"], row["user_text"], row["brain"])',
    '_CHAT_RUNTIME.on_finish = turn_ledger.end',
    'turn_ledger.closing = True',
]
check(
    'a question and its rerun write their row where the turn is created, the runtime closes it, shutdown keeps it',
    all(hook in main_src for hook in ledger_hooks),
)
# These three are exercised by other tests on their own with stubs, so they must
# not depend on the ledger directly.
ledger_free_parts = [
    main_slice('        async def run_turn(', '        async def run_workflow_turn('),
    main_slice('        async def _start_resumed_turn(', '        async def _resume_cut_turns('),
    main_slice('            raw = await _real_ws.receive_text()', '@app.websocket("/ws/terminal")'),
]
check(
    'run_turn, _start_resumed_turn and the receive loop do not name the ledger (other tests run them on their own, with stubs)',
    all('turn_ledger' not in part for part in ledger_free_parts),
)
check('no em dash in this file', chr(0x2014) not in open(__file__, encoding='utf-8').read())

if fails:
    print(f'\nFAILED {len(fails)}: ' + '; '.join(fails))
    raise SystemExit(1)
print('\nALL OK')
