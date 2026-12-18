"""With "Mọi tin" (reply_when = always) a wordless group photo earns its own turn.

    python tests/run.py zalo_photo_gather      (no network)

Until now a bare photo in a group was only kept for the sender's next text, whatever the mode,
so "Mọi tin" let it slide. In that mode alone, the photos one person posts back to back are now
collected and handed to the bot as a single turn once they pause for PHOTO_GATHER_S. If that
person types something in the meantime, the text takes the photo along and the collected turn is
dropped, so the bot never replies twice. The other modes are unchanged
(tests/python/test_zalo_anh_tron_nhom.py covers them).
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


class RecordingPolicy:
    """Stands in for the reply policy; only remembers which photos were stashed for later."""

    def __init__(self):
        self.remembered = []

    def nho_anh(self, meta):
        self.remembered.append(meta)

    def prepare(self, text, meta):
        return None


def group_photo(n, sender='u7', **overrides):
    url = f'https://f21-zpc.zdn.vn/jpg/p{n}.jpg'
    event = {
        'chat_type': 'group',
        'message_type': 'image',
        'text': url,
        'external_chat_id': 'g1',
        'external_message_id': f'm{n}',
        'sender_id': sender,
        'sender_name': 'Lan',
        'sender_type': 'customer',
        'created_at': time.time(),
        'metadata': {'image_url': url},
    }
    event.update(overrides)
    return event


def build_transport(mode):
    policy = RecordingPolicy()
    transport = Transport(
        'conn-1', [], lambda *a: None, policy=policy, cfg_fn=lambda: {'reply_when': mode}
    )
    return transport, policy


def capture_turns(transport):
    """The collected turn re-enters xu_ly; swap that for a recorder instead of a real answer."""
    turns = []

    async def record(event):
        turns.append(event)

    transport.xu_ly = record
    return turns


zp.PHOTO_GATHER_S = 0.05


async def feed(mode, events, settle=0.2):
    transport, policy = build_transport(mode)
    for event in events:
        await Transport.xu_ly(transport, event)
    turns = capture_turns(transport)
    await asyncio.sleep(settle)
    return transport, policy, turns


def run_feed(mode, events):
    return asyncio.run(feed(mode, events))


# ---- 1. "Mọi tin": three photos in a row become one turn, with the last photo and a count ----
transport, policy, turns = run_feed('always', [group_photo(1), group_photo(2), group_photo(3)])
check('always: three bare photos make exactly one turn', len(turns) == 1, turns)
batch_meta = (turns[0].get('metadata') or {}) if turns else {}
check(
    'always: the turn holds the count and the last photo',
    batch_meta.get('photo_batch') == 3 and batch_meta.get('image_url', '').endswith('p3.jpg'),
    batch_meta,
)
earlier_photos = [(item['url'][-6:], item['msg']) for item in batch_meta.get('more_images', [])]
check(
    'always: the turn holds the earlier photos as well',
    earlier_photos == [('p1.jpg', 'm1'), ('p2.jpg', 'm2')],
    batch_meta,
)
check(
    'always: every photo is still kept for a text that may follow',
    len(policy.remembered) == 3,
    policy.remembered,
)
check('always: nothing remains queued', transport._photo_batch == {}, transport._photo_batch)

# ---- 2. Two people posting photos get a turn each ----
_, _, turns = run_feed('always', [group_photo(1), group_photo(2, sender='u8'), group_photo(3)])
per_sender = sorted((e['sender_id'], e['metadata']['photo_batch']) for e in turns)
check('always: photos are collected per person', per_sender == [('u7', 2), ('u8', 1)], per_sender)


# ---- 3. A text from the same person cancels their collected turn ----
async def text_follows_photo():
    transport, _ = build_transport('always')
    await Transport.xu_ly(transport, group_photo(1))
    await Transport.xu_ly(transport, group_photo(2, sender='u8'))
    # This is what xu_ly does when u7's text arrives; the source check below proves it.
    transport._drop_photo_batch('g1', 'u7')
    turns = capture_turns(transport)
    await asyncio.sleep(0.2)
    return turns


turns = asyncio.run(text_follows_photo())
check(
    'always: a text from that person cancels only their collected photos',
    [e['sender_id'] for e in turns] == ['u8'],
    turns,
)
channel_source = (SERVER / 'channels' / 'zalo_personal.py').read_text(encoding='utf-8')
check(
    'a group text from someone with collected photos cancels them',
    'and self._photo_batch' in channel_source
    and "and not md0.get('photo_batch')" in channel_source
    and "self._drop_photo_batch(thread, ev.get('sender_id'))" in channel_source,
)

# ---- 4. Every other mode only keeps the photo for the next text ----
for mode in ('auto', 'mention', ''):
    mode_label = mode or '(none)'
    transport, policy, turns = run_feed(mode, [group_photo(1), group_photo(2)])
    check(
        f'mode {mode_label}: bare photos get no turn',
        turns == [] and transport._photo_batch == {},
        turns,
    )
    check(f'mode {mode_label}: the photo is still kept', len(policy.remembered) == 2)

# ---- 5. The bot's own photo and a stale photo trigger nothing ----
import zalo_personal_channel as zc  # noqa: E402

zc._ID_MINH['conn-1'] = {'uid': 'u-bot'}
stale_time = time.time() - zc.TUOI_TOI_DA - 5
_, policy, turns = run_feed(
    'always', [group_photo(1, sender='u-bot'), group_photo(2, created_at=stale_time)]
)
check(
    "always: neither the bot's own photo nor a stale one starts a turn",
    turns == [] and policy.remembered == [],
    (turns, policy.remembered),
)

# ---- 6. The collected turn is phrased so the bot can read it ----
check(
    'the collected turn reads as N photos without words',
    "return f'[{pooled} ảnh, không kèm lời nhắn]', None" in channel_source
    and "'[Một ảnh, không kèm lời nhắn]'" in channel_source,
)

print()
if failures:
    print(f'FAIL - test_zalo_photo_gather: {len(failures)}')
    sys.exit(1)
print('OK - test_zalo_photo_gather: all pass')
