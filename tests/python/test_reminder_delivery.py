"""Regression guard: a reminder in mode=task sends the owner its result, never its own instruction.

python tests/run.py reminder_delivery
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see _paths.py)
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-reminder-delivery-state-')

import reminders  # noqa: E402

failed_labels = []
outgoing = []
brain_dir = str(Path(tempfile.mkdtemp(prefix='naota-reminder-delivery-brain-')))
owner_chat = '123'

# What the reminder tells the engine to do; it is meant for the engine alone.
HIDDEN_INSTRUCTION = (
    'Bạn là Coach Mục Tiêu. Mở/tạo Daily Log rồi hỏi user trọng tâm '
    'quan trọng nhất hôm nay và Big 3.'
)
ENGINE_REPLY = (
    'Hôm nay 27/07/2026, việc quan trọng nhất anh muốn chốt là gì? Và Big 3 hôm nay của anh là gì?'
)


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


def save_text(path, text):
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(text, encoding='utf-8')


async def record_send(chat_id, text):
    outgoing.append((chat_id, text))
    return True, ''


def empty_prompt(_brain):
    return ''


def no_aux_model():
    return None


def no_background_brains():
    return []


dependencies = reminders.RemindersDeps(
    brain_root=lambda _brain: brain_dir,
    atomic_write_text=save_text,
    send_telegram=record_send,
    build_system_prompt=empty_prompt,
    aux_model=no_aux_model,
    safe_tools=[],
    readonly_tools=[],
    scheduler_brains=no_background_brains,
)
feature = reminders.RemindersFeature(dependencies)


def stub_engine(answer, error):
    # `_run_task` is also handed a permission level, because reminders use the same three levels
    # as loops. The stub takes it too, so the test is about what gets delivered, not about the
    # exact signature.
    async def run(_brain, _text, _muc_quyen=''):
        return answer, error

    return run


async def fire_as_task(reminder_id, engine):
    feature._run_task = engine
    job = {
        'id': reminder_id,
        'mode': 'task',
        'text': HIDDEN_INSTRUCTION,
        'label': 'Coach buổi sáng',
        'chat_id': owner_chat,
    }
    await feature._fire(brain_dir, job)
    return outgoing[-1]


async def scenario():
    chat, text = await fire_as_task('r_test_ok', stub_engine(ENGINE_REPLY, ''))
    check('task chạy xong thì chỉ gửi kết quả', (chat, text) == (owner_chat, ENGINE_REPLY))
    check('task chạy xong không để lộ lời dặn nội bộ', HIDDEN_INSTRUCTION not in text)
    check("task chạy xong không còn chữ 'Naota đã làm' ở đầu", 'Naota đã làm' not in text)

    _chat, text = await fire_as_task('r_test_error', stub_engine('', 'engine timeout'))
    check('task lỗi thì báo lỗi gọn', 'engine timeout' in text)
    check('task lỗi cũng không để lộ lời dặn nội bộ', HIDDEN_INSTRUCTION not in text)

    # A plain notify reminder keeps sending its own words.
    plain = {'id': 'r_test_notify', 'mode': 'notify', 'text': 'Uống thuốc', 'chat_id': owner_chat}
    await feature._fire(brain_dir, plain)
    check('nhắc kiểu notify vẫn gửi nguyên lời nhắc', outgoing[-1][1] == '⏰ Nhắc bạn: Uống thuốc')


asyncio.run(scenario())

if failed_labels:
    print(f'\nFAIL - test_reminder_delivery: {len(failed_labels)} lỗi: {failed_labels}')
    sys.exit(1)
print('\nOK - test_reminder_delivery: tất cả pass')
