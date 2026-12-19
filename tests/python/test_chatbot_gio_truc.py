"""Duty hours for a chatbot (`gio_truc`).

    python tests/run.py chatbot_gio_truc      (no network)

The owner wants a customer bot to stay quiet at night (say, on duty from 08:00 until 02:00), while
every message it would have answered still goes into the inbox for the morning shift. Covered:

  1. Parsing. Empty means all day (old records keep working); HH:MM pairs are accepted; a broken
     value is refused when saving, never quietly dropped (the form would say "saved" and the bot
     would go on answering at 3 am).
  2. The clock. Ranges within a day, ranges across midnight, and the end time is exclusive.
  3. The gate. Off duty, `_ly_do_im` gives "ngoai_gio_truc", but only after the audience rules, so
     an unknown group or person still reaches the approval queue with its own code.
  4. The inbox. A message turned away at night is still stored; the try panel shows the code.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from datetime import datetime, timezone

STATE_DIR = tempfile.mkdtemp(prefix='naota-giotruc-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402
import localefmt  # noqa: E402

failures = []


def check(name, cond, more=''):
    shown = ('  [' + str(more) + ']') if more and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        failures.append(name)


if STATE_DIR not in str(chatbot_store.STORE_PATH):
    print(f'FAIL store is not in the temp folder: {chatbot_store.STORE_PATH}. STOP.')
    sys.exit(1)

parse = chatbot_store.parse_gio_truc
on_duty = chatbot_store.trong_gio_truc


def at(hour, minute=0):
    """A fixed day, in the system timezone, at hour:minute."""
    return datetime(2026, 10, 13, hour, minute, tzinfo=localefmt.tz())


NIGHT_SHIFT = {'tu': '08:00', 'den': '02:00'}  # the MTM bot: starts at 08:00, stops at 02:00
DAY_SHIFT = {'tu': '08:00', 'den': '22:00'}

# --- 1. parsing
for empty in (None, '', '  ', {}, {'tu': '', 'den': ''}, 'null'):
    check(f'empty value {empty!r} = all day', parse(empty) == ({}, ''))
check('dict HH:MM kept', parse({'tu': '08:00', 'den': '02:00'}) == (NIGHT_SHIFT, ''))
check('JSON string from the form', parse('{"tu":"08:00","den":"02:00"}') == (NIGHT_SHIFT, ''))
check('range text 8:00-2:00 normalised', parse('8:00-2:00') == (NIGHT_SHIFT, ''))
check(
    "range text with 'đến' and 8h30",
    parse('8h30 đến 22h')[0] == {'tu': '08:30', 'den': '22:00'},
)
for broken in (
    {'tu': '25:00', 'den': '02:00'},
    {'tu': '08:00', 'den': ''},
    {'tu': '08:60', 'den': '09:00'},
    {'tu': '08:00', 'den': '08:00'},
    '{khong-phai-json',
    ['08:00', '02:00'],
    'sang',
):
    hours, problem = parse(broken)
    check(f'broken value {broken!r} is an error', hours is None and bool(problem), (hours, problem))

# --- 2. the clock
DAY_EXPECTED = (
    (7, 59, False),
    (8, 0, True),
    (12, 0, True),
    (21, 59, True),
    (22, 0, False),
    (23, 0, False),
)
for hour, minute, expected in DAY_EXPECTED:
    check(
        f'08:00-22:00 at {hour:02d}:{minute:02d} -> {expected}',
        on_duty(DAY_SHIFT, at(hour, minute)) is expected,
    )
NIGHT_EXPECTED = (
    (8, 0, True),
    (15, 0, True),
    (23, 30, True),
    (0, 0, True),
    (1, 59, True),
    (2, 0, False),
    (3, 0, False),
    (5, 0, False),
    (7, 59, False),
)
for hour, minute, expected in NIGHT_EXPECTED:
    check(
        f'08:00-02:00 (past midnight) at {hour:02d}:{minute:02d} -> {expected}',
        on_duty(NIGHT_SHIFT, at(hour, minute)) is expected,
    )
for empty in (None, {}, ''):
    check(f'empty {empty!r} = answers at 03:00', on_duty(empty, at(3)) is True)
check(
    'CANARY: a stored value that no longer parses = all day, never a silenced bot',
    on_duty({'tu': '99:99', 'den': 'x'}, at(3)) is True,
)

# --- 2b. a bot's own timezone; empty follows the system timezone from Settings
TOKYO_DAY = dict(DAY_SHIFT, tz='Asia/Tokyo')
check('tz kept and validated', parse(TOKYO_DAY) == (TOKYO_DAY, ''))
check(
    'empty tz = no tz key (follows the system)',
    parse('{"tu":"08:00","den":"22:00","tz":""}') == (DAY_SHIFT, ''),
)
hours, problem = parse(dict(DAY_SHIFT, tz='Mars/Olympus'))
check(
    'unknown tz is refused on save, never stored and ignored',
    hours is None and bool(problem),
    (hours, problem),
)
check('tz without hours = all day', parse({'tu': '', 'den': '', 'tz': 'Asia/Tokyo'}) == ({}, ''))
# 23:30 UTC is already 08:30 next morning in Tokyo (UTC+9), so on duty there, while it is 06:30 in
# Ho Chi Minh City (UTC+7), still off duty.
late_utc = datetime(2026, 10, 13, 23, 30, tzinfo=timezone.utc)
check(
    '08:00-22:00 Tokyo at 23:30 UTC (08:30 Tokyo) -> on duty', on_duty(TOKYO_DAY, late_utc) is True
)
check(
    '08:00-22:00 Ho Chi Minh at 23:30 UTC (06:30 there) -> off duty',
    on_duty(dict(DAY_SHIFT, tz='Asia/Ho_Chi_Minh'), late_utc) is False,
)
check(
    'no tz reads the hours in the system timezone, as before',
    on_duty(DAY_SHIFT, late_utc) is on_duty(DAY_SHIFT, late_utc.astimezone(localefmt.tz())),
)
check("localefmt.tz_of('') is the system timezone", localefmt.tz_of('') is localefmt.tz())

# --- 3. the store: create, update, the edit whitelist, old records
check('gio_truc is in the edit whitelist', 'gio_truc' in chatbot_store._PATCHABLE)
check(
    'CANARY: an old record without the key reads as all day',
    chatbot_store._public({'id': 'x'}).get('gio_truc') == {},
)


def stored_hours(bot):
    return chatbot_store.get_bot(bot)['gio_truc']


night_bot, problem = chatbot_store.create_bot(
    {
        'name': 'Trợ lý Zalo MTM',
        'agent_slug': 'tro-ly',
        'brain': 'b',
        'gio_truc': '{"tu":"08:00","den":"02:00"}',
    }
)
check('create with active hours', not problem and stored_hours(night_bot) == NIGHT_SHIFT, problem)
all_day_bot, problem = chatbot_store.create_bot(
    {'name': 'Ca ngay', 'agent_slug': 'x', 'brain': 'b'}
)
check(
    'create without active hours = all day',
    not problem and stored_hours(all_day_bot) == {},
    problem,
)
_, problem = chatbot_store.create_bot(
    {'name': 'Hong', 'agent_slug': 'x', 'brain': 'b', 'gio_truc': '25:00-02:00'}
)
check('create with broken hours is refused', bool(problem))

saved, problem = chatbot_store.update_bot(
    night_bot, {'gio_truc': {'tu': '08:00', 'den': ''}, 'name': 'Doi ten'}
)
check(
    'update with half a range is refused as a whole', not saved and bool(problem), (saved, problem)
)
check(
    '... and the old hours and name stay',
    stored_hours(night_bot) == NIGHT_SHIFT
    and chatbot_store.get_bot(night_bot)['name'] == 'Trợ lý Zalo MTM',
)
saved, problem = chatbot_store.update_bot(all_day_bot, {'gio_truc': '08:00-02:00'})
check('update sets hours', saved and stored_hours(all_day_bot) == NIGHT_SHIFT, problem)
saved, problem = chatbot_store.update_bot(all_day_bot, {'gio_truc': ''})
check(
    'update with empty value goes back to all day',
    saved and stored_hours(all_day_bot) == {},
    problem,
)
saved, problem = chatbot_store.update_bot(
    all_day_bot, {'gio_truc': '{"tu":"08:00","den":"02:00","tz":"Asia/Bangkok"}'}
)
check(
    'update stores the chosen timezone',
    saved and stored_hours(all_day_bot) == dict(NIGHT_SHIFT, tz='Asia/Bangkok'),
    problem,
)
chatbot_store.update_bot(all_day_bot, {'gio_truc': ''})
saved, problem = chatbot_store.update_bot(all_day_bot, {'name': 'Khong dung gio'})
check(
    'a patch without the key leaves hours alone',
    saved and stored_hours(all_day_bot) == {},
    problem,
)

# --- 4. the gate
night_cfg = chatbot_store.get_bot(night_bot)
silence = chatbot_runtime._ly_do_im
private_chat = {'chat_type': 'private', 'chat_id': 'p1'}
check('private message at 10:00 -> answered', silence(night_cfg, private_chat, at(10)) == '')
check(
    'private message at 03:00 -> ngoai_gio_truc',
    silence(night_cfg, private_chat, at(3)) == 'ngoai_gio_truc',
)
check(
    'private message at 01:30 (past midnight, still on duty) -> answered',
    silence(night_cfg, private_chat, at(1, 30)) == '',
)
check(
    'bot without hours at 03:00 -> answered',
    silence(chatbot_store.get_bot(all_day_bot), private_chat, at(3)) == '',
)
check(
    'unknown group at night keeps its own code (approval queue still works)',
    silence(night_cfg, {'chat_type': 'group', 'chat_id': 'g-la', 'mentioned': True}, at(3))
    == 'nhom_chua_bat',
)
with_group = dict(night_cfg, groups=['g1'])
check(
    'allowed group, nobody names the bot, at night -> khong_goi_ten (plain silence)',
    silence(with_group, {'chat_type': 'group', 'chat_id': 'g1'}, at(3)) == 'khong_goi_ten',
)
check(
    'allowed group, bot tagged, at night -> ngoai_gio_truc',
    silence(with_group, {'chat_type': 'group', 'chat_id': 'g1', 'mentioned': True}, at(3))
    == 'ngoai_gio_truc',
)
check(
    '_nen_tra_loi follows the hours (second layer in the answer path)',
    chatbot_runtime._nen_tra_loi(night_cfg, private_chat) == on_duty(NIGHT_SHIFT),
)


# The engine must not be reached at night. Wiring one that blows up proves that it is not.
async def engine_that_must_not_run(*_args, **_kwargs):
    raise AssertionError('engine called outside active hours')


chatbot_runtime.wire(
    answer=engine_that_must_not_run,
    brain_root=lambda _b: STATE_DIR,
    read_agent=lambda _brain, _slug: ({}, ''),
)

# --- 5. the precheck at night stays silent but stores the message; the try panel shows the code
real_now = localefmt.now
localefmt.now = lambda: at(3)
try:
    precheck = chatbot_runtime._make_precheck_fn(night_bot)
    parent = {
        'chat_type': 'private',
        'chat_id': 'khach-dem',
        'user_id': 'khach-dem',
        'user_name': 'Phụ huynh',
        'message_id': 'm-dem-1',
    }
    night_question = 'Cô ơi lịch học tuần này thế nào ạ?'
    verdict = precheck(night_question, dict(parent))
    check(
        'precheck at 03:00 blocks silently ({}: no reply, no fixed sentence)',
        verdict == {},
        verdict,
    )
    account_id, channel = chatbot_runtime._tai_khoan_cua(chatbot_store.get_bot(night_bot), parent)
    stored = conversations.tin_gan_day(channel, account_id, 'khach-dem')
    check(
        'the night message is in the inbox for the morning shift',
        any(
            row.get('sender_type') == 'customer' and 'lịch học' in (row.get('text') or '')
            for row in stored
        ),
        stored,
    )
    precheck(night_question, dict(parent))
    check(
        'the same message seen twice is written once',
        len(conversations.tin_gan_day(channel, account_id, 'khach-dem')) == len(stored),
    )

    saved, problem = chatbot_store.update_bot(
        night_bot, {'groups': '5551234', 'reply_when': 'auto'}
    )
    assert saved, problem
    group = {
        'chat_type': 'group',
        'chat_id': '5551234',
        'user_id': 'u9',
        'user_name': 'Phụ huynh B',
    }
    group_account, group_channel = chatbot_runtime._tai_khoan_cua(
        chatbot_store.get_bot(night_bot), group
    )

    def group_rows():
        return conversations.tin_gan_day(group_channel, group_account, '5551234')

    verdict = precheck('cả nhà ngủ ngon', dict(group, message_id='g-1'))
    check('night, auto mode, group chatter: silent', verdict == {}, verdict)
    check('... and chatter does NOT flood the inbox', not group_rows())
    verdict = precheck('@bot cho em hỏi lịch thi', dict(group, message_id='g-2', mentioned=True))
    check('night, group, bot tagged: silent', verdict == {}, verdict)
    check(
        '... but the tagged question is in the inbox',
        any('lịch thi' in (row.get('text') or '') for row in group_rows()),
    )

    tried = asyncio.run(chatbot_runtime.try_message(night_bot, 'Cô ơi cho em hỏi học phí'))
    check(
        'try panel at 03:00 says the gate code ngoai_gio_truc',
        tried.get('ok')
        and tried.get('stage') == 'gate'
        and tried.get('code') == 'ngoai_gio_truc'
        and not tried.get('would_reply')
        and bool(tried.get('reason')),
        tried,
    )
finally:
    localefmt.now = real_now

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('ALL PASS')
