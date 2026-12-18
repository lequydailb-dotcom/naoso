"""Zalo groups: post a BARE photo, then call the bot, and the bot sees it every time.

    python tests/run.py zalo_anh_tron_nhom      (offline)

The bug: in Zalo groups the bot sometimes claimed it saw no photo. Speed was not the cause:
`Transport.xu_ly` discarded captionless photos at the very top, before the step that remembers
photos (which lives in precheck). So the most common pattern, a bare photo followed by "@bot xem
giúp", never worked, while a photo with a few words of caption did. Two more gaps came with it:
the self-judging mode answered an untagged "xem giúp ảnh trên" without passing the photo, and a
passing download error was never retried.

Pinned here:
  1. A bare group photo is REMEMBERED (through PolicyHooks.nho_anh), not answered, and costs no
     model turn; it runs before any await, so a photo arriving in the same read pass as the tag
     is stored before that turn needs it.
  2. The bot's own photos, stale photos and private-chat photos are not remembered.
  3. A bot turn ANSWERING that person (tagged or not) gets the remembered photo attached.
  4. A temporary download failure is retried exactly once; a permanent one (not an image) is not.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-anhtron-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_runtime as cr  # noqa: E402
import image_vision  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402
from channels.zalo_personal import Transport  # noqa: E402

failures = []


def check(name, cond, detail=''):
    print(('ok   ' if cond else 'FAIL ') + name + ('' if cond else f'  [{str(detail)[:300]}]'))
    if not cond:
        failures.append(name)


PHOTO_URL = 'https://f21-zpc.zdn.vn/jpg/abc.jpg'
PNG_HEADER = b'\x89PNG\r\n\x1a\n'


class RememberingPolicy:
    def __init__(self):
        self.remembered = []

    def nho_anh(self, meta):
        self.remembered.append(meta)

    def prepare(self, text, meta):
        raise AssertionError('ảnh trơn không được đi tới bộ phán xử')


bot_activity = []  # answer texts and precheck calls, in order


async def record_answer(text, meta, _progress):
    bot_activity.append(text)
    return {'text': 'x'}


def record_precheck(text, meta):
    bot_activity.append('precheck:' + text)


def handle_photo(**overrides):
    """Push one group photo through a fresh Transport; return what its policy remembered."""
    event = {
        'chat_type': 'group',
        'message_type': 'image',
        'text': PHOTO_URL,
        'external_chat_id': 'g1',
        'external_message_id': 'm1',
        'sender_id': 'u7',
        'sender_name': 'Lan',
        'created_at': time.time(),
        'metadata': {'image_url': PHOTO_URL},
    }
    event.update(overrides)
    policy = RememberingPolicy()
    transport = Transport('conn-1', [], record_answer, precheck_fn=record_precheck, policy=policy)
    asyncio.run(transport.xu_ly(event))
    return policy.remembered


# ---- 1. A bare group photo is remembered and not answered ----
remembered = handle_photo()
check(
    'a bare group photo is remembered',
    len(remembered) == 1
    and remembered[0]['image_url'].endswith('abc.jpg')
    and remembered[0]['user_id'] == 'u7'
    and remembered[0]['chat_id'] == 'g1',
    remembered,
)
check('a bare photo costs no answer turn and skips precheck', bot_activity == [], bot_activity)
check(
    'a bare photo given as [chat.photo] is remembered too',
    len(handle_photo(text='[chat.photo]')) == 1,
)

# ---- 2. Photos that are not remembered ----
zc._ID_MINH['conn-1'] = {'uid': 'u-bot'}
check("the bot account's own photo is not remembered", handle_photo(sender_id='u-bot') == [])
check(
    'a stale photo is not remembered',
    handle_photo(created_at=time.time() - zc.TUOI_TOI_DA - 5) == [],
)
check(
    'a private-chat photo is not remembered (nobody will call the bot later)',
    handle_photo(chat_type='private') == [],
)

# ---- 3. The answering turn gets the remembered photo ----
brain_dir = Path(tempfile.mkdtemp(prefix='naota-brain-anhtron-'))
cr.chatbot_store.get_bot = lambda b: {'brain': str(brain_dir), 'enabled': True}
cr._nhom_duoc_phep = lambda cfg, cid: True
cr._deps['brain_root'] = lambda b: brain_dir
LAN_IN_G1 = {'chat_id': 'g1', 'chat_type': 'group', 'user_id': 'u7'}


def remember(url, message_id):
    cr.PolicyHooks('bot1').nho_anh(
        dict(LAN_IN_G1, co_anh=True, image_url=url, message_id=message_id)
    )


def zdn(name):
    return f'https://f21-zpc.zdn.vn/jpg/{name}.jpg'


def attached(meta):
    return meta.get('_anh_cho_urls', [])


remember(PHOTO_URL, 'm1')
meta = cr.gan_anh_cho('bot1', dict(LAN_IN_G1, mentioned=True), '@bot xem giúp')
check(
    'calling the bot right after a bare photo: the turn has the photo',
    [a['url'][-7:] for a in attached(meta)] == ['abc.jpg'],
    meta,
)
remember(zdn('b'), 'm2')
meta = cr.gan_anh_cho('bot1', dict(LAN_IN_G1), 'xem giúp ảnh trên')
check(
    'self-judging mode answering an untagged line: the turn still has the photo',
    [a['url'][-5:] for a in attached(meta)] == ['b.jpg'],
    meta,
)
remember(zdn('c'), 'm3')
meta = cr.gan_anh_cho('bot1', dict(LAN_IN_G1, user_id='u8', mentioned=True), '@bot ?')
check(
    "SOMEONE ELSE calling the bot does not take this person's photo",
    '_anh_cho_urls' not in meta,
    meta,
)
cr._ANH_CHO.clear()

# ---- 3b. An album of bare photos then a tag: the turn gets EVERY photo, not only the last ----
for n in range(1, 4):
    remember(zdn(f'al{n}'), f'a{n}')
meta = cr.gan_anh_cho('bot1', dict(LAN_IN_G1, mentioned=True), '@bot cập nhật giúp')
check(
    'album then tag: all three photos, oldest first',
    [(a['url'][-7:], a['msg']) for a in attached(meta)]
    == [('al1.jpg', 'a1'), ('al2.jpg', 'a2'), ('al3.jpg', 'a3')],
    meta,
)
for n in range(1, 8):
    remember(zdn(f'b{n}'), f'b{n}')
meta = cr.gan_anh_cho('bot1', dict(LAN_IN_G1, mentioned=True), '@bot xem')
newest_allowed = [f'b{n}' for n in range(8 - cr.vision_input.MAX_IMAGES, 8)]
check(
    'a long album keeps the newest photos one turn can show',
    [a['msg'] for a in attached(meta)] == newest_allowed,
    meta,
)
remember(zdn('old'), 'o1')
for entry in cr._ANH_CHO[('bot1', 'g1', 'u7')]:
    entry['ts'] -= cr.ANH_CHO_GIAY + 1
remember(zdn('new'), 'n1')
meta = cr.gan_anh_cho('bot1', dict(LAN_IN_G1, mentioned=True), '@bot xem')
check(
    'a stale photo is not attached alongside a fresh one',
    [a['msg'] for a in attached(meta)] == ['n1'],
    meta,
)
remember(zdn('al9'), 'a9')
gathered_turn = dict(
    LAN_IN_G1,
    co_anh=True,
    image_url=zdn('al10'),
    message_id='a10',
    more_images=[{'url': zdn('al9'), 'msg': 'a9'}],
)
cr.gan_anh_cho('bot1', gathered_turn, '')
check(
    'a collected photo turn uses up the remembered photos (none shown twice)',
    ('bot1', 'g1', 'u7') not in cr._ANH_CHO,
)

# ---- 4. Retrying a download that failed for a passing reason ----
fetch_log = []


def write_png(folder, file_name):
    target = Path(folder)
    target.mkdir(parents=True, exist_ok=True)
    image_file = target / file_name
    image_file.write_bytes(PNG_HEADER)
    return str(image_file)


def fetch_failing_first(first_error):
    async def fetch(url, folder, msg):
        fetch_log.append(url)
        if len(fetch_log) == 1:
            return None, first_error
        return write_png(folder, 'x.png'), ''

    return fetch


async def fetch_named_by_message(url, folder, msg):
    fetch_log.append((url, msg))
    return write_png(folder, msg + '.png'), ''


async def no_wait(_seconds):
    return None


def photos_for_turn(text, meta):
    fetch_log.clear()
    _text, paths = asyncio.run(cr.anh_cho_bot(text, meta, {'brain': str(brain_dir)}))
    return paths


def single_photo(url, message_id, **extra):
    return dict(LAN_IN_G1, co_anh=True, image_url=url, message_id=message_id, **extra)


real_fetch = image_vision.fetch_image
real_sleep = cr.asyncio.sleep
try:
    cr.asyncio.sleep = no_wait
    image_vision.fetch_image = fetch_failing_first('tải ảnh lỗi: ReadTimeout: ')
    paths = photos_for_turn('@bot xem', single_photo('https://f1.zdn.vn/a.jpg', 'z9'))
    check(
        'temporary failure (timeout): retried once, then the photo arrives',
        len(fetch_log) == 2 and len(paths) == 1,
        (fetch_log, paths),
    )
    image_vision.fetch_image = fetch_failing_first('link không phải ảnh (text/html)')
    paths = photos_for_turn('@bot xem', single_photo('https://f1.zdn.vn/b.jpg', 'z8'))
    check(
        'permanent failure (not an image): no retry',
        len(fetch_log) == 1 and paths == [],
        (fetch_log, paths),
    )

    image_vision.fetch_image = fetch_named_by_message
    album = [{'url': f'https://f1.zdn.vn/al{n}.jpg', 'msg': f'al{n}'} for n in range(1, 4)]
    paths = photos_for_turn('@bot cập nhật', dict(LAN_IN_G1, _anh_cho_urls=album))
    check(
        'album then tag: the bot receives every photo in the album',
        [Path(p).stem for p in paths] == ['al1', 'al2', 'al3'],
        (fetch_log, paths),
    )
    paths = photos_for_turn(
        '', single_photo('https://f1.zdn.vn/g3.jpg', 'g3', more_images=album[:2])
    )
    check(
        'a turn carrying several photos of its own shows them all, its own photo last',
        [Path(p).stem for p in paths] == ['al1', 'al2', 'g3'],
        (fetch_log, paths),
    )
    unnamed = [{'url': f'https://f1.zdn.vn/n{n}.jpg', 'msg': ''} for n in range(2)]
    paths = photos_for_turn('@bot', dict(LAN_IN_G1, _anh_cho_urls=unnamed))
    check('photos without a message id never share a file', len(set(paths)) == 2, paths)
finally:
    image_vision.fetch_image = real_fetch
    cr.asyncio.sleep = real_sleep

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả xanh.')
