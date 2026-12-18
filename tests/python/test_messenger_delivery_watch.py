"""Messenger: notice when Meta only delivers messages from people who hold a role on the app.

    python tests/run.py messenger_delivery_watch      (offline: Graph and the inbox are faked)

Seen in the field: a Meta app lacking Advanced Access for pages_messaging. Naota still got
the Page's own echoes and messages from app or Page role holders, but ordinary customers
never came through, and a whole day passed before anyone noticed. What is covered:

  1. The heuristic (`DeliveryWatch`). Suspicious: within 24 hours the Page wrote to 3 or more
     people it never heard from while someone else's messages keep arriving, or nothing came
     in for 12+ hours while the Page kept writing. Not suspicious: only two silent people, or
     a Page that mostly writes to people who wrote first. Private replies to comments are
     excluded.
  2. Wiring. Echoes (`_on_staff`) and bot sends (`_send_one`) count as outgoing, `_on_event`
     as incoming. The warning appears on the bot card (`loi_danh_tinh`) beside the subscribe
     note and clears as soon as an ordinary customer writes.
  3. Customers the inbox heard from before a restart are excluded, the owner's personal
     Messenger channel is never watched, and a fault in the watch never loses a message.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-messenger-delivery-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_runtime  # noqa: E402
import conversations  # noqa: E402
import messenger_bot as mb  # noqa: E402

_failures = []


def expect(label, passed, note=''):
    print(('ok   ' if passed else 'FAIL ') + label + ('' if passed else f'  [{note}]'))
    if not passed:
        _failures.append(label)


HOUR = 3600
START = 1_800_000_000.0
PAGE_ID = '1234567890123'
TESTER = '24000000000001'  # holds a role on the app, so Meta delivers their messages
CUSTOMERS = ['24000000000101', '24000000000102', '24000000000103', '24000000000104']
FIRST_THREE = CUSTOMERS[:3]
PRIVATE_REPLY_RECIPIENT = '24000000000999'


def watch_from(*steps):
    """Build a DeliveryWatch started at START and replay (kind, psid, time) steps on it."""
    watch = mb.DeliveryWatch(now=START)
    for kind, psid, at in steps:
        getattr(watch, kind)(psid, at)
    return watch


def sends_to(people, first_at):
    """One outgoing message to each person, one second apart."""
    return [('sent', psid, first_at + offset) for offset, psid in enumerate(people)]


# ============================================================
# 1. The heuristic on its own
# ============================================================
healthy = watch_from(
    *[
        step
        for n, c in enumerate(FIRST_THREE)
        for step in (('inbound', c, START + n), ('sent', c, START + n + 1))
    ]
)
expect(
    'healthy Page: everyone the Page wrote to was heard first',
    healthy.suspects(START + 10) == [],
    healthy.suspects(START + 10),
)

tester_only = watch_from(
    ('inbound', TESTER, START), ('sent', TESTER, START + 1), *sends_to(FIRST_THREE, START + 10)
)
flagged = tester_only.suspects(START + 60)
expect(
    "only the tester's messages arrive: the 3 customers are suspects, newest first",
    flagged == list(reversed(FIRST_THREE)),
    flagged,
)

two_silent = watch_from(('inbound', TESTER, START), *sends_to(CUSTOMERS[:2], START + 1))
expect('two silent people are not enough', two_silent.suspects(START + 60) == [])

regulars = [f'2400000000020{n}' for n in range(5)]
mostly_replies = watch_from(
    *[
        step
        for n, p in enumerate(regulars)
        for step in (('inbound', p, START + n), ('sent', p, START + n + 1))
    ],
    *sends_to(FIRST_THREE, START + 20),
)
expect(
    'a Page that mostly writes to people it hears from is no warning',
    mostly_replies.suspects(START + 60) == [],
)

stale_sends = watch_from(('inbound', TESTER, START), *sends_to(FIRST_THREE, START + 1))
expect(
    'sends older than 24 hours drop out of the window',
    stale_sends.suspects(START + 25 * HOUR) == [],
)

# Nothing coming in at all.
silent_inbox = watch_from(*sends_to(FIRST_THREE, START + 13 * HOUR))
expect(
    'nothing in for 13 hours while the Page keeps writing: suspects',
    len(silent_inbox.suspects(START + 13 * HOUR + 10)) == 3,
)
just_started = watch_from(*sends_to(FIRST_THREE, START + 60))
expect(
    'nothing in yet, but the watch only started an hour ago: no suspects',
    just_started.suspects(START + HOUR) == [],
)
page_went_quiet = watch_from(*sends_to(FIRST_THREE, START + 60))
expect(
    'nothing in for 13 hours, but the Page stopped writing 12+ hours ago: no suspects',
    page_went_quiet.suspects(START + 13 * HOUR) == [],
)
# The tester's message lands more than 24 hours before the sends, so nothing "still arrives".
old_inbound = watch_from(
    ('inbound', TESTER, START + 30 * HOUR), *sends_to(FIRST_THREE, START + 55 * HOUR)
)
expect(
    'a message from more than 24 hours ago does not count as still arriving',
    len(old_inbound.suspects(START + 55 * HOUR + 10)) == 3 and old_inbound.inbound_at == {},
    old_inbound.inbound_at,
)

# Private replies to comments. The first echo arrives before the private-reply call returns.
private_replies = watch_from(
    ('inbound', TESTER, START),
    ('sent', CUSTOMERS[0], START + 1),
    ('exempt', CUSTOMERS[0], START + 2),
    ('sent', CUSTOMERS[0], START + 3),
    ('exempt', CUSTOMERS[1], START + 4),
    ('sent', CUSTOMERS[1], START + 5),
    ('sent', CUSTOMERS[2], START + 6),
)
expect(
    'private replies to commenters never count as missing messages',
    private_replies.suspects(START + 60) == [],
    private_replies.sent_at,
)

# Raising the warning, and what clears it.
warned = watch_from(('inbound', TESTER, START), *sends_to(FIRST_THREE, START + 1))
warned.warn()
expect(
    'the tester writing again does not end the warning',
    warned.inbound(TESTER, START + 10) is False and warned.warned,
)
expect(
    'a customer writing ends it',
    warned.inbound(CUSTOMERS[3], START + 11) is True and not warned.warned,
)
expect(
    'and starts over: earlier sends no longer count',
    warned.suspects(START + 12) == [] and warned.sent_at == {},
)

flooded = watch_from(
    *[('sent', str(10**13 + n), START + n) for n in range(mb.DELIVERY_MAX_IDS + 50)]
)
expect('memory stays bounded', len(flooded.sent_at) <= mb.DELIVERY_MAX_IDS, len(flooded.sent_at))

# ============================================================
# 2. The watch inside MessengerBot
# ============================================================
inbox_last_seen = {}  # psid -> when the inbox stored that customer's last message
conversations.last_customer_message_at = (
    lambda channel, account_id, chat: inbox_last_seen.get(chat) if channel == 'messenger' else None
)


def make_bot(account_id='acc-page'):
    """A Messenger bot with Graph calls faked; turns are silent so only the watch matters."""
    posted, staff_events = [], []

    async def fake_post(client, path, payload):
        posted.append((path, payload))
        return {'ok': True, 'message_id': 'm.out', 'recipient_id': PRIVATE_REPLY_RECIPIENT}

    async def fake_name_lookup(client, psid, instagram=False):
        return ''

    async def record_event(kind, tt):
        staff_events.append((kind, tt))

    bot = mb.MessengerBot(
        {'page_id': PAGE_ID, 'access_token': 'EAA' + 'x' * 60, 'app_secret': 'a' * 32},
        '',
        None,
        giau_trang_thai=True,
        event_fn=record_event,
        precheck_fn=lambda text, meta: {},
    )
    bot.account_id = account_id
    bot._post_json = fake_post
    bot._name_of = fake_name_lookup
    bot._client = object()
    bot.delivery = mb.DeliveryWatch(now=time.time() - 2 * HOUR)
    return bot, posted, staff_events


def customer_message(psid, mid, text='alo'):
    return {
        'sender': {'id': psid},
        'recipient': {'id': PAGE_ID},
        'timestamp': 1,
        'message': {'mid': mid, 'text': text},
    }


def page_echo(psid, mid, text='Dạ shop chào anh chị', tagged=False):
    message = {'mid': mid, 'is_echo': True, 'text': text}
    if tagged:
        message['metadata'] = mb.ECHO_TAG
    return {'sender': {'id': PAGE_ID}, 'recipient': {'id': psid}, 'message': message}


async def echo_to(bot, people, mid_prefix, tagged=False):
    for n, psid in enumerate(people):
        await bot._on_staff(page_echo(psid, f'{mid_prefix}{n}', tagged=tagged))


async def wait_until(condition):
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0.01)


async def run_wiring():
    bot, _, staff_events = make_bot()
    bot._subscribe_note = 'SUB'
    bot._show_notes()
    await bot._on_event(customer_message(TESTER, 'mid.t1'))
    await bot._send_one(None, TESTER, 'Dạ em chào anh')  # the bot answers the tester
    await echo_to(bot, FIRST_THREE, 'e')  # the Page's own automatic replies
    await wait_until(lambda: bool(bot.delivery_warning))
    snapshot = {
        'warning': bot.delivery_warning,
        'card': chatbot_runtime._trang_thai_poller(bot)['loi_danh_tinh'],
        'staff_events': len(staff_events),
        'sent': sorted(bot.delivery.sent_at),
    }
    await bot._on_event(customer_message(TESTER, 'mid.t2'))
    snapshot['after_tester'] = bot.delivery_warning
    await bot._on_event(customer_message(CUSTOMERS[0], 'mid.c1'))
    snapshot['after_customer'] = (bot.delivery_warning, bot.loi_danh_tinh)
    return snapshot


wired = asyncio.run(run_wiring())
warning_text = wired['warning']
expect(
    'echoes, bot sends and inbound messages reach the watch',
    wired['sent'] == sorted([TESTER] + FIRST_THREE),
    wired['sent'],
)
expect('echoes still reach the inbox as before', wired['staff_events'] == 3, wired['staff_events'])
expect(
    'the warning is set and names the fix',
    'pages_messaging' in warning_text and '5.3' in warning_text and '3' in warning_text,
    warning_text,
)
expect(
    'the bot card shows it next to the subscribe note',
    wired['card'].startswith('SUB ') and warning_text in wired['card'],
    wired['card'],
)
expect(
    'the tester writing again keeps the warning',
    wired['after_tester'] == warning_text,
    wired['after_tester'],
)
expect(
    "a customer's message clears it, the subscribe note stays",
    wired['after_customer'] == ('', 'SUB'),
    wired['after_customer'],
)
expect(
    'no em dash or en dash in the warning',
    not any(dash in warning_text for dash in '\u2014\u2013'),
    warning_text,
)


async def run_after_restart():
    # This customer wrote before Naota restarted: the inbox remembers them, the watch does not.
    inbox_last_seen.clear()
    inbox_last_seen[CUSTOMERS[0]] = START - 30 * HOUR
    bot, _, _ = make_bot()
    await bot._on_event(customer_message(TESTER, 'mid.r1'))
    await echo_to(bot, FIRST_THREE, 'r')
    raised = await bot._check_delivery()
    inbox_last_seen.clear()
    return raised, bot.delivery_warning, bot.delivery.warned


raised, warning_after_restart, still_warned = asyncio.run(run_after_restart())
expect(
    'a customer the inbox already heard from is ruled out (2 left: no warning)',
    raised is False and warning_after_restart == '' and not still_warned,
    (raised, warning_after_restart),
)


async def run_owner_channel():
    bot, _, _ = make_bot(account_id='')
    await bot._on_event(customer_message(TESTER, 'mid.o1'))
    await echo_to(bot, FIRST_THREE, 'o', tagged=True)
    await asyncio.sleep(0.05)
    return bot.delivery.sent_at, bot.delivery_warning


owner_sent, owner_warning = asyncio.run(run_owner_channel())
expect(
    "the owner's own Messenger channel is never watched",
    owner_sent == {} and owner_warning == '',
    (owner_sent, owner_warning),
)


async def run_private_reply():
    bot, _, _ = make_bot()
    reply = await bot.private_reply('123_456', 'Dạ em nhắn riêng anh nhé')
    return reply, dict(bot.delivery.exempt_at)


reply, exempted = asyncio.run(run_private_reply())
expect(
    'a private reply exempts its recipient',
    reply.get('ok') and PRIVATE_REPLY_RECIPIENT in exempted,
    (reply, exempted),
)


class ExplodingWatch:
    def sent(self, *args, **kwargs):
        raise RuntimeError('boom')

    inbound = sent


async def run_with_broken_watch():
    bot, _, staff_events = make_bot()
    bot.delivery = ExplodingWatch()
    await bot._on_staff(page_echo(CUSTOMERS[0], 'x1'))
    await bot._on_event(customer_message(TESTER, 'mid.x1'))
    send_result = await bot._send_one(None, TESTER, 'ok')
    return len(staff_events), send_result.get('ok'), await bot._check_delivery()


event_count, send_ok, check_result = asyncio.run(run_with_broken_watch())
expect(
    'a broken watch never costs a message',
    event_count == 1 and send_ok and check_result is False,
    (event_count, send_ok, check_result),
)

print()
print('ALL OK' if not _failures else f'{len(_failures)} FAILED: {_failures}')
sys.exit(1 if _failures else 0)
