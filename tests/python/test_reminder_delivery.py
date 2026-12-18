"""Regression: a mode=task reminder delivers only its result, never the internal prompt.

Run:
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

failures = []
outbox = []
BRAIN = str(Path(tempfile.mkdtemp(prefix='naota-reminder-delivery-brain-')))
CHAT = '123'


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


async def capture_send(chat_id, text):
    outbox.append((chat_id, text))
    return True, ''


feature = reminders.RemindersFeature(
    reminders.RemindersDeps(
        brain_root=lambda _brain: BRAIN,
        atomic_write_text=write_file,
        send_telegram=capture_send,
        build_system_prompt=lambda _brain: '',
        aux_model=lambda: None,
        safe_tools=[],
        readonly_tools=[],
        scheduler_brains=lambda: [],
    )
)

# The instruction the reminder carries; only the engine should ever see it.
INTERNAL_PROMPT = (
    'Bạn là Coach Mục Tiêu. Mở/tạo Daily Log rồi hỏi user trọng tâm '
    'quan trọng nhất hôm nay và Big 3.'
)
ENGINE_ANSWER = (
    'Hôm nay 27/07/2026, việc quan trọng nhất anh muốn chốt là gì? Và Big 3 hôm nay của anh là gì?'
)


def engine_returning(answer, error):
    # `_run_task` also receives a permission level (reminders have the same three levels as
    # loops). The stub accepts it so this test pins result DELIVERY, not the signature.
    async def fake_engine(_brain, _text, _muc_quyen=''):
        return answer, error

    return fake_engine


async def fire_task(reminder_id, engine):
    feature._run_task = engine
    await feature._fire(
        BRAIN,
        {
            'id': reminder_id,
            'mode': 'task',
            'text': INTERNAL_PROMPT,
            'label': 'Coach buổi sáng',
            'chat_id': CHAT,
        },
    )
    return outbox[-1]


async def run_all():
    delivered = await fire_task('r_test_ok', engine_returning(ENGINE_ANSWER, ''))
    expect('task thành công gửi đúng phần kết quả', delivered == (CHAT, ENGINE_ANSWER))
    expect('task thành công không lộ prompt nội bộ', INTERNAL_PROMPT not in delivered[1])
    expect("task thành công bỏ prefix 'Naota đã làm'", 'Naota đã làm' not in delivered[1])

    delivered = await fire_task('r_test_error', engine_returning('', 'engine timeout'))
    expect('task lỗi báo ngắn gọn', 'engine timeout' in delivered[1])
    expect('task lỗi cũng không lộ prompt nội bộ', INTERNAL_PROMPT not in delivered[1])

    # A plain notify reminder still sends its own text unchanged.
    await feature._fire(
        BRAIN,
        {'id': 'r_test_notify', 'mode': 'notify', 'text': 'Uống thuốc', 'chat_id': CHAT},
    )
    expect('notify thường vẫn gửi nguyên nội dung nhắc', outbox[-1][1] == '⏰ Nhắc bạn: Uống thuốc')


asyncio.run(run_all())

if failures:
    print(f'\nFAIL - test_reminder_delivery: {len(failures)} lỗi: {failures}')
    sys.exit(1)
print('\nOK - test_reminder_delivery: tất cả pass')
