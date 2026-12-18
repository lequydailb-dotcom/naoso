"""Our own Zalo image is never swallowed by a stale image-echo record with no message behind it.

    python tests/run.py zalo_image_echo_leftover     (no network, no Zalo)

From the field: an agent sent a customer a bill photo whose caption listed the order
(`zalo_send_image`). The customer received it on Zalo, but the Chatbot inbox never showed it,
even though naota-zalo's history had the message, caption and all. The read loop discards one of
our own images as the echo of an image the bot or inbox just sent (`ghi_da_gui_anh`), and that
record matches ANY image of the account in the chat for 15 minutes. A record left over from a
failed send, or a send that never echoed, claimed the bill photo as its echo, and because no
inbox row existed for it the message disappeared.

Covered here:
  1. a captioned image of ours is never an image echo: it is written to the inbox (as Naota's
     work when a tool sent it);
  2. a bare image of ours is still the echo of the bot's image, as before (no duplicate row, and
     the bot does not step aside);
  3. a failed image send forgets its record (`forget_sent_images`) so the next bare image reaches
     the inbox, while a send that may have reached Zalo (timeout) keeps it;
  4. both send paths (the inbox's `send_file` and the bot's `Transport._gui_anh`) forget only on a
     certain failure.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import itertools
import json
import os
import sys
import tempfile
import time

_STATE = tempfile.mkdtemp(prefix='naota-zalo-image-echo-')
os.environ['NAOTA_STATE_DIR'] = _STATE
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import conversations  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402
import zalo_sent_ledger as ledger  # noqa: E402
from channels import zalo_personal as zp  # noqa: E402

_fails = []


def check(name, cond, extra=''):
    suffix = f'  [{str(extra)[:400]}]' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        _fails.append(name)


if _STATE not in str(conversations.DB_PATH):
    print(f'FAIL the inbox store is not in the temp dir: {conversations.DB_PATH}. STOP.')
    sys.exit(1)

ACCOUNT = {'id': 'zalo-1', 'label': 'Shop', 'connector_id': 'zalo', 'perm': 'full'}
THREAD_NAMES = {f'u{i}': {'name': f'Khách {i}', 'type': 'dm'} for i in range(1, 10)}
unique_numbers = itertools.count(1)
BILL_CAPTION = (
    'Dạ chị Trinh, em gửi bill để chị kiểm tra trước khi chuyển khoản ạ.\n\n'
    '1 hộp nước mắm 60N × 420.000đ = 420.000đ\nTổng chuyển khoản 624.000đ.'
)


def own_photo(thread, caption='', url=None):
    url = url or f'https://f20-zpc.zdn.vn/{next(unique_numbers)}/x.jpg'
    return {
        'threadId': thread,
        'threadType': 'dm',
        'senderId': 'me',
        'senderName': 'Shop',
        'isSelf': True,
        'type': 'chat.photo',
        'text': caption or url,
        'id': 'z' + str(next(unique_numbers)),
        'timestamp': int(time.time() * 1000),
        'attachment': {'type': 'chat.photo', 'url': url},
    }


def read_batch(*messages):
    return zc._ghi_lo(dict(ACCOUNT), list(messages), THREAD_NAMES)


def inbox_rows(thread):
    """(sender_type, message_type, text, metadata) for every stored message of one chat."""
    query = (
        'SELECT m.sender_type, m.message_type, m.text, m.metadata_json FROM messages m'
        ' JOIN conversations c ON c.id=m.conversation_id'
        ' WHERE c.channel_account_id=? AND c.external_chat_id=? ORDER BY m.id'
    )
    with conversations._lock:
        rows = conversations._conn().execute(query, ('zalo_personal:zalo-1', thread)).fetchall()
    return [(r[0], r[1], r[2], json.loads(r[3] or '{}')) for r in rows]


def senders(thread):
    return [row[0] for row in inbox_rows(thread)]


def echo_records(thread):
    return zc._DA_GUI_ANH.get(('zalo-1', thread), [])


def clean_chat(thread):
    zc._DA_GUI_ANH.pop(('zalo-1', thread), None)
    zc._TAY.pop(('zalo-1', thread), None)


# ------------------------------------------------------------
# 1. The incident: a stale image record, then a captioned photo sent by a tool
# ------------------------------------------------------------
clean_chat('u1')
zc.ghi_da_gui_anh('zalo-1', 'u1', 1)  # left behind by an earlier image send
ledger.note(
    '',
    'zalo_send_image',
    {'thread_id': 'u1', 'paths': ['attachments/bill.jpg'], 'caption': BILL_CAPTION},
)
read_batch(own_photo('u1', BILL_CAPTION))
rows = inbox_rows('u1')
check(
    'CANARY: the captioned bill photo reaches the inbox',
    len(rows) == 1 and rows[0][2] == BILL_CAPTION,
    rows,
)
check(
    "as an image, filed as Naota's work (a tool sent it)",
    rows and rows[0][1] == 'image' and rows[0][3].get('via') == 'tool',
    rows,
)
check('the bot does not step aside because of it', not zc.chu_vua_nhan_tay('zalo-1', 'u1'))
check(
    'it did not consume the stale record',
    len(echo_records('u1')) == 1,
    zc._DA_GUI_ANH.get(('zalo-1', 'u1')),
)

# A captioned photo from the owner's phone belongs to the owner and is never an echo either.
clean_chat('u2')
zc.ghi_da_gui_anh('zalo-1', 'u2', 1)
read_batch(own_photo('u2', 'Ảnh hàng mới về chị xem nhé'))
rows = inbox_rows('u2')
check(
    "a captioned photo from the phone is recorded as the owner's",
    [r[0] for r in rows] == ['human'] and not rows[0][3].get('via'),
    rows,
)

# ------------------------------------------------------------
# 2. A bare image of ours is still the echo of the bot's image
# ------------------------------------------------------------
clean_chat('u3')
zc.ghi_da_gui_anh('zalo-1', 'u3', 2)
read_batch(own_photo('u3'), own_photo('u3'))
check("the bot's two images are echoes, no inbox row", inbox_rows('u3') == [], inbox_rows('u3'))
check('and the bot does not step aside', not zc.chu_vua_nhan_tay('zalo-1', 'u3'))
read_batch(own_photo('u3'))
check(
    "a third bare image (nothing left to match) is the owner's",
    senders('u3') == ['human'],
    inbox_rows('u3'),
)

CAPTION_CASES = [
    ("_image_caption: a bare photo's own link is no caption", 'https://f20-zpc.zdn.vn/1/x.jpg', ''),
    ('_image_caption: the placeholder is no caption', '[Zalo: gửi image]', ''),
    ('_image_caption: real words are', BILL_CAPTION, BILL_CAPTION),
]
for label, text, expected in CAPTION_CASES:
    check(label, zc._image_caption({'text': text}) == expected)

# ------------------------------------------------------------
# 3. forget_sent_images
# ------------------------------------------------------------
clean_chat('u4')
zc.ghi_da_gui_anh('zalo-1', 'u4', 1)
zc.ghi_da_gui_anh('zalo-1', 'u4', 2)
zc.forget_sent_images('zalo-1', 'u4', 2)
check('forgetting drops only the newest records', len(echo_records('u4')) == 1)
zc.forget_sent_images('zalo-1', 'u4', 5)
check('forgetting more than exist clears the chat', ('zalo-1', 'u4') not in zc._DA_GUI_ANH)
read_batch(own_photo('u4'))
check(
    'so the next bare image of ours reaches the inbox', senders('u4') == ['human'], inbox_rows('u4')
)


# ------------------------------------------------------------
# 4. Both send paths forget only on a certain failure
# ------------------------------------------------------------
class AttributePatches:
    """Replace attributes for the rest of a block and restore them, newest first."""

    def __init__(self):
        self.saved = []

    def set(self, owner, name, value):
        self.saved.append((owner, name, getattr(owner, name)))
        setattr(owner, name, value)

    def restore(self):
        for owner, name, original in reversed(self.saved):
            setattr(owner, name, original)


patches = AttributePatches()
REFUSED = (False, 'Zalo từ chối ảnh')
try:
    patches.set(zc, 'ket_noi_theo_id', lambda _id: dict(ACCOUNT))
    import zalo_cli

    patches.set(zalo_cli, 'home_of', lambda _c: '/tmp/zalo-home')
    send_result = {'value': REFUSED}

    async def fake_send_images(_account, _chat, _paths, _type='private'):
        return send_result['value']

    patches.set(zp, 'gui_anh', fake_send_images)

    def inbox_send_file():
        asyncio.run(zp.send_file({'id': 'zalo-1'}, 'u5', '/tmp/x.jpg', ''))

    clean_chat('u5')
    inbox_send_file()
    check(
        'inbox send_file: a refused image leaves no record',
        ('zalo-1', 'u5') not in zc._DA_GUI_ANH,
        zc._DA_GUI_ANH.get(('zalo-1', 'u5')),
    )
    send_result['value'] = (False, 'timeout')
    inbox_send_file()
    check(
        'inbox send_file: a timed-out image keeps its record (it may have gone out)',
        len(echo_records('u5')) == 1,
    )

    clean_chat('u6')
    bare_transport = zp.Transport.__new__(zp.Transport)
    bare_transport.conn_id = 'zalo-1'
    bare_transport.cfg_fn = None
    bare_transport.last_error = ''
    send_result['value'] = REFUSED
    asyncio.run(bare_transport._gui_anh('u6', ['/tmp/a.jpg', '/tmp/b.jpg']))
    check(
        'bot _gui_anh: refused images leave no record',
        ('zalo-1', 'u6') not in zc._DA_GUI_ANH,
        zc._DA_GUI_ANH.get(('zalo-1', 'u6')),
    )
    send_result['value'] = (True, '')
    asyncio.run(bare_transport._gui_anh('u6', ['/tmp/a.jpg']))
    check(
        'bot _gui_anh: a delivered image keeps its record for the echo',
        len(echo_records('u6')) == 1,
    )
finally:
    patches.restore()


def test_zalo_image_echo_leftover():
    assert not _fails, _fails


if __name__ == '__main__':
    print(('\nFAILED: ' + ', '.join(_fails)) if _fails else '\nAll passed')
    sys.exit(1 if _fails else 0)
