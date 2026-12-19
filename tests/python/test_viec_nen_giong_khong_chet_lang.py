"""Background jobs handed out by the voice brain must never die without a word.

    python tests/run.py viec_nen_giong

The bug: two jobs were handed out, Naota said "running in the background, the result will
show up on its own", and nothing ever showed up. Asked again, it still said "running",
because the job ledger never had the entries crossed off.

Root cause: `asyncio.create_task(_voice_bg_task(...))` was fired and forgotten. asyncio only
keeps a WEAK reference to a pending task (asyncio.all_tasks is a WeakSet), so the garbage
collector could swallow the task mid-run: no result, no error, not even `note_task_done`. The
repo already knew that trap from `_UPDATE_TASKS` and `_PUSH_TASKS`; the voice job path alone
had missed it.

Two smaller holes from the same round: `await push_to_chat(...)` sat OUTSIDE the try/finally,
so a cancelled job was fully silent, and there was no time limit, so a stuck main brain left
the task hanging forever.

The checks read the SOURCE (these branches live in a function nested inside the WebSocket
endpoint and cannot be called on their own), plus a real run of the job ledger to make sure
crossing a job off twice does not break it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import re
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-bgtask-'))

import voice_brain as vb  # noqa: E402

_fails = []


def check(name, cond, extra=None):
    if cond:
        print('ok   ' + name)
        return
    _fails.append(name)
    print('FAIL ' + name + ('' if extra is None else f'  [{extra}]'))


def found(pattern, text, flags=0):
    return re.search(pattern, text, flags) is not None


src = Path(ROOT, 'server', 'main.py').read_text(encoding='utf-8')

# --- 1. the background task is held by a strong reference ---
check(
    'CANARY: no fire-and-forget create_task left for _voice_bg_task',
    not found(r'^\s*asyncio\.create_task\(_voice_bg_task\(', src, re.M),
)
check(
    'the job task goes straight into the ledger that holds a reference (not left floating)',
    found(r'_nho_viec_nen_giong\(conv_sid, asyncio\.create_task\(_voice_bg_task\(', src),
)
check(
    '_VOICE_BG_TASKS is declared at module level, grouped BY SESSION (to cancel the right one)',
    found(r'^_VOICE_BG_TASKS: dict = \{\}', src, re.M),
)
check(
    'the ledger cleans itself when a task ends, no dead references kept',
    found(r'task\.add_done_callback\(forget\)', src),
)

# --- 2. every way out reports back to the chat ---
hit = re.search(r'async def _voice_bg_task\([\s\S]*?\n        async def _start_resumed_turn', src)
body = hit.group(0) if hit else ''
check('the body of _voice_bg_task is found', bool(body))
check(
    'there is a time limit, no silent endless hang',
    'asyncio.wait_for(' in body and 'timeout=VOICE_BG_TIMEOUT' in body,
)
check(
    'past the limit it says so in words, it does not go quiet',
    'asyncio.TimeoutError' in body and 'chưa xong nên em dừng lại' in body,
)
check(
    'a CANCELLED job still reports to the chat before re-raising',
    found(r'except asyncio\.CancelledError:[\s\S]{0,300}push_to_chat\([\s\S]{0,200}raise', body),
)
check(
    'an ordinary error still sends a readable line to chat (no exception class name)',
    'Chưa làm được việc này' in body and 'card_state["status"] = "failed"' in body,
)
check(
    'the ledger entry is crossed off in finally (every way out)',
    found(r'finally:\s*\n\s*voice_brain\.note_task_done\(conv_sid, request\)', body),
)
check('the time limit lives at module level, readable', found(r'^VOICE_BG_TIMEOUT = ', src, re.M))

# --- 3. the job ledger: crossing off twice does not break ---
# The CancelledError branch calls note_task_done, then finally calls it again. That must hold.
SID = 'phien-thu'
SUMMARY_JOB = 'tổng hợp việc hôm nay'
PROGRESS_JOB = 'kiểm tra tiến độ'
for job in (SUMMARY_JOB, PROGRESS_JOB):
    vb.note_task_start(SID, job)
check('two jobs enter the ledger', len(vb.pending_tasks(SID)) == 2)
check('jobs pending means a note line for the voice brain', bool(vb.pending_note(SID)))
for _ in range(2):  # the second call (the cancel path) must not break anything
    vb.note_task_done(SID, SUMMARY_JOB)
check('crossed off twice, exactly one job is left', len(vb.pending_tasks(SID)) == 1)
vb.note_task_done(SID, PROGRESS_JOB)
check(
    'no jobs left: the ledger is clean and nothing claims to be running',
    vb.pending_tasks(SID) == [] and vb.pending_note(SID) == '',
)

# --- 4. a voice background job is a REAL card on the Tasks page ---
# The ask: a hidden job should update the Tasks page as it runs, because it did not. Before,
# these jobs lived only in process memory: gone once finished, no trace left, and while they ran
# there was nowhere to see whether they were alive or dead.
import background_status as bs  # noqa: E402
from task_store import TaskStore  # noqa: E402

CHAT = 'web:abc'
empty = bs.active_view([], [], [], chat_id=CHAT)
check(
    'nothing yet: the strip is hidden', empty['level'] == 'idle' and empty.get('voice_count') == 0
)

# `voice_tasks` now ONLY counts jobs alive in the process and creates no entry of its own: each
# job is already a Kanban card, and another entry would count one job twice on the status strip.
voice_card = {
    'id': 't_v1',
    'title': SUMMARY_JOB,
    'status': 'running',
    'chat_id': CHAT,
    'created_by': 'voice',
}
alive = [{'request': SUMMARY_JOB, 'at': 1700000000.0}]
view = bs.active_view([voice_card], [], [], chat_id=CHAT, voice_tasks=alive)
check('one job = ONE entry, no double count', view['count'] == 1 and view['running_count'] == 1)
check(
    'voice background jobs can still be counted apart (for the check-in question)',
    view['voice_count'] == 1,
)
check('it belongs to THIS chat', view['mine_count'] == 1)
check(
    'has_pending_work sees it (no more false empty-promise warnings)',
    bs.has_pending_work(view) is True,
)

# --- 5. card lifecycle: created running, then closed, and the orchestrator must NOT rerun it ---
store = TaskStore(Path(os.environ['NAOTA_STATE_DIR']) / 'kanban-thu.sqlite3')
BRAIN_ROOT = '/brain/thu'


def voice_card_for(title):
    return store.enqueue(
        BRAIN_ROOT,
        title=title,
        intent=title,
        status='running',
        created_by='voice',
        chat_id=CHAT,
    )


first = voice_card_for(SUMMARY_JOB)
card = store.get_task(first)
check('the card is created RUNNING', card['status'] == 'running')
check(
    'the card says the voice handed it out and which chat it belongs to',
    card['created_by'] == 'voice' and card['chat_id'] == CHAT,
)
check(
    'the ORCHESTRATOR does NOT pick a running card up again (no double run)',
    store.next_candidate(BRAIN_ROOT) is None,
)
check(
    'reclaim_stale leaves it alone (the card never had a lease)',
    store.reclaim_stale(BRAIN_ROOT, set()) == 0 and store.get_task(first)['status'] == 'running',
)

# Done: the card closes with its result even though no worker ever held a lease on it.
store.complete(first, '', 'Hôm nay anh đã sửa ngắt lời và việc nền.')
card = store.get_task(first)
check(
    'a finished job moves the card to DONE and keeps the result',
    card['status'] == 'done' and 'ngắt lời' in (card['result'] or ''),
)

# Failed: BLOCKED, not done. A green card for a failed job would be a lie.
second = voice_card_for('việc sẽ hỏng')
store.block(second, '', 'voice_bg', 'quá hạn giờ')
card = store.get_task(second)
check(
    'a failed job moves the card to BLOCKED with the real reason',
    card['status'] == 'blocked' and 'quá hạn' in (card['block_reason'] or ''),
)
store.close()

# --- 6. main.py wires that same lifecycle ---
check(
    'the card is created as soon as the job arrives, status running, created_by=voice',
    found(
        r'tasks_feature\.store\.enqueue\([\s\S]{0,260}status=\"running\", created_by=\"voice\"', src
    ),
)
check(
    'every way out closes the card (done / error / timeout / cancelled)',
    len(re.findall(r'close_card\(', body)) >= 5,
)
check(
    'failure closes with block, only success uses complete',
    'tasks_feature.store.block(tid' in body and 'tasks_feature.store.complete(tid' in body,
)
check(
    "a restart cleans orphan cards, none stuck on 'running' forever",
    '_don_the_viec_giong_mo_coi' in src
    and 'server khởi động lại nên việc nền không còn chạy' in src,
)

# --- 7. "stop the background job" is an ORDER, not a new job ---
# A loop seen for real: told "tạm dừng cái việc tìm kiếm ngầm đi nhé", Naota agreed and then
# handed out ANOTHER background job reading "stop the running background job"; saying it again
# spawned one more. Root cause: the voice brain's rule said "anything needing action goes to the
# main brain", and stopping a job sounds exactly like an action.
STOP_ORDERS = [
    'tạm dừng cái việc tìm kiếm ngầm đi nhé',  # said for real
    'tắt việc tìm kiếm đang chạy',  # said for real
    'dừng việc nền',
    'huỷ tác vụ đang chạy',
    'thôi bỏ việc ngầm đi',
    'ngừng chạy nền',
    'stop the background task',
    'cancel background work',
]
NOT_ORDERS = [
    'dừng việc nhập liệu lại',  # "stop" + "job" but not a background job
    'việc nền chạy tới đâu rồi',  # asks for progress, does not say stop
    'cho anh xem việc nền',
    'dừng lại',
    'thôi',  # stops the SPEECH; voice-turn.js has its own rule for that
    'tìm giúp anh tin tức hôm nay',
    'tạo việc nền mới',
]
is_stop = vb.la_lenh_dung_viec
for phrase in STOP_ORDERS:
    check('taken as a stop order: ' + phrase, is_stop(phrase) is True)
for phrase in NOT_ORDERS:
    check('NOT mistaken for one: ' + phrase, is_stop(phrase) is False)
check('an empty line is not an order', is_stop('') is False and is_stop(None) is False)
check(
    'SYSTEM_PROMPT forbids handing out a job to stop a job',
    'KHÔNG giao việc mới' in vb.SYSTEM_PROMPT,
)

# The background ledger is per SESSION: cancel the session that is speaking, leave others alone.
ledger = re.search(r'def _nho_viec_nen_giong\([\s\S]*?\n    return cancelled\n', src)
check('the pair of per-session ledger functions can be lifted out', ledger is not None)
space = {'_VOICE_BG_TASKS': {}}
exec(compile(ledger.group(0) if ledger else '', '<reg>', 'exec'), space)
remember = space.get('_nho_viec_nen_giong')
cancel_session = space.get('huy_viec_nen_giong')


async def try_cancel():
    async def slow():
        await asyncio.sleep(30)

    mine = [asyncio.create_task(slow()) for _ in range(2)]
    other = asyncio.create_task(slow())
    for task in mine:
        remember('phien-A', task)
    remember('phien-B', other)
    await asyncio.sleep(0)
    count = cancel_session('phien-A')
    await asyncio.sleep(0.05)
    all_cancelled = all(task.cancelled() for task in mine)
    other_alive = not other.done()
    other.cancel()
    try:
        await other
    except asyncio.CancelledError:
        pass
    return count, all_cancelled, other_alive, dict(space['_VOICE_BG_TASKS'])


count, all_cancelled, other_alive, left = asyncio.run(try_cancel())
check('cancels exactly the jobs of the speaking session', count == 2, count)
check('both jobs of that session really are cancelled', all_cancelled is True)
check('a job of ANOTHER session is left alone', other_alive is True)
check(
    'a session with nothing left is removed from the ledger, no memory leak', 'phien-A' not in left
)

check(
    'net 1: stopped at the start of the turn, the model is not asked',
    found(
        r'if voice_brain\.la_lenh_dung_viec\(user_message\):[\s\S]{0,500}'
        r'huy_viec_nen_giong\(conv_sid\)',
        src,
    ),
)
check(
    'net 2: if the model still hands out a job to stop a job, that is stopped too',
    found(
        r'if voice_brain\.la_lenh_dung_viec\(ask\):[\s\S]{0,500}' r'huy_viec_nen_giong\(conv_sid\)',
        src,
    ),
)
check(
    'nothing running: it says so honestly, it does not pretend to have stopped anything',
    'Hiện không có việc nền nào đang chạy đâu.' in src,
)

print(('\n%d FAIL' % len(_fails)) if _fails else '\nTat ca OK')
raise SystemExit(1 if _fails else 0)
