"""Zalo: when a message QUOTES a photo, the bot gets to see that photo.

    python tests/run.py zalo_anh_quote      (no network)

The report: in a group someone quoted a product photo and tagged the bot ("@bot xem ảnh này");
the bot received only the text and said it could not see any photo. The owner's workaround was
to re-send the photo and tag the bot within 3 minutes. The quote carries the photo's message id
(`replyTo.msgId`), and Naota already stored that photo, link and all, when it read it.

Pinned:
  1. A group message quoting a stored photo reaches the bot with that photo's link, flagged as a quote.
  2. The same in a private chat.
  3. Quoting a TEXT message, an id from ANOTHER chat, or an unknown id brings no photo.
  4. Fallback: a link inside the quote payload (JSON) is used; a quoted plain line that merely
     contains a URL is not.
  5. The bot's turn says the photo is the quoted one, whether it can see it or the download fails.
  6. "Reply for me" in the inbox resolves the quote as well.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-anhquote-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_runtime as cr  # noqa: E402
import conversations  # noqa: E402
import image_vision  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402
from channels.zalo_personal import Transport  # noqa: E402

failures = []


def check(name, cond, detail=''):
    print(('ok   ' if cond else 'FAIL ') + name + ('' if cond else f'  [{str(detail)[:300]}]'))
    if not cond:
        failures.append(name)


PRODUCT_PHOTO = 'https://f21-zpc.zdn.vn/jpg/san-pham.jpg'
BOT_TEXT = '@Bot xem ảnh này'


def store_message(chat, message_id, kind='image', chat_type='group', **metadata):
    """Write an hour-old message into the inbox store, as the read loop would have."""
    event = {
        'channel': 'zalo_personal',
        'account_id': 'conn-1',
        'account_name': 'Zalo',
        'external_chat_id': chat,
        'chat_type': chat_type,
        'chat_title': 'Nhóm' if chat_type == 'group' else '',
        'sender_type': 'customer',
        'sender_id': 'u5',
        'sender_name': 'Tuấn',
        'message_type': kind,
        'text': PRODUCT_PHOTO if kind == 'image' else 'giá bao nhiêu',
        'external_message_id': message_id,
        'created_at': time.time() - 3600,
        'metadata': metadata,
    }
    check(f'stored message {message_id}', conversations.ghi_su_kien(event).get('ok'))


store_message('g1', '777', image_url=PRODUCT_PHOTO)
store_message('g1', '778', kind='text')
store_message('g2', '900', image_url='https://f21-zpc.zdn.vn/jpg/nhom-khac.jpg')
store_message('u9', '555', chat_type='private', image_url=PRODUCT_PHOTO)

zc._ID_MINH['conn-1'] = {'uid': 'u-bot', 'ten': 'Bot'}
turn_metas = []


async def silent_answer(text, meta, _progress):
    turn_metas.append(meta)
    return {'im_lang': True}


def no_precheck(text, meta):
    return None


def incoming(chat='g1', chat_type='group', text=BOT_TEXT, **metadata):
    return {
        'chat_type': chat_type,
        'message_type': 'text',
        'text': text,
        'external_chat_id': chat,
        'external_message_id': 'm-' + str(time.time()),
        'sender_id': 'u9' if chat_type == 'private' else 'u7',
        'sender_name': 'Lan',
        'created_at': time.time(),
        'metadata': metadata,
    }


def meta_seen_by_bot(event):
    turn_metas.clear()
    transport = Transport('conn-1', [], silent_answer, precheck_fn=no_precheck)
    asyncio.run(transport.xu_ly(event))
    return turn_metas[0] if turn_metas else {}


# ---- 1. A group quote of a stored photo ----
meta = meta_seen_by_bot(
    incoming(replyTo={'senderId': 'u5', 'senderName': 'Tuấn', 'text': '', 'msgId': '777'})
)
check(
    'group: quoting a photo hands the bot its link',
    meta.get('image_url') == PRODUCT_PHOTO and meta.get('co_anh') and meta.get('anh_quote'),
    meta,
)

# ---- 2. Private chat ----
meta = meta_seen_by_bot(
    incoming(chat='u9', chat_type='private', text='cái này còn không', replyTo={'msgId': '555'})
)
check(
    'private chat: quoting a photo hands the bot its link',
    meta.get('image_url') == PRODUCT_PHOTO and meta.get('anh_quote'),
    meta,
)

# ---- 3. Cases that bring no photo ----
meta = meta_seen_by_bot(incoming(replyTo={'msgId': '778', 'text': 'giá bao nhiêu'}))
check(
    'quoting a text message: no photo', not meta.get('co_anh') and not meta.get('image_url'), meta
)
NO_PHOTO_CASES = [
    ("an id from ANOTHER group: that group's photo is not used", {'replyTo': {'msgId': '900'}}),
    ('an id missing from the store: no photo', {'replyTo': {'msgId': '123456'}}),
    ('a message without a quote: no photo', {}),
]
for label, metadata in NO_PHOTO_CASES:
    meta = meta_seen_by_bot(incoming(**metadata))
    check(label, not meta.get('co_anh'), meta)

# ---- 4. Falling back on the quote payload ----


def quoted_photo(reply_to):
    return zc.anh_duoc_quote('conn-1', 'g1', {'replyTo': reply_to})


link_payload = json.dumps(
    {'title': '', 'href': 'https://f20-zpc.zdn.vn/jpg/cu.jpg', 'thumb': 'https://x/t.jpg'}
)
check(
    'a link inside the quote payload is used',
    quoted_photo({'msgId': '1', 'text': link_payload}) == 'https://f20-zpc.zdn.vn/jpg/cu.jpg',
)
check(
    'a plain line containing a URL is not taken for a photo',
    quoted_photo({'text': 'xem https://shop.vn/sp nhé'}) == '',
)
check(
    'an http (not https) payload link is ignored',
    quoted_photo({'text': json.dumps({'href': 'http://x/a.jpg'})}) == '',
)
check('a replyTo that is not a dict', quoted_photo('777') == '')

# ---- 5. The bot's turn names the photo as the quoted one ----
brain_dir = Path(tempfile.mkdtemp(prefix='naota-brain-anhquote-'))
cr._deps['brain_root'] = lambda b: brain_dir
real_fetch = image_vision.fetch_image


async def fetch_succeeds(url, folder, msg):
    target = Path(folder)
    target.mkdir(parents=True, exist_ok=True)
    image_file = target / 'q.png'
    image_file.write_bytes(b'\x89PNG\r\n\x1a\n')
    return str(image_file), ''


async def fetch_fails(url, folder, msg):
    return None, 'không phải ảnh'


QUOTED_PHOTO_META = {
    'chat_id': 'g1',
    'message_id': 'm1',
    'co_anh': True,
    'image_url': PRODUCT_PHOTO,
    'anh_quote': True,
}


def photo_turn_with(fetcher):
    image_vision.fetch_image = fetcher
    return asyncio.run(cr.anh_cho_bot(BOT_TEXT, dict(QUOTED_PHOTO_META), {'brain': 'b'}))


try:
    text, paths = photo_turn_with(fetch_succeeds)
    check(
        'viewable: the turn carries the photo and says it is the quoted one',
        len(paths) == 1 and text.startswith(cr._QUOTE_ANH) and text.endswith(BOT_TEXT),
        (text, paths),
    )
    text, paths = photo_turn_with(fetch_fails)
    check(
        'download failed: the turn admits the quoted photo could not be viewed',
        paths == [] and text.startswith(cr._QUOTE_ANH_MU),
        (text, paths),
    )
finally:
    image_vision.fetch_image = real_fetch
check(
    'an ordinary photo message keeps its old label',
    cr.gan_nhan_anh('x', {'co_anh': True}).startswith(cr._KEM_ANH),
)

# ---- 6. "Reply for me" from the inbox ----
group_conversation = {
    'channel_account_id': 'zalo_personal:conn-1',
    'external_chat_id': 'g1',
    'chat_type': 'group',
    'title': 'Nhóm',
    'channel': 'zalo_personal',
}
quoting_message = {
    'sender_id': 'u7',
    'sender_name': 'Lan',
    'external_message_id': 'm9',
    'message_type': 'text',
    'metadata': {'replyTo': {'msgId': '777'}},
    'created_at': time.time(),
}
meta = cr.manual_meta(group_conversation, quoting_message)
check(
    'inbox "reply for me": a message quoting a photo gets the photo too',
    meta.get('image_url') == PRODUCT_PHOTO and meta.get('anh_quote'),
    meta,
)
telegram_conversation = dict(
    group_conversation, channel='telegram', channel_account_id='telegram:conn-1'
)
meta = cr.manual_meta(telegram_conversation, quoting_message)
check('a channel other than personal Zalo: quotes are not looked up', not meta.get('co_anh'), meta)

print()
if failures:
    print(f'FAIL {len(failures)}: {failures}')
    sys.exit(1)
print('OK')
