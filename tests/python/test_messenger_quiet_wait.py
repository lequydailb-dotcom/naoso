"""Several Messenger messages sent in a row, photo, voice or video included, get ONE reply.

    python tests/run.py messenger_quiet_wait      (no network: Graph, downloads and speech-to-text are faked)

People on Messenger tend to split one thought over several messages. Customer
bots already hold a private chat until it goes quiet (`bot_gateway.HangLuot`),
but that wait only counted messages that were ready. A photo still downloading,
or a voice note still being transcribed, missed the turn of the words typed
right after it and earned a second reply. A video link sat only in the meta of
its own message, so the merged turn dropped it. Personal Zalo already keeps all
of these together (`zalo_personal_channel.gop_tin`). This file pins down:

  1. a photo that downloads slower than the quiet wait, then words: one turn, photo first, words after;
  2. a voice note transcribed slower than the quiet wait, then words: one turn holding what was said;
  3. a video, then words: one turn that still carries the clip for the bot to watch;
  4. the turn uses the meta of the last message; a message that never arrives does not block the chat;
  5. the gateway helpers: a clip survives a meta merge, `arriving` counts up and clears."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-msg-quiet-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402

import bot_gateway  # noqa: E402
import messenger_bot  # noqa: E402

failed_labels = []


def expect(label, passed, note=''):
    print(('ok   ' if passed else 'FAIL ') + label + ('' if passed else f'  [{note}]'))
    if not passed:
        failed_labels.append(label)


PAGE_ID = '1234567890123'
PAGE_TOKEN = 'EAA' + 't' * 60
QUIET_SECONDS = 0.3
DOWNLOAD_DIR = tempfile.mkdtemp(prefix='naota-msg-dl-')
VIDEO_URL = 'https://video.example/c1.mp4'


def webhook_event(mid, sender='801', text='', attachment=None):
    """One Messenger webhook messaging entry, as Meta delivers it."""
    message = {'mid': mid}
    if text:
        message['text'] = text
    if attachment:
        message['attachments'] = [attachment]
    return {
        'sender': {'id': sender},
        'recipient': {'id': PAGE_ID},
        'timestamp': 1,
        'message': message,
    }


def attachment(kind, url):
    return {'type': kind, 'payload': {'url': url}}


def build_bot(turns, media_delay=0.0):
    """A MessengerBot with Graph, downloads and speech-to-text faked.
    Every turn the bot answers is appended to `turns` as (text, meta)."""

    async def record_turn(text, meta, progress):
        turns.append((text, dict(meta)))
        return {'text': 'ok'}

    async def slow_transcribe(data, name):
        await asyncio.sleep(media_delay)
        return {'ok': True, 'text': 'ship tới Đà Nẵng bao lâu'}

    bot = messenger_bot.MessengerBot(
        {'page_id': PAGE_ID, 'access_token': PAGE_TOKEN, 'app_secret': ''},
        '',
        record_turn,
        giau_trang_thai=True,
        download_dir=DOWNLOAD_DIR,
        stt_fn=slow_transcribe,
    )
    bot.account_id = 'acc1'
    bot.quiet_wait_fn = lambda chat, meta: QUIET_SECONDS
    bot._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={}))
    )

    async def graph_post(client, path, payload):
        return {'ok': True}

    async def customer_name(client, psid, instagram=False):
        return 'Cát Bụi'

    async def slow_download(client, url):
        await asyncio.sleep(media_delay)
        if 'broken' in url:
            raise RuntimeError('gone')
        return b'\xff\xd8\xff\xe0data', ('audio/mp4' if 'voice' in url else 'image/jpeg')

    bot._post_json = graph_post
    bot._name_of = customer_name
    bot._download = slow_download
    return bot


async def send_in_a_row(events, media_delay, gap=0.05, settle=0.7):
    """Feed the events like `handle_webhook` does (one task per event, `gap` seconds
    apart), wait for every turn to finish, and return (turns, leftover arriving marks)."""
    turns = []
    bot = build_bot(turns, media_delay)
    handlers = []
    for event in events:
        handlers.append(asyncio.create_task(bot._safe_event(event)))
        await asyncio.sleep(gap)
    await asyncio.gather(*handlers)
    await asyncio.sleep(settle)
    for running_turn in list(bot._current.values()):
        await running_turn
    leftover = dict(getattr(bot, '_arriving', {}))
    await bot._client.aclose()
    return turns, leftover


def play(events, media_delay, **timing):
    return asyncio.run(send_in_a_row(events, media_delay, **timing))


# ---- 1. A photo that is slow to download, then words ----
turns, leftover = play(
    [
        webhook_event('m1', attachment=attachment('image', 'https://scontent.example/p1.jpg')),
        webhook_event('m2', text='xem giúp em cái này'),
    ],
    media_delay=0.8,
)
expect(
    'a photo slower than the quiet wait and the words after it make ONE turn',
    len(turns) == 1,
    turns,
)
turn_text = turns[0][0] if turns else ''
expect(
    '...the photo is in it, before the words, as the customer sent them',
    ('downloaded to' in turn_text or 'đã tải về' in turn_text)
    and turn_text.rstrip().endswith('xem giúp em cái này'),
    turn_text,
)
expect(
    '...and the turn runs with the meta of the message sent last',
    turns and turns[0][1].get('message_id') == 'm2',
    turns and turns[0][1].get('message_id'),
)
expect('nothing is left counted as arriving', leftover == {}, leftover)

# ---- 2. A voice note that is slow to transcribe, then words ----
turns, _ = play(
    [
        webhook_event('v1', attachment=attachment('audio', 'https://cdn.example/voice1.mp4')),
        webhook_event('v2', text='nhanh giúp em nhé'),
    ],
    media_delay=0.8,
)
expect(
    'a voice message heard slower than the quiet wait joins the words after it',
    len(turns) == 1 and 'ship tới Đà Nẵng' in turns[0][0] and 'nhanh giúp em' in turns[0][0],
    turns,
)

# ---- 3. A video, then words ----
turns, _ = play(
    [
        webhook_event('c1', attachment=attachment('video', VIDEO_URL)),
        webhook_event('c2', text='máy kêu thế này là sao'),
    ],
    media_delay=0.0,
    gap=0.1,
)
expect('a video then words make one turn', len(turns) == 1, turns)
expect(
    '...that still carries the clip for the bot to watch',
    turns and turns[0][1].get('video_url') == VIDEO_URL,
    turns and turns[0][1],
)

# ---- 4. A message whose media never arrives must not block the chat ----
turns, leftover = play(
    [
        webhook_event('b1', text='chào shop'),
        webhook_event('b2', attachment=attachment('image', 'https://scontent.example/broken.jpg')),
    ],
    media_delay=0.1,
)
expect(
    'a photo whose download fails still lets the turn run, once',
    len(turns) == 1 and 'chào shop' in turns[0][0],
    turns,
)
expect('...and clears its arriving mark', leftover == {}, leftover)

# ---- 5. Gateway helpers on their own ----
merged = bot_gateway.merge_meta({'video_url': VIDEO_URL, 'message_id': '1'}, {'message_id': '2'})
expect(
    "merging metas keeps an earlier message's clip",
    merged.get('video_url') == VIDEO_URL and merged['message_id'] == '2',
    merged,
)
merged = bot_gateway.merge_meta({'video_path': '/a.mp4'}, {'video_path': '/b.mp4'})
expect('...and the newest clip wins', merged.get('video_path') == '/b.mp4', merged)

gateway = bot_gateway.HangLuot()
with gateway.arriving('u1'):
    with gateway.arriving('u1'):
        while_two_arrive = dict(gateway._arriving)
    while_one_arrives = dict(gateway._arriving)
expect(
    'arriving counts each message of a chat and clears when all are dispatched',
    while_two_arrive == {'u1': 2} and while_one_arrives == {'u1': 1} and gateway._arriving == {},
    (while_two_arrive, while_one_arrives, gateway._arriving),
)
expect(
    'sent_earlier compares only when both messages say when they arrived',
    bot_gateway.sent_earlier({'received_at': 1}, {'received_at': 2})
    and not bot_gateway.sent_earlier({}, {'received_at': 2})
    and not bot_gateway.sent_earlier({'received_at': 3}, {'received_at': 2}),
)

expect('no em dash in this file', chr(0x2014) not in open(__file__, encoding='utf-8').read())

if failed_labels:
    print(f'\n{len(failed_labels)} FAIL')
    sys.exit(1)
print('\nPASS')
