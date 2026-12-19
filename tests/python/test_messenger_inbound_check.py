"""Messenger: customer messages that never arrive in Naota while the checklist still shows green.

    python tests/run.py messenger_inbound_check      (offline: Graph is faked, the inbox is a temp store)

Where this came from: two customer DMs were visible in the Page inbox but never in Naota, and
`messenger_check` still passed, because the checklist only looked at settings and `DeliveryWatch`
only sees the Page's own echoes. What is covered now:

  1. `standby` events (the chat is held by another app or by the Page inbox) are no longer thrown
     away. The customer's message is filed in the inbox without a bot turn, the Page's echo is
     stored as a staff message, the bot card explains why, and both the Page and the app webhook
     subscribe to `standby` (optional, never at the expense of `messages`).
  2. A webhook that arrives an hour or more after the customer wrote is filed, not answered. A
     message already in the inbox (Meta resending it after a restart) is not answered twice.
  3. `inbound_check` reads the Page's own inbox and goes red when it holds customer messages Naota
     never received. A message still in transit, one stored under its id, one a quiet wait merged
     into a later one, or a chat that was deleted does not count as missed. Repair files the missed
     ones in the inbox at their real time, unread, without a bot answer.
  4. If Meta cannot be reached when the bot starts, it retries instead of staying deaf until the
     next restart. Same after a Meta error, for as long as the bot is on, and the Page's messages
     are filed while it waits.
  5. A server clock running hours fast no longer turns every customer message into "late" (filed,
     never answered): arrival times are shifted onto Meta's clock, taken from the `Date` header of
     Graph responses. A genuine redelivery hours later is still filed, and an offset above 5
     minutes shows on the bot card and on the delivery row, asking for time sync (NTP).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time
from datetime import datetime, timezone

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-messenger-inbound-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402

import conversations  # noqa: E402
import messenger_bot as mb  # noqa: E402
import messenger_setup  # noqa: E402

failures = []


def check(name, ok, detail=''):
    tail = '' if ok else f'  [{detail}]'
    print(('ok   ' if ok else 'FAIL ') + name + tail)
    if not ok:
        failures.append(name)


PAGE_ID = '1234567890123'
ACCOUNT = 'acc-inbound'
PAGE_TOKEN = 'EAA' + 'x' * 60
APP_SECRET = 'a' * 32
CUSTOMERS = [f'2400000000030{n}' for n in range(1, 6)]
DASHES = (chr(0x2014), chr(0x2013))
HOUR = 3600


class BotRig:
    """A MessengerBot with Graph and dispatch stubbed, recording what it would have done."""

    def __init__(self, account_id=ACCOUNT):
        self.answered = []  # (text, meta) handed to the answer function
        self.dispatched = []  # (chat, text) that would have produced a bot reply
        self.staff = []  # (kind, payload) staff events
        creds = {'page_id': PAGE_ID, 'access_token': PAGE_TOKEN, 'app_secret': APP_SECRET}
        self.bot = mb.MessengerBot(
            creds, '', self._answer, giau_trang_thai=True, event_fn=self._staff_event
        )
        self.bot.account_id = account_id
        self.bot._name_of = self._name_of
        self.bot._post_json = self._post_json
        self.bot._client = object()
        self.bot._dispatch = self._dispatch

    async def _answer(self, text, meta, progress):
        self.answered.append((text, dict(meta)))
        return {'text': '', 'files': [], 'im_lang': True}

    async def _name_of(self, client, psid, instagram=False):
        return 'Khách'

    async def _post_json(self, client, path, payload):
        return {'ok': True}

    async def _staff_event(self, kind, payload):
        self.staff.append((kind, payload))

    async def _dispatch(self, client, chat, text, meta=None):
        self.dispatched.append((chat, text))

    def only_filed(self, text):
        """Exactly one message was filed (log only) with this text, and nothing was answered."""
        return (
            len(self.answered) == 1
            and self.answered[0][1].get('log_only') is True
            and self.answered[0][0] == text
            and self.dispatched == []
        )


def customer_event(psid, mid, text='alo shop', ts=None):
    sent_at = ts or time.time()
    return {
        'sender': {'id': psid},
        'recipient': {'id': PAGE_ID},
        'timestamp': int(sent_at * 1000),
        'message': {'mid': mid, 'text': text},
    }


def page_echo(customer, mid, text):
    return {
        'sender': {'id': PAGE_ID},
        'recipient': {'id': customer},
        'timestamp': int(time.time() * 1000),
        'message': {'mid': mid, 'is_echo': True, 'text': text},
    }


def store_customer_message(chat_id, mid, text, **extra):
    conversations.ghi_su_kien(
        {
            'channel': 'messenger',
            'account_id': ACCOUNT,
            'external_chat_id': chat_id,
            'sender_type': 'customer',
            'sender_id': chat_id,
            'text': text,
            'external_message_id': mid,
            **extra,
        }
    )


async def settle(condition):
    for _attempt in range(200):
        if condition():
            return
        await asyncio.sleep(0.01)


class patched:
    """Set attributes on an object for the duration of a with block, then put the old values back."""

    def __init__(self, target, **values):
        self.target = target
        self.values = values
        self.saved = {}

    def __enter__(self):
        for name, value in self.values.items():
            self.saved[name] = getattr(self.target, name)
            setattr(self.target, name, value)
        return self

    def __exit__(self, *exc):
        for name, value in self.saved.items():
            setattr(self.target, name, value)
        return False


def staff_kinds(rig):
    return [kind for kind, _payload in rig.staff]


# ---- 1. standby events ----


async def deliver_standby():
    rig = BotRig()
    mb._REGISTRY[PAGE_ID] = rig.bot
    try:
        held_message = customer_event(CUSTOMERS[0], 'm.sb.1', 'cho em hỏi giá')
        echo = page_echo(CUSTOMERS[0], 'm.sb.echo', 'Dạ shop đây ạ')
        payload = {'object': 'page', 'entry': [{'id': PAGE_ID, 'standby': [held_message, echo]}]}
        accepted = await mb.handle_webhook(payload)
        await settle(lambda: rig.answered and rig.staff)
        await asyncio.sleep(0.02)
    finally:
        mb._REGISTRY.pop(PAGE_ID, None)
    return accepted, rig


accepted, rig = asyncio.run(deliver_standby())
card = rig.bot.loi_danh_tinh
check('a standby message is passed on instead of dropped', accepted == 2, accepted)
check(
    'it is filed in the inbox without a bot turn',
    rig.only_filed('cho em hỏi giá'),
    (rig.answered, rig.dispatched),
)
check(
    "the Page's standby echo is stored as a staff message",
    staff_kinds(rig) == ['staff_sent'],
    rig.staff,
)
check(
    'the bot card says another app is holding some chats',
    'Tin nhắn nâng cao' in card or 'Advanced messaging' in card,
    card,
)
check('the card note has no em dash or en dash', not any(dash in card for dash in DASHES), card)


async def subscribe_with_refused(refused_fields):
    requested = []

    def graph(request):
        fields = dict(request.url.params).get('subscribed_fields', '')
        requested.append(fields)
        if any(field in fields.split(',') for field in refused_fields):
            return httpx.Response(200, json={'error': {'code': 100, 'message': 'invalid field'}})
        return httpx.Response(200, json={'success': True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(graph)) as client:
        result = await mb.subscribe_page(client, PAGE_ID, PAGE_TOKEN)
    return result, requested


result, requested = asyncio.run(subscribe_with_refused(()))
check(
    'the Page subscribes to standby',
    result.get('ok') and 'standby' in requested[0].split(','),
    requested,
)
result, requested = asyncio.run(subscribe_with_refused(('standby',)))
check(
    'when standby is refused, messages, echoes and referrals are still subscribed',
    result.get('ok')
    and requested[-1] == 'messages,messaging_postbacks,message_echoes,messaging_referrals',
    (result, requested),
)

# ---- 2. Late and repeated webhooks ----


async def late_then_fresh():
    rig = BotRig()
    await rig.bot._on_event(
        customer_event(CUSTOMERS[1], 'm.late.1', 'còn hàng không', ts=time.time() - 3 * HOUR)
    )
    await rig.bot._on_event(customer_event(CUSTOMERS[1], 'm.fresh.1', 'alo', ts=time.time() - 30))
    return rig


rig = asyncio.run(late_then_fresh())
check(
    'a webhook three hours late is filed, not answered',
    [text for text, _meta in rig.answered] == ['còn hàng không']
    and rig.answered[0][1].get('log_only') is True,
    rig.answered,
)
check(
    'a fresh message is still answered', rig.dispatched == [(CUSTOMERS[1], 'alo')], rig.dispatched
)


async def resent_after_restart():
    store_customer_message(CUSTOMERS[2], 'm.dup.1', 'ship về Huế bao lâu')
    rig = BotRig()  # a fresh bot after a restart, so its `_seen` set is empty
    await rig.bot._on_event(customer_event(CUSTOMERS[2], 'm.dup.1', 'ship về Huế bao lâu'))
    return rig


rig = asyncio.run(resent_after_restart())
check(
    'after a restart, a message already in the inbox is not answered again',
    rig.answered == [] and rig.dispatched == [],
    (rig.answered, rig.dispatched),
)


async def owner_own_channel():
    rig = BotRig(account_id='')
    await rig.bot._on_event(
        customer_event(CUSTOMERS[3], 'm.own.late', 'cũ', ts=time.time() - 3 * HOUR)
    )
    await rig.bot._on_event(
        customer_event(CUSTOMERS[3], 'm.own.sb', 'giữ', ts=time.time()), standby=True
    )
    return rig


rig = asyncio.run(owner_own_channel())
check(
    "the owner's own channel still answers the owner when late, and never answers a standby message",
    rig.answered == [] and rig.dispatched == [(CUSTOMERS[3], 'cũ')],
    (rig.answered, rig.dispatched),
)

# ---- 3. inbound_check: the Page's inbox compared with Naota's ----
NOW = time.time()


def graph_time(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime('%Y-%m-%dT%H:%M:%S+0000')


def graph_conversation(index, messages):
    """One Graph conversation; messages are (mid, sender, sent_at, text)."""
    entries = [
        {
            'id': mid,
            'created_time': graph_time(sent_at),
            'message': text,
            'from': {'id': sender, 'name': 'Shop' if sender == PAGE_ID else 'Chị Lan'},
        }
        for mid, sender, sent_at, text in messages
    ]
    latest = max(sent_at for _mid, _sender, sent_at, _text in messages)
    return {'id': f't_{index}', 'updated_time': graph_time(latest), 'messages': {'data': entries}}


def fake_page_inbox(conversation_list, error=None):
    """Graph handler serving the Page's conversations; returns (handler, list of requests seen)."""
    requests = []

    def graph(request):
        path = request.url.path
        requests.append((path, dict(request.url.params)))
        if not path.endswith(f'/{PAGE_ID}/conversations'):
            return httpx.Response(404, json={'error': {'message': 'unexpected'}})
        if error:
            return httpx.Response(200, json={'error': {'code': 10, 'message': error}})
        data = [graph_conversation(i, messages) for i, messages in enumerate(conversation_list)]
        return httpx.Response(200, json={'data': data})

    return graph, requests


async def inbound(graph, repair=False):
    async with httpx.AsyncClient(transport=httpx.MockTransport(graph)) as client:
        return await messenger_setup.inbound_check(
            client, ACCOUNT, PAGE_ID, PAGE_TOKEN, APP_SECRET, repair=repair, now=NOW
        )


def run_inbound(conversation_list, **options):
    return asyncio.run(inbound(fake_page_inbox(conversation_list)[0], **options))


def missed_ids(result):
    return [message['id'] for message in result['missed']]


# Already in Naota's inbox: one message by its id, and one merged turn stored under the id of its
# last message.
store_customer_message(CUSTOMERS[3], 'm.k1', 'ok', created_at=NOW - 5 * HOUR)
store_customer_message(CUSTOMERS[4], 'm.g2', 'a\nb', created_at=NOW - 2 * HOUR + 20)
page_conversations = [
    [
        ('m.miss.1', CUSTOMERS[0], NOW - 3 * HOUR, 'giá bao nhiêu ạ'),
        ('m.page.1', PAGE_ID, NOW - 3 * HOUR + 60, 'Dạ'),
    ],
    [('m.miss.2', CUSTOMERS[1], NOW - 1 * HOUR, '')],  # a photo, so Graph has no text
    [('m.k1', CUSTOMERS[3], NOW - 5 * HOUR, 'ok')],  # stored under its own id
    [
        ('m.g1', CUSTOMERS[4], NOW - 2 * HOUR, 'a'),
        ('m.g2', CUSTOMERS[4], NOW - 2 * HOUR + 10, 'b'),
    ],  # merged into one turn
    [('m.new.1', CUSTOMERS[2], NOW - 60, 'vừa nhắn')],  # still in transit
    [('m.old.1', '24000000000399', NOW - 30 * HOUR, 'hôm kia')],  # outside the window
]
graph, graph_requests = fake_page_inbox(page_conversations)
result = asyncio.run(inbound(graph))
row = result['item']
first_params = graph_requests[0][1] if graph_requests else {}
check(
    "the check reads the Page's own Messenger inbox using the Page token",
    graph_requests
    and first_params.get('platform') == 'messenger'
    and first_params.get('access_token') == PAGE_TOKEN
    and first_params.get('appsecret_proof'),
    graph_requests[:1],
)
check(
    'two customer messages on the Page that Naota never got make the row red',
    row['id'] == 'inbound'
    and row['ok'] is False
    and missed_ids(result) == ['m.miss.1', 'm.miss.2'],
    (row, result['missed']),
)
check(
    'the row gives the count, and the fix mentions Repair and the likely causes',
    row['detail'].startswith('2 ') and 'pages_messaging' in row['fix'] and row['auto'] is True,
    row,
)
not_missed = {'m.page.1', 'm.k1', 'm.g1', 'm.g2', 'm.new.1', 'm.old.1'}
check(
    "the Page's own message, one stored by id, a merged turn, a fresh one and an old one are not misses",
    not not_missed & set(missed_ids(result)),
    result['missed'],
)

queued_rig = BotRig()
queued_rig.bot._seen.add('m.miss.2')
mb._REGISTRY[PAGE_ID] = queued_rig.bot
try:
    result = run_inbound(page_conversations)
finally:
    mb._REGISTRY.pop(PAGE_ID, None)
check(
    'a message the running bot has already received (still queued) is not a miss',
    missed_ids(result) == ['m.miss.1'],
    result['missed'],
)

result = run_inbound(page_conversations, repair=True)
check(
    'Repair files the missed messages in the inbox',
    result['caught_up'] == 2 and result['item']['ok'] is None,
    (result['caught_up'], result['item']),
)
recovered = conversations.tin_theo_id('messenger', ACCOUNT, CUSTOMERS[0], 'm.miss.1')
check(
    'it is filed at the time the customer wrote, as a customer message',
    recovered.get('sender_type') == 'customer'
    and abs(float(recovered.get('created_at') or 0) - (NOW - 3 * HOUR)) < 2
    and recovered.get('text') == 'giá bao nhiêu ạ',
    recovered,
)
photo = conversations.tin_theo_id('messenger', ACCOUNT, CUSTOMERS[1], 'm.miss.2')
check('a message without text still gets a line', bool(photo.get('text')), photo)
result = run_inbound(page_conversations)
check(
    'checked again: green, and the row shows the latest customer message Naota received',
    result['item']['ok'] is True and result['missed'] == [] and ':' in result['item']['detail'],
    result['item'],
)


async def webhook_after_repair():
    rig = BotRig()
    await rig.bot._on_event(
        customer_event(CUSTOMERS[0], 'm.miss.1', 'giá bao nhiêu ạ', ts=NOW - 3 * HOUR)
    )
    return rig


rig = asyncio.run(webhook_after_repair())
check(
    'when Meta finally delivers a message Repair already filed, the bot does not answer it',
    rig.answered == [] and rig.dispatched == [],
    (rig.answered, rig.dispatched),
)

DELETED_CHAT = '24000000000777'
store_customer_message(DELETED_CHAT, 'm.del.0', 'x', created_at=NOW - 9 * HOUR)
deleted_id = conversations.tin_theo_id('messenger', ACCOUNT, DELETED_CHAT, 'm.del.0')[
    'conversation_id'
]
conversations.delete_conversation(deleted_id)
result = run_inbound([[('m.del.1', DELETED_CHAT, NOW - 8 * HOUR, 'x')]])
check(
    'a chat the owner deleted is not a miss',
    result['item']['ok'] is True and result['missed'] == [],
    result,
)

refusing = fake_page_inbox(page_conversations, error='Requires pages_messaging permission')[0]
result = asyncio.run(inbound(refusing))
check(
    'Graph refusing the read gives a warning, never red',
    result['item']['ok'] is None and result['missed'] == [],
    result,
)


def unreachable_graph(request):
    raise httpx.ConnectError('no route')


result = asyncio.run(inbound(unreachable_graph))
check('Meta unreachable: a warning, never an exception', result['item']['ok'] is None, result)

# ---- 4. Meta unreachable at start ----


async def stub_subscribe(c, page_id, token):
    return {'ok': True, 'feed': True}


async def start_while_meta_unreachable():
    attempts = []

    async def whoami(c, page_id, token, secret=''):
        attempts.append(1)
        if len(attempts) == 1:
            return {'ok': False, 'net': True, 'error': 'Could not reach Meta'}
        return {'ok': True, 'username': PAGE_ID, 'bot_name': 'Shop'}

    with patched(mb, whoami=whoami, subscribe_page=stub_subscribe, START_RETRY_S=(0,)):
        bot = BotRig(account_id='').bot
        try:
            bot.start()
            await settle(lambda: PAGE_ID in mb.registered())
            return len(attempts), PAGE_ID in mb.registered(), bot.status
        finally:
            bot.stop()


attempt_count, listening, status = asyncio.run(start_while_meta_unreachable())
check(
    'Meta unreachable at start: the bot retries and ends up listening',
    attempt_count == 2 and listening and status == 'polling',
    (attempt_count, listening, status),
)

# ---- 4b. A Meta error at start no longer leaves the Page deaf ----
# Field report: from 01:20 one night three Pages stopped receiving customer messages while two others
# carried on, and Repair kept pulling in the missed ones. A start check that failed on a Meta error
# (as opposed to the network) used to end the bot for good: nothing registered for the Page, each
# webhook dropped with a single log line, until the next restart.


async def start_after_meta_errors():
    attempts = []
    retry_waits = []
    waiting_flags = []
    real_sleep = asyncio.sleep

    async def whoami(c, page_id, token, secret=''):
        attempts.append(1)
        if len(attempts) <= 3:
            return {'ok': False, 'error': '(4) Application request limit reached'}
        return {'ok': True, 'username': PAGE_ID, 'bot_name': 'Shop'}

    async def instant_sleep(seconds):
        if seconds:
            retry_waits.append(seconds)
        await real_sleep(0)

    with patched(mb, whoami=whoami, subscribe_page=stub_subscribe, START_RETRY_S=(5, 7)):
        bot = BotRig().bot

        def now_listening():
            if PAGE_ID in mb.registered():
                return True
            waiting_flags.append(mb._WAITING.get(PAGE_ID) is bot)
            return False

        try:
            with patched(mb.asyncio, sleep=instant_sleep):
                bot.start()
                await settle(now_listening)
                return (
                    len(attempts),
                    retry_waits,
                    PAGE_ID in mb.registered(),
                    bot.status,
                    any(waiting_flags),
                    PAGE_ID in mb._WAITING,
                )
        finally:
            bot.stop()


attempt_count, retry_waits, listening, status, was_waiting, still_waiting = asyncio.run(
    start_after_meta_errors()
)
check(
    'a Meta error at start: the bot retries and ends up listening',
    attempt_count == 4 and listening and status == 'polling',
    (attempt_count, listening, status),
)
check(
    'after the last step it keeps retrying at the longest delay',
    [wait for wait in retry_waits if wait in (5, 7)] == [5, 7, 7],
    retry_waits,
)
check(
    'marked as waiting while it retries, and no longer once it listens',
    was_waiting and not still_waiting,
    (was_waiting, still_waiting),
)


async def deliver_while_starting():
    rig = BotRig()
    mb._WAITING[PAGE_ID] = rig.bot
    try:
        read_receipt = {
            'sender': {'id': CUSTOMERS[4]},
            'recipient': {'id': PAGE_ID},
            'read': {'watermark': 1},
        }
        events = [
            customer_event(CUSTOMERS[4], 'm.wait.1', 'shop còn hàng không'),
            page_echo(CUSTOMERS[4], 'm.wait.echo', 'Dạ shop nghe ạ'),
            read_receipt,
        ]
        accepted = await mb.handle_webhook(
            {'object': 'page', 'entry': [{'id': PAGE_ID, 'messaging': events}]}
        )
        await settle(lambda: rig.answered and rig.staff)
        await asyncio.sleep(0.02)
    finally:
        mb._WAITING.pop(PAGE_ID, None)
    return accepted, rig


accepted, rig = asyncio.run(deliver_while_starting())
card = rig.bot.loi_danh_tinh
check(
    'a message for a Page whose bot is still starting is passed on, not dropped',
    accepted == 2,
    accepted,
)
check(
    'it is filed in the inbox without a bot turn',
    rig.only_filed('shop còn hàng không'),
    (rig.answered, rig.dispatched),
)
check(
    "the Page's own message is still stored as staff", staff_kinds(rig) == ['staff_sent'], rig.staff
)
check(
    "there is no 'another app holds the chat' note for it",
    'Advanced messaging' not in card and 'nâng cao' not in card,
    card,
)


async def foreign_app_secret():
    attempts = []

    async def whoami(c, page_id, token, secret=''):
        attempts.append(1)
        return {'ok': False, 'config': True, 'error': 'App secret'}

    with patched(mb, whoami=whoami, START_RETRY_S=(0,)):
        bot = BotRig().bot
        try:
            bot.start()
            await settle(lambda: bot._task.done())
            return len(attempts), bot._task.done(), PAGE_ID in mb._WAITING
        finally:
            bot.stop()


attempt_count, finished, waiting = asyncio.run(foreign_app_secret())
check(
    'an App secret from a different app stops right away (only the owner can fix that)',
    attempt_count == 1 and finished and not waiting,
    (attempt_count, finished, waiting),
)
stopped_bot = BotRig().bot
mb._WAITING[PAGE_ID] = stopped_bot
stopped_bot.stop()
check('turning the bot off ends its wait', PAGE_ID not in mb._WAITING)

# ---- 5. The server clock compared with Meta's ----
from email.utils import formatdate  # noqa: E402

CLOCK_OFFSET = 2 * HOUR


def forget_clock_readings():
    clock = getattr(mb, 'META_CLOCK', None)
    if clock is not None:
        clock.samples.clear()


def stamped_graph(meta_now, body):
    """Graph handler whose answers carry Meta's clock reading `meta_now` in the Date header."""

    def graph(request):
        return httpx.Response(200, json=body, headers={'Date': formatdate(meta_now, usegmt=True)})

    return graph


async def take_reading(meta_now):
    """The whoami call the bot makes at start, which also records Meta's clock."""
    transport = httpx.MockTransport(stamped_graph(meta_now, {'id': PAGE_ID, 'name': 'Shop'}))
    async with httpx.AsyncClient(transport=transport) as client:
        return await mb.whoami(client, PAGE_ID, PAGE_TOKEN, APP_SECRET)


async def clock_ahead_by(offset):
    """Server clock `offset` seconds fast, so Meta reads `time.time() - offset`."""
    forget_clock_readings()
    meta_now = time.time() - offset
    identity = await take_reading(meta_now)
    rig = BotRig()
    await rig.bot._on_event(
        customer_event(CUSTOMERS[0], f'm.skew.{offset}', 'còn size M không', ts=meta_now - 30)
    )
    rig.bot._show_notes()
    return identity, rig


identity, rig = asyncio.run(clock_ahead_by(CLOCK_OFFSET))
card = rig.bot.loi_danh_tinh
check(
    'server clock two hours fast: a fresh customer message is answered, not filed as late',
    identity.get('ok')
    and rig.dispatched == [(CUSTOMERS[0], 'còn size M không')]
    and rig.answered == [],
    (identity, rig.answered, rig.dispatched),
)
check(
    'the bot card says the server clock is about two hours off and asks for time sync',
    'NTP' in card and ('2 tiếng' in card or '2 hours' in card),
    card,
)
check('the clock note has no em dash or en dash', not any(dash in card for dash in DASHES), card)
identity, rig = asyncio.run(clock_ahead_by(-CLOCK_OFFSET))
card = rig.bot.loi_danh_tinh
check(
    'server clock two hours slow: a fresh message is answered, and the card mentions it',
    rig.dispatched == [(CUSTOMERS[0], 'còn size M không')] and 'NTP' in card,
    (rig.dispatched, card),
)


async def genuine_redelivery():
    """Correct clock (Meta's Date agrees) and a message Meta delivers two hours after it was written."""
    forget_clock_readings()
    await take_reading(time.time())
    rig = BotRig()
    await rig.bot._on_event(
        customer_event(CUSTOMERS[1], 'm.redeliver.1', 'shop ơi', ts=time.time() - CLOCK_OFFSET)
    )
    rig.bot._show_notes()
    return rig


rig = asyncio.run(genuine_redelivery())
check(
    'correct clock and a real redelivery two hours late: filed, not answered',
    [text for text, _meta in rig.answered] == ['shop ơi']
    and rig.answered[0][1].get('log_only') is True
    and rig.dispatched == [],
    (rig.answered, rig.dispatched),
)
check(
    'a correct clock shows no clock note', 'NTP' not in rig.bot.loi_danh_tinh, rig.bot.loi_danh_tinh
)


async def outdated_reading():
    """No recent reading and the server clock has since jumped two hours ahead: a message that looks
    late triggers a fresh Graph reading before it is judged."""
    forget_clock_readings()
    meta_now = time.time() - CLOCK_OFFSET
    rig = BotRig()
    paths_read = []
    stamped = stamped_graph(meta_now, {'id': PAGE_ID})

    def graph(request):
        paths_read.append(request.url.path)
        return stamped(request)

    rig.bot._client = httpx.AsyncClient(transport=httpx.MockTransport(graph))
    try:
        await rig.bot._on_event(customer_event(CUSTOMERS[2], 'm.stale.1', 'alo', ts=meta_now - 30))
        await rig.bot._on_event(
            customer_event(CUSTOMERS[2], 'm.stale.2', 'alo nữa', ts=meta_now - 20)
        )
    finally:
        await rig.bot._client.aclose()
    return paths_read, rig


paths_read, rig = asyncio.run(outdated_reading())
check(
    'no recent reading: a single Graph read sets the clock, and both messages are answered',
    paths_read == [f'/{mb.GRAPH_VERSION}/{PAGE_ID}']
    and [text for _chat, text in rig.dispatched] == ['alo', 'alo nữa']
    and rig.answered == [],
    (paths_read, rig.answered, rig.dispatched),
)


async def delivery_check_with_offset(offset):
    forget_clock_readings()
    transport = httpx.MockTransport(stamped_graph(NOW - offset, {'data': []}))
    async with httpx.AsyncClient(transport=transport) as client:
        return await messenger_setup.inbound_check(
            client, ACCOUNT, PAGE_ID, PAGE_TOKEN, APP_SECRET, now=NOW
        )


row = asyncio.run(delivery_check_with_offset(CLOCK_OFFSET))['item']
check(
    'the delivery check reads the clock from the Page inbox response and warns about it',
    row['ok'] is None and 'NTP' in row['detail'] and 'NTP' in row['fix'],
    row,
)
row = asyncio.run(delivery_check_with_offset(2))['item']
check(
    'a clock a few seconds off is not a warning',
    row['ok'] is True and 'NTP' not in row['detail'],
    row,
)
forget_clock_readings()

print()
print('ALL OK' if not failures else f'{len(failures)} FAILED: {failures}')
sys.exit(1 if failures else 0)
