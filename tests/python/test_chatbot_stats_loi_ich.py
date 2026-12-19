"""The benefit numbers on the Stats tab.

    python tests/python/test_chatbot_stats_loi_ich.py

Exercises `conversations.insights`: the typical (median) wait before the first answer, split by
whether the A.I. or the owner answered; A.I. answers sent while the owner rests (21:00 to 07:00 in
the brain's time zone); chats a customer wrote in; private chats that are new in the period (an
old chat with a fresh message does not count); and customer messages per hour. Offline, no model.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import itertools
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-stats-loi-ich-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
os.environ['NAOTA_SESSIONS_DB'] = str(Path(STATE_DIR) / 'sessions.db')
os.environ['BRAINS_DIR'] = str(Path(STATE_DIR) / 'brains')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import conversations  # noqa: E402
import localefmt  # noqa: E402

failures = []


def check(name, cond, more=''):
    shown = ('  [' + str(more) + ']') if more and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        failures.append(name)


if STATE_DIR not in str(conversations.DB_PATH):
    print(f'FAIL the inbox store is not in the temp dir: {conversations.DB_PATH}. STOP.')
    sys.exit(1)

BRAIN_TZ = localefmt.tz()


def october(day, hour, minute=0, second=0):
    """Unix time for that moment of October 2026 in the brain's time zone."""
    return datetime(2026, 10, day, hour, minute, second, tzinfo=BRAIN_TZ).timestamp()


serial = itertools.count(1)


def record(chat, sender, at, chat_type='private', account='acc1'):
    number = next(serial)
    written = conversations.ghi_su_kien(
        {
            'channel': 'telegram',
            'account_id': account,
            'external_chat_id': chat,
            'chat_type': chat_type,
            'sender_type': sender,
            'sender_id': 'k' + chat,
            'sender_name': 'Khách',
            'text': f'tin {number}',
            'external_message_id': f'm{number}',
            'created_at': at,
        }
    )
    assert written.get('ok'), written


# An old chat from before the period; writing again later must not make it a new chat.
record('cu', 'customer', october(1, 10))
record('cu', 'human', october(1, 10, 5))
# The period runs from 20 to 26 October.
record('cu', 'customer', october(21, 9))  # old chat, fresh message: served, but not new
record('cu', 'human', october(21, 9, 10))  # the owner answers ten minutes later
record('a', 'customer', october(22, 23))  # a new chat at 23:00
record('a', 'ai', october(22, 23, 0, 20))  # A.I. answers in 20 s while the owner rests
record('b', 'customer', october(23, 6, 30))  # a new chat at 06:30
record('b', 'customer', october(23, 6, 31))  # same wait: one wait, two customer messages
record('b', 'ai', october(23, 6, 31, 40))  # A.I. 100 s after the first message, still rest time
record('c', 'customer', october(24, 14))  # a new chat in the afternoon
record('c', 'ai', october(24, 14, 0, 30))  # A.I. in 30 s, during working hours
record('c', 'customer', october(24, 15))
record('c', 'human', october(24, 15, 30))  # the owner half an hour later
record('g', 'customer', october(25, 20), chat_type='group')  # a group is never a new customer
record('g', 'ai', october(25, 21, 30), chat_type='group')  # 21:30 already counts as rest time

week = conversations.insights(october(20, 0), october(27, 0))
check(
    'counts: A.I., owner, customer messages',
    (week['ai'], week['human'], week['customer']) == (4, 2, 7),
    week,
)
check(
    "the A.I.'s typical first-answer wait is the median of its waits (20, 30, 100 s and the group's 90 min)",
    week['waits_ai'] == 4 and week['wait_ai'] == (30 + 100) / 2,
    (week['wait_ai'], week['waits_ai']),
)
check(
    "the owner's typical first-answer wait (10 and 30 minutes)",
    week['waits_human'] == 2 and week['wait_human'] == 1200.0,
    (week['wait_human'], week['waits_human']),
)
check(
    'A.I. answers while the owner rests: 23:00, 06:31 and 21:30, not 14:00',
    week['ai_rest'] == 3,
    week['ai_rest'],
)
check('chats a customer wrote in, old ones included', week['chats'] == 5, week['chats'])
check(
    'new chats: private ones whose first message is in the period, not the old one, not the group',
    week['new_chats'] == 3,
    week['new_chats'],
)
per_hour = week['hours']
EXPECTED_HOURS = {6: 2, 23: 1, 9: 1, 14: 1, 15: 1, 20: 1}
check(
    "customer messages per hour, in the brain's time zone",
    len(per_hour) == 24
    and all(per_hour[hour] == count for hour, count in EXPECTED_HOURS.items())
    and sum(per_hour) == 7,
    per_hour,
)
check(
    "the old average stays for the 'before' comparison",
    week['waits'] == 6 and week['wait_avg'] is not None,
    week,
)
quiet = conversations.insights(october(2, 0), october(3, 0))
check(
    'an empty period: zeros and no medians',
    quiet['ai'] == 0
    and quiet['wait_ai'] is None
    and quiet['wait_human'] is None
    and quiet['ai_rest'] == 0
    and quiet['chats'] == 0
    and quiet['new_chats'] == 0
    and sum(quiet['hours']) == 0,
    quiet,
)
check('rest hours are 21:00 to 07:00', (conversations.NGHI_TU, conversations.NGHI_DEN) == (21, 7))

# A second account whose chats are mostly answered by hand must not pull down the first
# account's A.I. share.
record('x', 'customer', october(22, 10), account='acc2')
record('x', 'human', october(22, 10, 1), account='acc2')
record('x', 'human', october(22, 10, 2), account='acc2')
record('y', 'customer', october(23, 11), account='acc2')
record('y', 'ai', october(23, 11, 0, 10), account='acc2')
combined = conversations.insights(october(20, 0), october(27, 0))
totals = (combined['ai'], combined['human'], combined['customer'])
check("every account together: both accounts' answers", totals == (5, 4, 9), totals)
check(
    'per account: each account its own A.I., hand and customer counts',
    combined['by_account'].get('telegram:acc1') == {'customer': 7, 'ai': 4, 'human': 2}
    and combined['by_account'].get('telegram:acc2') == {'customer': 2, 'ai': 1, 'human': 2},
    combined['by_account'],
)
second = conversations.insights(october(20, 0), october(27, 0), 'telegram:acc2')
second_counts = (
    second['ai'],
    second['human'],
    second['customer'],
    second['chats'],
    second['new_chats'],
)
check(
    'one account: only its messages, chats, new chats and waits',
    second_counts == (1, 2, 2, 2, 2)
    and second['waits_human'] == 1
    and second['waits_ai'] == 1
    and list(second['by_account']) == ['telegram:acc2'],
    (*second_counts, second['by_account']),
)
check(
    'the account picker lists every inbox account by name',
    {account['id'] for account in conversations.stats_accounts()}
    >= {'telegram:acc1', 'telegram:acc2'},
)

print()
if failures:
    raise SystemExit(f'FAIL {len(failures)}: ' + '; '.join(failures[:5]))
print('TẤT CẢ PASS')
