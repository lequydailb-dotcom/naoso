"""Background jobs must not sprout on their own, least of all from voice.

    python tests/python/test_viec_nen_khong_moc_lung_tung.py

The bug: in the voice interface, any mention of the word for "job" made it spin up a hidden
job, and the way jobs got created was hard to follow and often wrong. The audit found four
spots, and this file locks all four:

1. The "stop background job" detector swallowed ordinary questions ("Thôi được rồi, quảng cáo
   đang chạy thế nào?", "tắt nhạc nền đi"): the line was eaten and Naota answered that no
   background job was running.
2. The voice brain's rules listed "handing out jobs" as something to push along, never said
   that MENTIONING a job is not a request, and never said to ask back when unsure.
3. "Do not hand out a duplicate job" was only advice to the model; the server blocked neither
   duplicates nor a pile-up.
4. Background results reached the chat box with no status to draw a card from, and blank
   lines were stripped out into a wall of text.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import re
import sys

import voice_brain as vb  # noqa: E402
import channel_context  # noqa: E402

fails = []


def check(name, cond, extra=''):
    if cond:
        print('ok   ' + name)
        return
    fails.append(name)
    print('FAIL ' + name + (f'  [{extra}]' if extra else ''))


def between(text, start, end):
    return text[text.index(start) : text.index(end)]


# --- 1. the stop order must not eat ordinary lines ---
ORDINARY = [
    'Thôi được rồi, quảng cáo đang chạy thế nào?',
    'Bỏ qua chuyện đó, nền tảng nào bán tốt nhất?',
    'tắt nhạc nền đi',
    'bỏ cái job tuyển dụng đó đi, viết bài khác',
    'thôi, việc ngầm đang chạy tới đâu rồi?',
    'Stop, nền tảng Shopee thế nào',
    'dừng lại, chiến dịch đang chạy có ổn không',
]
REAL_STOPS = [
    'tạm dừng cái việc tìm kiếm ngầm đi nhé',
    'tắt việc tìm kiếm đang chạy',
    'dừng việc nền',
    'huỷ tác vụ đang chạy',
    'thôi bỏ việc ngầm đi',
    'ngừng chạy nền',
    'stop the background task',
    'Thôi, dừng việc ngầm đi.',
]
for line in ORDINARY:
    check('an ordinary line is NOT swallowed: ' + line, vb.la_lenh_dung_viec(line) is False)
for line in REAL_STOPS:
    check('a real stop order is still taken: ' + line, vb.la_lenh_dung_viec(line) is True)

# --- 2. the voice brain's rules ---
rules = vb.SYSTEM_PROMPT
check(
    'rule: hand out only when it really is a request',
    'CHỈ GIAO khi câu đó thật sự là lời nhờ' in rules,
)
check(
    "rule: mentioning 'job' is not a request",
    "Nhắc tới chữ 'việc'" in rules and 'KHÔNG' in rules,
)
check('rule: unsure means ask back', 'HỎI LẠI một' in rules)
check('rule: each request is handed out ONCE', 'MỘT lần: câu nói tiếp' in rules)
check(
    "the old 'handing out jobs' rule no longer stands as a kind of data to push along",
    'ký ức dài hạn, giao việc, nhắc hẹn' not in rules,
)
OLD_SHAPE = ('MỘT câu xác nhận', 'chạy NỀN', 'tự đứng được', 'KHÔNG giao việc mới')
check(
    'the old shape other tests rely on is still there',
    all(piece in rules for piece in OLD_SHAPE),
)

# --- 3. server-side lock: no duplicates, no pile-up ---
POS_JOB = 'Tổng hợp doanh thu hôm nay từ POS'
vb._PENDING.clear()
vb.note_task_start('s1', POS_JOB)
check(
    'a job close to a running one is a DUPLICATE',
    vb.viec_trung('s1', 'tổng hợp doanh thu hôm nay từ POS.') == POS_JOB,
)
check('a quite different job is no duplicate', vb.viec_trung('s1', 'Đọc email mới nhất') is None)
check('another session is not counted as a duplicate', vb.viec_trung('s2', POS_JOB) is None)
check('below the job limit there is no pile-up yet', vb.day_viec_nen('s1') is False)
for n in range(vb.VIEC_NEN_TOI_DA - 1):
    vb.note_task_start('s1', f'việc {n}')
check('at the job limit no more are taken', vb.day_viec_nen('s1') is True)
vb._PENDING.clear()

MAIN = (SERVER / 'main.py').read_text(encoding='utf-8')
voice = between(MAIN, 'async def run_voice_turn(', 'async def _voice_bg_task(')
gate_at = voice.find('voice_brain.viec_trung(conv_sid, ask)')
hand_at = voice.find('_nho_viec_nen_giong(conv_sid, asyncio.create_task(_voice_bg_task(')
check(
    'main: duplicates and pile-up are checked BEFORE the job goes out',
    0 < gate_at < hand_at,
    f'{gate_at} {hand_at}',
)
check('main: a pile-up is blocked too', 'voice_brain.day_viec_nen(conv_sid)' in voice)
check(
    'main: history sent to the voice model has its hidden blocks stripped',
    'strip_control_blocks(m.get("content") or "")' in voice,
)

# --- 4. results carry a status to draw the card from ---
found = re.search(r'def khoi_viec\(viec\) -> str:[\s\S]*?\n\n\n', MAIN)
check('khoi_viec can be lifted out', found is not None)
space = {'json': json}
exec(found.group(0) if found else '', space)
card_block = space['khoi_viec']
block = card_block({'kind': 'task', 'status': 'done', 'title': 'Lấy giá -->x', 'id': 't1'})
check(
    'the block has the NAOTA_VIEC shape',
    block.startswith('<!-- NAOTA_VIEC: {') and block.endswith(' -->'),
    block,
)
check("a job title holding '-->' does not break the block", block.count('-->') == 1, block)
check(
    'strip_control_blocks removes the block for Telegram/Zalo/the inbox',
    channel_context.strip_control_blocks(block + '\nKết quả') == 'Kết quả',
)
check('no job, no block', card_block(None) == '' and card_block({}) == '')
# #1737: the chat card shows a warning instead of a green "done" when the automatic check could not run.
block = card_block(
    {'kind': 'task', 'status': 'done', 'title': 'x', 'id': 't2', 'acceptance_check': 'unverified'}
)
check(
    'the block carries acceptance_check so the chat card can warn',
    '"acceptance_check": "unverified"' in block,
    block,
)
check(
    'push_to_chat adds the block AFTER stripping (it does not strip its own block)',
    re.search(
        r'body = channel_context\.strip_control_blocks\(text or \"\"\)\.strip\(\)[\s\S]{0,400}'
        r'job_card = khoi_viec\(viec\)',
        MAIN,
    )
    is not None,
)
check(
    'the web channel gets its own copy for the card',
    'push_to_chat(sid, (web or text) if viec else text, viec=viec)' in MAIN,
)
voice_job = between(MAIN, 'async def _voice_bg_task(', 'async def _start_resumed_turn(')
check(
    'voice background job: the result carries the card',
    'push_to_chat(conv_sid, result or empty_note, viec=card_state)' in voice_job
    and 'empty_note = "(việc nền xong nhưng không có nội dung)"' in voice_job,
)
check(
    'voice background job: an error no longer prints the Python exception class into chat',
    'Việc nền lỗi: {type(e).__name__}' not in voice_job,
)
check(
    'voice background job: a stopped job is a card too',
    'viec=dict(card_state, status="cancelled")' in voice_job,
)
check(
    'handing out by voice: the hand-out line is saved so reopening still shows it',
    '"status": "giao"' in voice,
)

# Kanban: blank lines kept, with the card and the web copy.
sys.path.insert(0, str(SERVER))
import tasks as tasks_mod  # noqa: E402

sent = []


async def capture(chat_id, text, **kw):
    sent.append((text, kw))


class _D:
    report = staticmethod(capture)


class _F:
    deps = _D()


result_text = 'Đoạn một.\n\n- ý a\n- ý b\n\n\n\n## Tiêu đề\nĐoạn hai.'
task = {
    'title': 'Tổng hợp',
    'status': 'done',
    'result': result_text,
    'chat_id': 'web:abc',
    'id': 't9',
}
asyncio.run(tasks_mod.TasksFeature._report(_F(), task))
text, kw = sent[0]
web = kw.get('web', '')
check('the result keeps blank lines between paragraphs', 'Đoạn một.\n\n- ý a' in text, repr(text))
check('long runs of blank lines collapse to one', '\n\n\n' not in text)
check(
    'the job card details come along',
    kw.get('viec', {}).get('status') == 'done' and kw['viec'].get('id') == 't9',
)
check(
    "the web copy drops the emoji opener and the 'see the Tasks page' line",
    "Việc 'Tổng hợp'" not in web and 'trang Việc' not in web and web.startswith('Đoạn một.'),
    kw.get('web'),
)
check('the full copy (inbox) still keeps the title', 'Tổng hợp' in text)

# The Partner flow has its "only when the owner says so" gate.
check(
    'Partner: background jobs only when the owner says so plainly',
    'Việc nền (`naota_task`) CHỈ khi chủ bảo' in MAIN,
)

print(f'\n{len(fails)} FAIL' if fails else '\nTất cả xanh')
sys.exit(1 if fails else 0)
