"""Lịch hẹn và thẻ "Nhắc hẹn" do việc nền tạo ra không được rơi vào một khung chat không liên quan.

    python tests/python/test_reminders_stay_in_their_chat.py

Tình huống gặp thật: chủ đang hỏi chuyện trong một khung chat thì một luồng việc nền của đơn hàng
tạo lịch nhắc thanh toán. Khung chat đó nhận nhầm hai thứ:
1. dòng "Đã tạo lịch: ... · Hoàn tác", vì change_receipt chụp cả brain trước và sau lượt chat nên
   lịch việc nền tạo giữa chừng bị tính cho lượt chat;
2. tới giờ thì thêm thẻ "Nhắc hẹn", vì tool naota_schedule không có ngữ cảnh lượt nên hỏi sổ lượt
   đang chạy, và sổ đoán người nhận là khung chat duy nhất đang chạy trên brain, tức khung của chủ.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-lac-khung-state-'))

import change_receipt  # noqa: E402
import luot_dang_chay  # noqa: E402
import memory_control  # noqa: E402
import turn_context  # noqa: E402

failed_labels = []


def check(name, condition, detail=''):
    suffix = '' if condition or not detail else f'  [{detail}]'
    print(('ok   ' if condition else 'FAIL ') + name + suffix)
    if not condition:
        failed_labels.append(name)


def clear_writer_spans():
    with memory_control._LOCK:
        memory_control._WRITER_SPANS.clear()


@contextmanager
def bound_turn(channel, **fields):
    token = turn_context.bind(turn_context.make(channel, **fields))
    try:
        yield
    finally:
        turn_context.reset(token)


def guess(brain):
    return luot_dang_chay.doan_chat_id(brain)


brain_a = tempfile.mkdtemp(prefix='brainA-')

# --- 1. Sổ lượt đang chạy thôi đoán mò ----------------------------------------------------------
luot_dang_chay._DANG.clear()
clear_writer_spans()
running = luot_dang_chay.bat_dau('web:chat-google', brain_a)
check(
    'không có ngữ cảnh, không có việc nền: vẫn đoán như trước (engine chưa mang khoá lượt)',
    guess(brain_a) == 'web:chat-google',
)
with memory_control.background_writer(brain_a, 'full'):
    check(
        'brain có việc nền đang ghi: không đoán ra khung chat chủ đang mở',
        guess(brain_a) == '',
        guess(brain_a),
    )
    check('doan_luot cũng không mượn lượt chat lúc ấy', luot_dang_chay.doan_luot(brain_a) is None)
check('việc nền xong thì lại đoán được', guess(brain_a) == 'web:chat-google')
with memory_control.background_writer(brain_a, 'suggest'):
    check(
        'loop chỉ đọc (suggest) không đánh dấu nên không chặn', guess(brain_a) == 'web:chat-google'
    )

with bound_turn('kanban', chat_id='', job='kanban:t1'):
    check(
        'lượt Kanban không xuất phát từ chat: không mượn khung chat đang chạy', guess(brain_a) == ''
    )
with bound_turn('reminder', chat_id='web:chat-shop', job='r1'):
    check('lượt nhắc hẹn: không mượn khung chat đang chạy', guess(brain_a) == '')
with bound_turn('zalo', sender_id='u1', chat_id='g1'):
    check('lượt chatbot Zalo: không mượn khung chat dashboard', guess(brain_a) == '')
with bound_turn('dashboard', chat_id='s9', la_chu=True, session_id='s9'):
    check(
        'lượt dashboard: dùng đúng khung của chính nó, không phải đoán', guess(brain_a) == 'web:s9'
    )
luot_dang_chay.ket_thuc(running)

# --- 2. naota_schedule: lịch của việc nền không nhận chat_id của khung chat chủ -------------------
import importlib.util  # noqa: E402

plugin_file = Path(ROOT) / 'system' / 'plugins' / 'naota-schedule' / 'plugin.py'
spec = importlib.util.spec_from_file_location('naota_schedule_plugin', str(plugin_file))
schedule_plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(schedule_plugin)
running = luot_dang_chay.bat_dau('web:chat-google', brain_a)
with memory_control.background_writer(brain_a, 'full'):
    origin = schedule_plugin._turn_origin(brain_a)
    check(
        'naota_schedule gọi trơn khi việc nền đang chạy: không gán khung chat chủ',
        origin[0] == '',
        origin,
    )
luot_dang_chay.ket_thuc(running)

# --- 3. Dòng "Đã tạo lịch" chỉ gồm việc của chính lượt chat ---------------------------------------
clear_writer_spans()
brain_root = Path(tempfile.mkdtemp(prefix='naota-receipt-lac-'))
(brain_root / 'Naota' / 'loops').mkdir(parents=True)
reminders_file = brain_root / 'Naota' / 'reminders.json'


def job(job_id, status, label, chat_id, created_at):
    return {
        'id': job_id,
        'status': status,
        'label': label,
        'chat_id': chat_id,
        'created_at': created_at,
    }


def write_jobs(rows):
    reminders_file.write_text(json.dumps({'reminders': rows}), encoding='utf-8')


def receipt_keys(snapshot):
    return {
        (item['kind'], item['id']): item
        for item in change_receipt.diff(snapshot, brain_root, 'web:me')
    }


write_jobs(
    [
        job('r_fire', 'pending', 'Báo cáo 9h', 'web:me', 1.0),
        job('r_pause', 'pending', 'Tạm dừng', 'web:me', 1.0),
        job('r_bo', 'pending', 'Bỏ', 'web:me', 1.0),
    ]
)
before = change_receipt.snapshot(brain_root)
now = time.time()
write_jobs(
    [
        job('r_fire', 'done', 'Báo cáo 9h', 'web:me', 1.0),
        job('r_pause', 'paused', 'Tạm dừng', 'web:me', 1.0),
        job('r_bo', 'cancelled', 'Bỏ', 'web:me', 1.0),
        job('r_mine', 'pending', 'Nhắc tôi gọi khách', 'web:me', now),
        job('r_other', 'pending', 'Nhắc chat khác', 'web:khac', now),
        job('r_tg', 'pending', 'Nhắc qua Telegram', '12345', now),
    ]
)
receipt = receipt_keys(before)
check('lịch do chính chat này tạo: có dòng', ('reminder', 'r_mine') in receipt)
check('lịch gắn với khung chat khác: không có dòng', ('reminder', 'r_other') not in receipt)
check(
    'lịch gửi qua Telegram chủ dặn trong lượt (không có việc nền): vẫn có dòng',
    ('reminder', 'r_tg') in receipt,
)
check("lịch tới giờ đã chạy xong không bị tính là 'Đã gỡ'", ('reminder', 'r_fire') not in receipt)
check("lịch tạm dừng không bị tính là 'Đã gỡ'", ('reminder', 'r_pause') not in receipt)
check(
    "lịch chat này huỷ vẫn là 'Đã gỡ'",
    receipt.get(('reminder', 'r_bo'), {}).get('act') == 'removed',
)

# Đúng ca của chủ: việc nền của đơn POSCake tạo lịch (chat_id trống, hoặc đoán sai) khi lượt đang chạy.
old_job = job('r_old', 'pending', 'Cũ', '', 1.0)
write_jobs([old_job])
before = change_receipt.snapshot(brain_root)
with memory_control.background_writer(brain_root, 'full'):
    background_time = time.time()
    write_jobs(
        [old_job, job('r_pos', 'pending', 'Nhắc thanh toán đơn POSCake 3472', '', background_time)]
    )
    loop_file = brain_root / 'Naota' / 'loops' / 'don-poscake.md'
    loop_file.write_text('---\nname: Đơn POSCake\nowner_chat: \n---\n', encoding='utf-8')
changes = change_receipt.diff(before, brain_root, 'web:me')
check(
    "lịch việc nền tạo khi lượt chat đang chạy: không hiện dòng 'Đã tạo lịch'", not changes, changes
)

# Lịch chat tạo đúng lúc việc nền chạy nhưng mang khung chat này thì vẫn là của chat này.
before = change_receipt.snapshot(brain_root)
with memory_control.background_writer(brain_root, 'full'):
    stored = json.loads(reminders_file.read_text(encoding='utf-8'))
    stored['reminders'].append(job('r_me2', 'pending', 'Của tôi', 'web:me', time.time()))
    reminders_file.write_text(json.dumps(stored), encoding='utf-8')
check(
    'lịch mang đúng khung chat này vẫn có dòng dù việc nền đang chạy',
    ('reminder', 'r_me2') in set(receipt_keys(before)),
)

print()
print('ĐẠT' if not failed_labels else f'TRƯỢT {len(failed_labels)}: {failed_labels}')
raise SystemExit(1 if failed_labels else 0)
