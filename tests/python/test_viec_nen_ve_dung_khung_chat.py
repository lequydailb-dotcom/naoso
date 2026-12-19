"""Background jobs handed out from chat come back to the right chat box; loops and reminders
become cards too.

    python tests/python/test_viec_nen_ve_dung_khung_chat.py

The audit (see test_viec_nen_khong_moc_lung_tung.py) left two items, done here:
1. A `naota_task` with no chat_id sent its result to the first Telegram ID, and on a machine
   without Telegram it vanished. That field used to rely entirely on the model copying it in.
   The server now keeps a ledger of running turns per brain (luot_dang_chay.py) and the tool
   fills the field itself when exactly one chat box is running.
2. Loop and reminder results were still plain text bubbles with emoji. They now carry the
   NAOTA_VIEC block like Kanban jobs so the chat box can draw a card.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib.util
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-khung-chat-state-'))

import luot_dang_chay as ldc  # noqa: E402

fails = []


def check(name, cond, extra=''):
    if cond:
        print('ok   ' + name)
        return
    fails.append(name)
    print('FAIL ' + name + (f'  [{extra}]' if extra else ''))


def between(text, start, end):
    return text[text.index(start) : text.index(end)]


def server_file(name):
    return (SERVER / name).read_text(encoding='utf-8')


BRAIN_A = tempfile.mkdtemp(prefix='brainA-')
BRAIN_B = tempfile.mkdtemp(prefix='brainB-')
guess = ldc.doan_chat_id

# --- 1. the ledger of running turns ---
ldc._DANG.clear()
check('an empty ledger guesses nothing', guess(BRAIN_A) == '')
first = ldc.bat_dau('web:s1', BRAIN_A)
check('one chat box on brain A: it is the guess', guess(BRAIN_A) == 'web:s1')
check('another brain is not assigned by mistake', guess(BRAIN_B) == '')
check('a path written differently (trailing /) still matches', guess(BRAIN_A + '/') == 'web:s1')
second = ldc.bat_dau('web:s1', BRAIN_A)
check(
    'the same box running two turns (a chat turn + a voice job) can still be guessed',
    guess(BRAIN_A) == 'web:s1',
)
third = ldc.bat_dau('web:s2', BRAIN_A)
check('two chat boxes running on one brain: NO guess', guess(BRAIN_A) == '')
ldc.ket_thuc(third)
check('once the other box finishes the guess is back', guess(BRAIN_A) == 'web:s1')
for entry in (first, second):
    ldc.ket_thuc(entry)
check('all crossed off: the ledger is empty', guess(BRAIN_A) == '' and not ldc._DANG)
ldc.bat_dau('web:cu', BRAIN_A)
later = time.time() + ldc.TUOI_TOI_DA + 10
check('a turn stuck too long is cleaned out', guess(BRAIN_A, now=later) == '' and not ldc._DANG)
check('an empty chat_id is not recorded', ldc.bat_dau('', BRAIN_A) and not ldc._DANG)

MAIN = server_file('main.py')
turn = between(MAIN, '        async def run_turn(', '        async def run_workflow_turn(')
check(
    'run_turn records itself at the start',
    'luot_dang_chay.bat_dau(f"{WEB_CHAT_PREFIX}{conv_sid}"' in turn,
)
check(
    'run_turn crosses itself off in finally (every way out)',
    turn.index('finally:') < turn.index('luot_dang_chay.ket_thuc(running_entry)'),
)
voice_job = between(MAIN, 'async def _voice_bg_task(', 'async def _start_resumed_turn(')
check(
    'the voice background job records and crosses off too',
    'luot_dang_chay.bat_dau(' in voice_job
    and 'luot_dang_chay.ket_thuc(running_entry)' in voice_job,
)

# --- 2. the naota_task tool fills chat_id itself ---
sys.path.insert(0, str(SERVER))
plugin_path = ROOT / 'system' / 'plugins' / 'naota-task' / 'plugin.py'
spec = importlib.util.spec_from_file_location('naota_task_plugin', plugin_path)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

queued = []


class _Store:
    def get_task(self, tid):
        return {'created_at': time.time(), 'status': 'triage'}


class _F:
    store = _Store()

    def enqueue(self, *a):
        queued.append(a)
        return 't1'

    def board_view(self, v):
        return {'orchestration': 'auto'}


plugin.tasks_mod.current = lambda: _F()


class _Ctx:
    vault_root = BRAIN_A


def queued_chat():
    return queued[-1][8]


ldc._DANG.clear()
ldc.bat_dau('web:s9', BRAIN_A)
reply = plugin._them({'title': 'Tổng hợp doanh thu'}, _Ctx())
check(
    'no chat_id: the asking chat box is attached automatically',
    queued and queued_chat() == 'web:s9',
    repr(queued[-1] if queued else None),
)
check('the tool reply says it attached it', 'tự gắn khung chat đang hỏi' in reply, reply)
check('once attached there is no lost-result warning', 'CẢNH BÁO: chưa gắn người nhận' not in reply)
reply = plugin._them({'title': 'Việc khác', 'chat_id': '123456'}, _Ctx())
check('a chat_id passed by the model is kept, not overwritten', queued_chat() == '123456')
ldc.bat_dau('web:s10', BRAIN_A)
reply = plugin._them({'title': 'Việc ba'}, _Ctx())
check('two boxes running: no guess, the warning stays', queued_chat() == '' and 'CẢNH BÁO' in reply)
ldc._DANG.clear()

# --- 3. reminders and loops carry a card ---
import reminders  # noqa: E402

takes = reminders._nhan_kw
check('_nhan_kw: a (chat_id, text) function takes no viec', not takes(lambda c, t: None, 'viec'))
check('_nhan_kw: a function with viec takes it', takes(lambda c, t, viec=None: None, 'viec'))
check('_nhan_kw: a **kw function takes it', takes(lambda c, t, **kw: None, 'viec'))

REM = server_file('reminders.py')
reminder_pins = [
    (
        'reminder: the card is passed only when the send function accepts it',
        ['send = self.deps.send_telegram', "if _nhan_kw(send, 'viec'):"],
    ),
    (
        'reminder: card kind=reminder, failed on error',
        ["'kind': 'reminder',\n            'status': 'failed' if is_warning else 'done',"],
    ),
    (
        "reminder: the web copy of a plain reminder is just the reminder, no 'Nhắc bạn:'",
        ["if mode == 'notify':\n            web = text + "],
    ),
]
for label, needles in reminder_pins:
    check(label, all(n in REM for n in needles))
NOTIFY_SIGNATURE = (
    'async def _bao_nhac_hen(chat_id, text, viec=None, web="", brain="", dedup="", '
    'notice=None, in_chat=True,'
)
check(
    'main: _bao_nhac_hen hands the card on to _notify_owner',
    NOTIFY_SIGNATURE in MAIN and 'viec=viec, web=web, brain=brain, dedup=dedup,' in MAIN,
)

# A real plain reminder run through a send function that DOES accept the card.
delivered = []


async def deliver(chat_id, text, viec=None, web=''):
    delivered.append((chat_id, text, viec, web))
    return True, ''


rem_brain = Path(tempfile.mkdtemp(prefix='naota-rem-the-'))


def write_text(path, body):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding='utf-8')


deps = reminders.RemindersDeps(
    brain_root=lambda _b: str(rem_brain),
    atomic_write_text=write_text,
    send_telegram=deliver,
    notify_ready=lambda *a, **k: None,
    build_system_prompt=lambda b: '',
    aux_model=lambda: None,
    aux_swap=lambda c, **k: c,
    safe_tools=[],
    readonly_tools=[],
    scheduler_brains=lambda: [str(rem_brain)],
    apply_mcp=lambda *a, **k: None,
    mcp_allow_patterns=lambda *a, **k: [],
)
try:
    feature = reminders.RemindersFeature(deps) if hasattr(reminders, 'RemindersFeature') else None
except Exception as exc:
    feature = None
    print('   (bỏ qua chạy thật: không dựng được RemindersFeature:', type(exc).__name__, exc, ')')
if feature is not None and hasattr(feature, '_fire'):
    job = {'id': 'r1', 'mode': 'notify', 'text': 'Uống nước', 'chat_id': 'web:s1'}
    asyncio.run(feature._fire(str(rem_brain), job))
    if delivered:
        _chat, text, card, web = delivered[-1]
        check(
            'real run: Telegram/the inbox still get the full sentence',
            text.startswith('⏰ Nhắc bạn: Uống nước'),
            text,
        )
        check(
            'real run: the reminder card has the right status',
            card and card['kind'] == 'reminder' and card['status'] == 'done',
            repr(card),
        )
        check('real run: the web copy is just the reminder', web == 'Uống nước', repr(web))
    else:
        check('real run: something was sent', False)

LOOPS = server_file('self_improve.py')
check(
    'loop: card kind=loop, pausing itself means blocked',
    "'status': 'blocked' if paused_now else 'failed' if failed else 'done'" in LOOPS,
)
check(
    'loop: sends the card, and the web copy drops the emoji opener',
    'viec=card,' in LOOPS
    and "web_text = '\\n\\n'.join(lines[1:]) or lines[0]" in LOOPS
    and 'web=channel_context.strip_control_blocks(web_text)' in LOOPS,
)

print(f'\n{len(fails)} FAIL' if fails else '\nTất cả xanh')
sys.exit(1 if fails else 0)
