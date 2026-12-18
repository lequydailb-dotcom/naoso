"""Telegram parity audit (2026-11-20): the gaps the Telegram gateway had next to Slack, WhatsApp
and Messenger.

    python tests/run.py telegram_parity      (no network: the Bot API is faked)

Pinned here, roughly in the order a customer would notice them:
  1. In a forum group the reply lands in the TOPIC the question came from, quoting it in groups.
  2. An album (several photos sent together) gets ONE turn, not one per photo.
  3. Location, venue, contact, sticker and poll reach the bot instead of vanishing.
  4. A 429 waits for Telegram's `retry_after` and resends; long replies split on paragraph breaks.
  5. An .mp4 is sent with sendVideo.
  6. A video the gateway saved (`video_path`) is only watched when it lives inside the bot's brain.
"""

from _paths import SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-tgparity-'))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import telegram_bot as tb  # noqa: E402
import bot_gateway  # noqa: E402

# Several checks look at the tool trail and the status message, which only appear while the
# owner's switch (settings.chat.tool_trace, off by default) is on.
bot_gateway.set_trace_source(lambda: True)

GROUP_CHAT = '-100'
QUESTION_ID = 501
ASKED_TOPIC = 42

failures = []


def check(name, cond, detail=''):
    shown = f'  [{detail}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        failures.append(name)


class FakeResponse:
    def __init__(self, body, code=200):
        self._body = body
        self.status_code = code
        self.content = b'x'
        self.text = str(body)

    def json(self):
        return self._body


class RecordingBotApi:
    """Stands in for the HTTP client: logs each Bot API call and answers ok with message id 77.
    With throttled_calls=N the first N calls get a 429 instead."""

    def __init__(self, throttled_calls=0):
        self.calls = []
        self.throttled_calls = throttled_calls

    async def post(self, url, json=None, data=None, files=None, **_):
        method = url.rsplit('/', 1)[-1]
        self.calls.append((method, json if json is not None else data, files))
        if self.throttled_calls > 0:
            self.throttled_calls -= 1
            body = {'ok': False, 'error_code': 429, 'parameters': {'retry_after': 3}}
            return FakeResponse(body, 429)
        return FakeResponse({'ok': True, 'result': {'message_id': 77}})

    async def get(self, *a, **k):
        return FakeResponse({'ok': True, 'result': {}})

    def payloads(self, method):
        return [payload for name, payload, _ in self.calls if name == method]


def bot_answering(reply_text, **kwargs):
    async def answer(text, meta, progress):
        return {'text': reply_text}

    return tb.TelegramBot('tok', '', answer, **kwargs)


# ------------------------------------------------------------------
# 1. Forum topics and quoting
# ------------------------------------------------------------------
async def turn_in_topic(human_mode):
    bot = bot_answering('Dạ có ạ', giau_trang_thai=human_mode)
    api = RecordingBotApi()
    meta = {
        'chat_id': GROUP_CHAT,
        'chat_type': 'supergroup',
        'message_id': QUESTION_ID,
        'thread_id': ASKED_TOPIC,
    }
    # Meanwhile a newer message arrived in a DIFFERENT topic of the same group.
    bot._topic[GROUP_CHAT] = 99
    await bot._handle_turn(api, GROUP_CHAT, 'còn size M không?', meta)
    return api


async def turn_in_private_chat():
    bot = bot_answering('ok', giau_trang_thai=True)
    api = RecordingBotApi()
    meta = {'chat_id': '55', 'chat_type': 'private', 'message_id': 3}
    await bot._handle_turn(api, '55', 'hi', meta)
    return api.payloads('sendMessage')


def quotes_question(payload):
    return payload.get('reply_parameters', {}).get('message_id') == QUESTION_ID


def check_topics_and_quotes():
    api = asyncio.run(turn_in_topic(True))
    sent = api.payloads('sendMessage')
    typing = api.payloads('sendChatAction')
    check(
        'human mode: the reply goes to the topic it was asked in, not the newer one',
        sent and all(p.get('message_thread_id') == ASKED_TOPIC for p in sent),
        sent,
    )
    check(
        'human mode: in a group the reply quotes the question',
        sent
        and quotes_question(sent[0])
        and sent[0]['reply_parameters'].get('allow_sending_without_reply') is True,
        sent,
    )
    check(
        'the typing indicator shows in that same topic',
        typing and typing[0].get('message_thread_id') == ASKED_TOPIC,
        typing,
    )

    sent = asyncio.run(turn_in_topic(False)).payloads('sendMessage')
    check(
        'owner mode: the status message quotes the question and the reply stays in the topic',
        len(sent) == 2
        and quotes_question(sent[0])
        and all(p.get('message_thread_id') == ASKED_TOPIC for p in sent)
        and 'reply_parameters' not in sent[1],
        sent,
    )

    sent = asyncio.run(turn_in_private_chat())
    check(
        'a private chat gets neither a quote nor a topic',
        sent and 'reply_parameters' not in sent[0] and 'message_thread_id' not in sent[0],
        sent,
    )

    bot = tb.TelegramBot('tok', '', None)
    group_message = {'message_id': 1, 'chat': {'id': -100, 'type': 'supergroup'}, 'from': {'id': 5}}
    meta = bot._build_meta(dict(group_message, message_thread_id=42, is_topic_message=True))
    check('meta keeps the topic of a topic message', meta.get('thread_id') == 42, meta)
    meta = bot._build_meta(dict(group_message, message_thread_id=9))
    check(
        'a reply thread in an ordinary supergroup is not a topic',
        meta.get('thread_id') is None,
        meta,
    )


# ------------------------------------------------------------------
# 2. An album becomes one turn
# ------------------------------------------------------------------
async def send_album():
    bot = tb.TelegramBot('tok', '', None)
    turns = []

    async def fake_ingest(client, msg):
        line = f'[photo {msg["message_id"]} downloaded]'
        return line + ('\n' + msg['caption'] if msg.get('caption') else '')

    async def fake_dispatch(client, chat, text, meta=None):
        turns.append((text, meta))

    bot._ingest_attachment = fake_ingest
    bot._dispatch = fake_dispatch
    saved_wait = tb.ALBUM_WAIT
    tb.ALBUM_WAIT = 0.05
    try:
        shared = {'chat': {'id': 7, 'type': 'private'}, 'from': {'id': 7}, 'media_group_id': 'g1'}
        first = dict(shared, message_id=1, photo=[{'file_id': 'a'}], caption='mẫu này còn không?')
        bot._album_add(None, '7', first)
        bot._album_add(None, '7', dict(shared, message_id=2, photo=[{'file_id': 'b'}]))
        bot._album_add(None, '7', dict(shared, message_id=3, photo=[{'file_id': 'c'}]))
        await asyncio.sleep(0.2)
    finally:
        tb.ALBUM_WAIT = saved_wait
    return turns


def check_album():
    turns = asyncio.run(send_album())
    check('three photos in one album make ONE turn', len(turns) == 1, turns)
    text = turns[0][0] if turns else ''
    check(
        'that turn holds every photo and the caption exactly once',
        all(f'photo {i}' in text for i in (1, 2, 3)) and text.count('mẫu này còn không?') == 1,
        text,
    )
    check(
        'the meta comes from the part carrying the caption',
        turns and turns[0][1].get('message_id') == 1,
        turns,
    )


# ------------------------------------------------------------------
# 3. Messages with neither text nor a file
# ------------------------------------------------------------------
async def ingest_contact():
    bot = tb.TelegramBot('tok', '', None)
    message = {
        'message_id': 1,
        'chat': {'id': 1},
        'contact': {'first_name': 'Lan', 'phone_number': '0901'},
    }
    return await bot._ingest_attachment(None, message)


def check_textless_messages():
    location = tb.other_text({'location': {'latitude': 10.7, 'longitude': 106.6}})
    check('location', location == '[location: 10.7, 106.6]')

    venue = tb.other_text(
        {
            'venue': {
                'location': {'latitude': 1, 'longitude': 2},
                'title': 'Shop',
                'address': '1 Lê Lợi',
            }
        }
    )
    check('a venue keeps its title and address', 'Shop - 1 Lê Lợi' in (venue or ''), venue)

    contact = tb.other_text({'contact': {'first_name': 'Lan', 'phone_number': '+8490111'}})
    check(
        'a contact keeps name and phone',
        'Lan' in (contact or '') and '+8490111' in contact,
        contact,
    )

    check('a sticker gives its emoji', '😂' in (tb.other_text({'sticker': {'emoji': '😂'}}) or ''))

    poll = tb.other_text(
        {'poll': {'question': 'Màu nào?', 'options': [{'text': 'Đỏ'}, {'text': 'Xanh'}]}}
    )
    check(
        'a poll keeps the question and options',
        'Màu nào?' in (poll or '') and 'Đỏ; Xanh' in poll,
        poll,
    )

    check('an unknown kind still gives None', tb.other_text({'dice': {'emoji': '🎲'}}) is None)
    check(
        'the gateway passes a contact on instead of dropping the turn',
        '0901' in (asyncio.run(ingest_contact()) or ''),
    )


# ------------------------------------------------------------------
# 4. Rate limits and splitting long replies
# ------------------------------------------------------------------
async def send_through_429():
    bot = tb.TelegramBot('tok', '', None)
    api = RecordingBotApi(throttled_calls=1)
    slept = []
    real_sleep = asyncio.sleep

    async def instant_sleep(seconds):
        slept.append(seconds)
        await real_sleep(0)

    tb.asyncio.sleep = instant_sleep
    try:
        await bot._send(api, '1', 'hello')
    finally:
        tb.asyncio.sleep = real_sleep
    return api.calls, slept


def check_rate_limit_and_chunks():
    calls, slept = asyncio.run(send_through_429())
    check(
        '429: waits retry_after, then resends the SAME Markdown message',
        slept == [3]
        and len(calls) == 2
        and all(c[1].get('parse_mode') == 'MarkdownV2' for c in calls),
        (calls, slept),
    )
    pieces = tb._chunks('Đoạn một **đậm**.\n\n' * 400)
    check(
        'a long reply is split under the size limit',
        all(len(p) <= tb.MAX_CHUNK for p in pieces) and len(pieces) > 1,
    )
    check(
        'splits fall on paragraph breaks, never inside **bold**',
        all(p.count('**') % 2 == 0 for p in pieces),
    )


# ------------------------------------------------------------------
# 5. A video file goes out as a video
# ------------------------------------------------------------------
async def send_mp4():
    clip = Path(tempfile.mkdtemp(prefix='tgv-')) / 'clip.mp4'
    clip.write_bytes(b'\x00' * 100)
    bot = tb.TelegramBot('tok', '1', None)
    api = RecordingBotApi()
    real_client = tb.httpx.AsyncClient

    class ClientReturningFake:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return api

        async def __aexit__(self, *a):
            return False

    tb.httpx.AsyncClient = ClientReturningFake
    try:
        sent, _error = await bot.send_file(str(clip), 'xem nè')
    finally:
        tb.httpx.AsyncClient = real_client
    return sent, [c[0] for c in api.calls]


def check_video_upload():
    sent, methods = asyncio.run(send_mp4())
    check('an .mp4 is sent with sendVideo', sent and methods == ['sendVideo'], (sent, methods))


# ------------------------------------------------------------------
# 6. A saved video is only watched from inside the bot's brain
# ------------------------------------------------------------------
def check_video_stays_in_brain():
    import chatbot_runtime as cr
    import video_vision as vv

    brain = Path(tempfile.mkdtemp(prefix='tg-brain-'))
    stray_video = Path(tempfile.mkdtemp(prefix='tg-out-')) / 'x.mp4'
    stray_video.write_bytes(b'0')
    frames, note = asyncio.run(
        cr.video_cho_bot({'chat_id': '1', 'video_path': str(stray_video)}, brain, {})
    )
    check(
        "a video outside the bot's brain is refused and the model hears it cannot see it",
        frames == [] and 'KHÔNG xem được' in note,
        note,
    )
    looked = asyncio.run(vv.look_file(str(brain / 'missing.mp4'), brain, 'm1'))
    check(
        'look_file on a missing file explains why instead of raising',
        looked['frames'] == [] and looked['why'],
        looked,
    )


check_topics_and_quotes()
check_album()
check_textless_messages()
check_rate_limit_and_chunks()
check_video_upload()
check_video_stays_in_brain()

print()
if failures:
    print(f'{len(failures)} FAIL:')
    for name in failures:
        print('  - ' + name)
    sys.exit(1)
print('OK - test_telegram_parity: all passed')
