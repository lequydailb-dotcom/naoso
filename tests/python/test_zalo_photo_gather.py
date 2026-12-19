"""In "Mọi tin" mode (reply_when = always) a group photo without words gets a turn of its own.

    python tests/run.py zalo_photo_gather      (offline)

Before, a bare group photo was only held for the sender's next text in every mode, so "Mọi tin"
silently ignored it. Now, in that mode only, photos one person posts in a row are gathered and given
to the bot as one turn after a PHOTO_GATHER_S pause. If the same person writes something first, the
text takes the photo with it and the gathered turn is cancelled, so the bot never answers twice. The
other modes behave as before (tests/python/test_zalo_anh_tron_nhom.py covers them).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-photo-gather-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channels.zalo_personal as zp  # noqa: E402
from channels.zalo_personal import Transport  # noqa: E402

failures = []


def check(name, cond, detail=''):
    print(('ok   ' if cond else 'FAIL ') + name + ('' if cond else f'  [{str(detail)[:300]}]'))
    if not cond:
        failures.append(name)


class PhotoMemory:
    """A stand-in reply policy that only notes which photos were kept for a later text."""

    def __init__(self):
        self.kept = []

    def nho_anh(self, meta):
        self.kept.append(meta)

    def prepare(self, text, meta):
        return None


def photo_in_group(number, sender='u7', **changes):
    url = f'https://f21-zpc.zdn.vn/jpg/p{number}.jpg'
    return {
        'chat_type': 'group',
        'message_type': 'image',
        'text': url,
        'external_chat_id': 'g1',
        'external_message_id': f'm{number}',
        'sender_id': sender,
        'sender_name': 'Lan',
        'sender_type': 'customer',
        'created_at': time.time(),
        'metadata': {'image_url': url},
        **changes,
    }


def new_transport(mode):
    memory = PhotoMemory()
    transport = Transport(
        'conn-1', [], lambda *a: None, policy=memory, cfg_fn=lambda: {'reply_when': mode}
    )
    return transport, memory


def record_gathered_turns(transport):
    """A gathered turn comes back through xu_ly; record it there instead of answering."""
    gathered = []

    async def record(event):
        gathered.append(event)

    transport.xu_ly = record
    return gathered


zp.PHOTO_GATHER_S = 0.05


async def post_photos(mode, photos):
    transport, memory = new_transport(mode)
    for photo in photos:
        await Transport.xu_ly(transport, photo)
    gathered = record_gathered_turns(transport)
    await asyncio.sleep(0.2)
    return transport, memory, gathered


def posted(mode, photos):
    return asyncio.run(post_photos(mode, photos))


def three_photos_one_turn():
    transport, memory, gathered = posted(
        'always', [photo_in_group(1), photo_in_group(2), photo_in_group(3)]
    )
    check('always: three bare photos give exactly one turn', len(gathered) == 1, gathered)
    meta = (gathered[0].get('metadata') or {}) if gathered else {}
    check(
        'always: that turn carries the count and the latest photo',
        meta.get('photo_batch') == 3 and meta.get('image_url', '').endswith('p3.jpg'),
        meta,
    )
    earlier = [(item['url'][-6:], item['msg']) for item in meta.get('more_images', [])]
    check(
        'always: it carries the earlier photos too',
        earlier == [('p1.jpg', 'm1'), ('p2.jpg', 'm2')],
        meta,
    )
    check(
        'always: each photo is still kept for a text that may come',
        len(memory.kept) == 3,
        memory.kept,
    )
    check('always: nothing is left waiting', transport._photo_batch == {}, transport._photo_batch)


def one_turn_per_person():
    _transport, _memory, gathered = posted(
        'always', [photo_in_group(1), photo_in_group(2, sender='u8'), photo_in_group(3)]
    )
    counts = sorted((event['sender_id'], event['metadata']['photo_batch']) for event in gathered)
    check('always: photos are gathered person by person', counts == [('u7', 2), ('u8', 1)], counts)


async def photos_then_text_from_u7():
    transport, _memory = new_transport('always')
    await Transport.xu_ly(transport, photo_in_group(1))
    await Transport.xu_ly(transport, photo_in_group(2, sender='u8'))
    # What xu_ly does once u7's text arrives; the source check after this proves that wiring.
    transport._drop_photo_batch('g1', 'u7')
    gathered = record_gathered_turns(transport)
    await asyncio.sleep(0.2)
    return gathered


CHANNEL_SOURCE = (SERVER / 'channels' / 'zalo_personal.py').read_text(encoding='utf-8')


def text_cancels_gathered_photos():
    gathered = asyncio.run(photos_then_text_from_u7())
    check(
        "always: a text from one person cancels that person's gathered photos only",
        [event['sender_id'] for event in gathered] == ['u8'],
        gathered,
    )
    check(
        'a group text from someone with gathered photos cancels them',
        'and self._photo_batch' in CHANNEL_SOURCE
        and "and not md0.get('photo_batch')" in CHANNEL_SOURCE
        and "self._drop_photo_batch(thread, ev.get('sender_id'))" in CHANNEL_SOURCE,
    )


def other_modes_only_keep():
    for mode in ('auto', 'mention', ''):
        label = mode or '(none)'
        transport, memory, gathered = posted(mode, [photo_in_group(1), photo_in_group(2)])
        check(
            f'mode {label}: bare photos get no turn',
            gathered == [] and transport._photo_batch == {},
            gathered,
        )
        check(f'mode {label}: the photo is kept all the same', len(memory.kept) == 2)


def own_and_stale_photos():
    import zalo_personal_channel as zc

    zc._ID_MINH['conn-1'] = {'uid': 'u-bot'}
    too_old = time.time() - zc.TUOI_TOI_DA - 5
    _transport, memory, gathered = posted(
        'always', [photo_in_group(1, sender='u-bot'), photo_in_group(2, created_at=too_old)]
    )
    check(
        "always: the bot's own photo and an old photo start no turn",
        gathered == [] and memory.kept == [],
        (gathered, memory.kept),
    )


three_photos_one_turn()
one_turn_per_person()
text_cancels_gathered_photos()
other_modes_only_keep()
own_and_stale_photos()
check(
    'the gathered turn tells the bot it is N photos with no words',
    "return f'[{pooled} ảnh, không kèm lời nhắn]', None" in CHANNEL_SOURCE
    and "'[Một ảnh, không kèm lời nhắn]'" in CHANNEL_SOURCE,
)

print()
if failures:
    print(f'FAIL - test_zalo_photo_gather: {len(failures)}')
    sys.exit(1)
print('OK - test_zalo_photo_gather: all pass')
