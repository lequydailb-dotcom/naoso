"""A Zalo customer bot actually LOOKS at a photo it gets tagged on.

    python tests/run.py bot_xem_anh      (offline: httpx MockTransport, ChatGPT is faked)

What happened: someone tagged the bot "Naota An" on a photo in a group, and it replied that it
could only read the caption. There were two separate faults, and both are locked in here:
  1. THE LINK WAS LOST. The MCP turns a photo into `attachment: {url: content.href, ...}`
     (zalo-agent-cli 1.6.2), but `chuan_hoa_tin` copied only a handful of metadata keys, so the
     link never got to the inbox or to the bot.
  2. NO EYES. The bot was only told "this message has a photo you cannot see". Now the photo is
     stored in the bot's brain and handed to the bot's model; every failure (no link, not signed
     in, a bad link, an error) falls back to the old honest label.
Downloading follows the same safety rules as every other chat link fetch: https to a hostname,
each redirect hop checked BEFORE it is requested, a size limit, and image content only.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time
import types
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-bxa-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402

import chatbot_runtime as cr  # noqa: E402
import image_vision as iv  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal as zp  # noqa: E402

fails = []


def check(label, passed, detail=''):
    note = '  [' + str(detail) + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        fails.append(label)


JPEG_BYTES = b'\xff\xd8\xff\xe0' + b'x' * 200
PHOTO_URL = 'https://f21-zpc.zdn.vn/jpg/7316/abc.jpg'
CAPTION = '@Naota An đây em'

# 1. Normalising a real MCP photo message keeps the link.
ACCOUNT = {'id': 'zalo-1', 'label': 'Naota An'}
GROUP_NAMES = {'G1': {'name': 'Zoom | NAOTA', 'type': 'group'}}
PHOTO_MESSAGE = {
    'id': 'm1',
    'threadId': 'G1',
    'threadType': 'group',
    'senderId': '777',
    'senderName': 'Hoàng Ngọc Vương',
    'type': 'chat.photo',
    'text': CAPTION,
    'timestamp': int(time.time() * 1000),
    'attachment': {'type': 'chat.photo', 'url': PHOTO_URL, 'description': CAPTION},
}


def normalise(message, names=GROUP_NAMES):
    return zc.chuan_hoa_tin(ACCOUNT, message, names)


with_caption = normalise(PHOTO_MESSAGE)
check(
    'photo with caption: the link is kept in metadata',
    with_caption['message_type'] == 'image'
    and with_caption['metadata'].get('image_url') == PHOTO_URL,
    with_caption,
)
without_attachment = {key: value for key, value in PHOTO_MESSAGE.items() if key != 'attachment'}
bare_photo = normalise(without_attachment | {'id': 'm2', 'text': PHOTO_URL})
check(
    'bare photo (link as text, no attachment): the link is still found',
    bare_photo['metadata'].get('image_url') == PHOTO_URL,
    bare_photo['metadata'],
)
text_only = normalise(
    {
        'id': 'm3',
        'threadId': 'G1',
        'type': 'webchat',
        'text': 'xem https://x.vn/a.jpg nhé',
        'timestamp': PHOTO_MESSAGE['timestamp'],
    }
)
check(
    'a text message never gets an image link',
    'image_url' not in text_only['metadata'],
    text_only['metadata'],
)
plain_http = normalise(
    PHOTO_MESSAGE | {'id': 'm4', 'attachment': {'url': 'http://f21.zdn.vn/a.jpg'}, 'text': 'cap'}
)
check(
    'a plain http link is not kept',
    'image_url' not in plain_http['metadata'],
    plain_http['metadata'],
)

# 2. The link is handed to the bot (Transport.xu_ly, private chat).
bot_calls = []


async def capture_answer(text, meta, progress):
    bot_calls.append((text, dict(meta)))
    return {'im_lang': True}


transport = zp.Transport('zalo-1', [], capture_answer)
zc.chu_vua_nhan_tay = lambda conn_id, thread: False
private_photo = normalise(
    PHOTO_MESSAGE | {'threadId': 'U9', 'threadType': 'dm'},
    {'U9': {'name': 'Vương', 'type': 'user'}},
)
asyncio.run(transport.xu_ly(private_photo))
first_text, first_meta = bot_calls[0] if bot_calls else ('', {})
check(
    'the bot is called with the caption, co_anh and the link',
    bot_calls
    and first_text == CAPTION
    and first_meta.get('co_anh') is True
    and first_meta.get('image_url') == PHOTO_URL,
    bot_calls,
)

inbox_conversation = {
    'id': 1,
    'channel_account_id': 'zalo_personal:zalo-1',
    'external_chat_id': 'G1',
    'chat_type': 'group',
    'title': 'Zoom',
    'channel': 'zalo_personal',
}
inbox_photo = {
    'sender_id': '777',
    'sender_name': 'Vương',
    'external_message_id': 'm1',
    'created_at': 1.0,
    'message_type': 'image',
    'metadata': {'image_url': PHOTO_URL},
}
manual = cr.manual_meta(inbox_conversation, inbox_photo)
check(
    "owner's 'reply for me' from the inbox carries the link too",
    manual.get('co_anh') is True and manual.get('image_url') == PHOTO_URL,
    manual,
)

# 3. The photo joins the chat: stored in the bot's brain and returned as a path for the bot's own
#    model. ChatGPT no longer describes it; any failure falls back to the honest label.
brain_dir = Path(tempfile.mkdtemp(prefix='naota-bxa-brain-'))
zalo_attachments = brain_dir / 'attachments' / 'zalo'
cr._deps['brain_root'] = lambda b: str(brain_dir)
BOT_CONFIG = {'id': 'bot1', 'brain': 'Bot Brain'}
requested_urls = []


def fake_cdn(request):
    url = str(request.url)
    requested_urls.append(url)
    if 'redirect' in url:
        return httpx.Response(302, headers={'location': 'https://127.0.0.1/steal.jpg'})
    if 'big' in url:
        oversized = b'x' * (iv.image_gen.MAX_REF_BYTES + 10)
        return httpx.Response(200, headers={'content-type': 'image/jpeg'}, content=oversized)
    if 'html' in url:
        return httpx.Response(200, headers={'content-type': 'text/html'}, content=b'<html>')
    if 'gone' in url:
        return httpx.Response(404)
    return httpx.Response(200, headers={'content-type': 'image/jpeg'}, content=JPEG_BYTES)


mock_transport = httpx.MockTransport(fake_cdn)
iv.httpx = types.SimpleNamespace(
    AsyncClient=lambda **kw: httpx.AsyncClient(transport=mock_transport, **kw),
    Timeout=httpx.Timeout,
)
describe_calls = []


async def describe_should_not_run(*a, **k):
    describe_calls.append(a)
    return {'ok': True, 'text': 'x'}


iv.describe_images = describe_should_not_run
PHOTO_META = {'co_anh': True, 'image_url': PHOTO_URL, 'chat_id': 'G1', 'message_id': 'm1'}
HONEST_LABEL = cr._KEM_ANH
GROUP_TEXT = '[Hoàng Ngọc Vương] @Naota An đây em'


def look(meta, text=GROUP_TEXT):
    requested_urls.clear()
    return asyncio.run(cr.anh_cho_bot(text, meta, BOT_CONFIG))


text_out, photo_paths = look(PHOTO_META)
saved_files = list((zalo_attachments / 'G1').glob('m1.*'))
check(
    "the photo is saved into the bot's brain under attachments/zalo/<chat>",
    len(saved_files) == 1 and saved_files[0].read_bytes() == JPEG_BYTES,
    saved_files,
)
check(
    "the photo path is returned for the bot's own model, the caption kept as the text",
    photo_paths == [str(saved_files[0].resolve())] and text_out == GROUP_TEXT,
    (text_out, photo_paths),
)
check('no second model describes the photo (ChatGPT is not called)', describe_calls == [])
look(PHOTO_META)
check('the same message is not downloaded twice', requested_urls == [], requested_urls)

check('a text message is untouched', look({'chat_id': 'G1'}, 'xin chào') == ('xin chào', []))
text_out, photo_paths = look({'co_anh': True, 'chat_id': 'G1', 'message_id': 'm9'})
check(
    'no link: the honest label, no photo',
    text_out.startswith(HONEST_LABEL) and photo_paths == [],
)
for bad_kind in ('redirect', 'big', 'html', 'gone'):
    message_id = 'b-' + bad_kind
    text_out, photo_paths = look(
        PHOTO_META | {'message_id': message_id, 'image_url': f'https://f9.zdn.vn/{bad_kind}.jpg'}
    )
    check(
        f'bad link ({bad_kind}): the honest label, nothing saved, no internal request',
        text_out.startswith(HONEST_LABEL)
        and photo_paths == []
        and not list((zalo_attachments / 'G1').glob(f'{message_id}.*'))
        and not any('127.0.0.1' in url for url in requested_urls),
        requested_urls,
    )
text_out, photo_paths = look(
    PHOTO_META | {'message_id': 'h1', 'image_url': 'http://f9.zdn.vn/a.jpg'}
)
check(
    'http link refused before any request',
    text_out.startswith(HONEST_LABEL) and requested_urls == [] and photo_paths == [],
)
look(PHOTO_META | {'chat_id': '../../etc', 'message_id': '..\\x'})
attachments_root = zalo_attachments.resolve()
check(
    'chat and message ids cannot climb out of attachments/zalo',
    all(path.resolve().is_relative_to(attachments_root) for path in brain_dir.rglob('*.jpg')),
)

# 4. Both reply paths add the photo to the turn.
runtime_code = (SERVER / 'chatbot_runtime.py').read_text(encoding='utf-8')
check(
    "the live reply and the inbox 'reply for me' both attach the photos to the turn",
    "cfg['_anh']" in runtime_code
    and '= gan_nhan_anh(' not in runtime_code
    # Each one fetches the photo alongside the document lookup with asyncio.gather, in the inbox
    # turn as well as the live reply.
    and runtime_code.count("(prompt_text, cfg['_anh'])") == 2
    and runtime_code.count('= await asyncio.gather(') >= 2
    and 'anh_cho_bot(prompt_text, gan_anh_cho(bot_id, meta, text), cfg),' in runtime_code
    and 'anh_cho_bot(prompt_text, meta, cfg) if customer_said else without_media(),'
    in runtime_code,
)
for path in (Path(__file__), SERVER / 'image_vision.py'):
    check(f'no em dash in {path.name}', chr(0x2014) not in path.read_text(encoding='utf-8'))

if fails:
    print('\nFAIL - test_bot_xem_anh: ' + str(len(fails)) + ' lỗi: ' + ', '.join(fails))
    sys.exit(1)
print('\nOK - test_bot_xem_anh: tất cả pass')
