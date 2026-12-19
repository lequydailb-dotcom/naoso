"""Zalo: a photo whose CAPTION tags the bot must get an answer.

    python tests/run.py zalo_anh_chu_thich      (offline)

Reported by an Agent in a group: a customer sent a photo captioned "@Naota An <question>" and the
bot stayed quiet, while two tagged text messages were answered. The cause was that
`Transport.xu_ly` threw away every message that was not text, so a tag inside a photo caption
never reached the bot.

The real MCP shape of a photo, taken from the zalo-agent-cli v1.6.2 source (`normalizeMessage`
in `src/commands/mcp.js`): `type` is "chat.photo" and `text = content.title || content.href ||
"[chat.photo]"`. A captioned photo carries the caption in `text`; a bare photo carries the image
URL or "[chat.photo]". The MCP buffer has no `mentions` field, so a tag can only be recognised
from the "@Name" text in the caption.

What has to hold:
  1. A real caption is used; an image URL, "[chat.photo]" and Naota's own placeholder are NOT the
     sender's words (the bot must never answer a URL).
  2. A captioned photo reaches the bot like a text message (tag detection and reply), and the
     model is told the message has a photo it cannot see.
  3. A bare photo is still ignored.
  4. The owner's "let the bot answer" turn from the Inbox understands photo messages too.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-anh-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_runtime  # noqa: E402
import conversations  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402

failed_labels = []


def expect(label, passed, shown=''):
    suffix = f'  [{shown}]' if shown and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed_labels.append(label)


def all_give(function, inputs, wanted):
    return all(function(value) == wanted for value in inputs)


# Part 1: telling a real caption from filler text.
caption = conversations.chu_thich_anh
question = '@Naota An lỗi này xử lý sao ạ?'
expect('a real caption is returned unchanged', caption(question) == question)
expect(
    'spaces and line breaks are collapsed',
    caption('  @Naota An \n xem giúp  ') == '@Naota An xem giúp',
)
expect(
    'CANARY: an image URL (bare photo, MCP falls back to content.href) is NOT a caption',
    all_give(caption, ('https://f55-zpc.zdn.vn/abc/def.jpg', 'http://x.vn/a.png'), ''),
)
expect(
    "CANARY: the MCP placeholder '[chat.photo]' is NOT a caption",
    all_give(caption, ('[chat.photo]', '[photo]', '[image]'), ''),
)
expect(
    "Naota's own placeholder is not a caption either",
    caption('[Zalo cá nhân: khách gửi image]') == '',
)
expect('empty, blank and None give an empty caption', all_give(caption, ('', None, '   '), ''))
with_link = 'xem ảnh này https://x.vn/a.jpg nhé'
expect(
    'a caption that CONTAINS a link stays a caption (only a bare link is dropped)',
    caption(with_link) == with_link,
)
bracketed = '[Gấp] @Naota An trả lời giúp'
expect("a real caption that opens with '[' is kept", caption(bracketed) == bracketed)

# Part 2: normalising a photo message in the real MCP shape.
connection = {'id': 'zalo-1', 'label': 'Naota An'}
thread_names = {'G1': {'name': 'Zoom | NAOTA', 'type': 'group'}}
photo = {
    'id': 'm1',
    'threadId': 'G1',
    'from': '7770555',
    'senderName': 'Lê Văn Hùng',
    'type': 'chat.photo',
    'text': '@Naota An hướng dẫn thao tác tạo Agent',
    'threadType': 1,
    'ts': 1790000000000,
}
event = zc.chuan_hoa_tin(connection, photo, thread_names)
expect(
    "a captioned photo is an 'image' whose text is the caption (nothing lost)",
    event['message_type'] == 'image' and event['text'] == '@Naota An hướng dẫn thao tác tạo Agent',
    event,
)
expect(
    'it is still a customer message in the group, with the sender filled in',
    (event['chat_type'], event['sender_type'], event['sender_name'])
    == ('group', 'customer', 'Lê Văn Hùng'),
)
bare = zc.chuan_hoa_tin(
    connection, dict(photo, id='m2', text='https://f55.zdn.vn/x.jpg'), thread_names
)
expect(
    "a bare photo is still an 'image' but its caption is empty",
    bare['message_type'] == 'image' and caption(bare['text']) == '',
)
tag_result = zc.nhan_dien_goi('zalo-1', event, ('Naota An',))
expect(
    "the bot tag inside a photo caption is detected (nhan_dien_goi reads the '@Name' text)",
    tag_result == (True, False),
    tag_result,
)

# Part 3: the model is told a photo came along.
label_photo = chatbot_runtime.gan_nhan_anh
labelled = label_photo('[Lan] câu hỏi', {'co_anh': True})
expect(
    'photo message: the model hears about a photo it cannot see, the caption stays intact',
    labelled.startswith('(tin này kèm một ảnh') and labelled.endswith('[Lan] câu hỏi'),
)
expect(
    'text message: nothing changes',
    label_photo('[Lan] câu hỏi', {}) == '[Lan] câu hỏi' and label_photo('x', None) == 'x',
)

# Part 4: the owner asks the bot to answer from the Inbox.
conversation = {
    'id': 1,
    'channel_account_id': 'zalo_personal:zalo-1',
    'external_chat_id': 'G1',
    'chat_type': 'group',
    'title': 'Zoom',
    'channel': 'zalo_personal',
}


def inbox_message(message_id, kind):
    return {
        'sender_id': '7770555',
        'sender_name': 'Ngợi',
        'external_message_id': message_id,
        'created_at': 1.0,
        'message_type': kind,
    }


photo_meta = chatbot_runtime.manual_meta(conversation, inbox_message('m1', 'image'))
text_meta = chatbot_runtime.manual_meta(conversation, inbox_message('m3', 'text'))
expect(
    'manual_meta flags a photo message and leaves a text message unflagged',
    photo_meta.get('co_anh') is True and 'co_anh' not in text_meta,
)

answer = asyncio.run(
    chatbot_runtime.manual_answer(
        {'id': 7, 'bot_id': 'khong-co'},
        [{'sender_type': 'customer', 'message_type': 'image', 'text': '[chat.photo]'}],
    )
)
expect('(baseline) with no bot the reply is no_bot first', answer.get('code') == 'no_bot', answer)

runtime_source = (SERVER / 'chatbot_runtime.py').read_text(encoding='utf-8')
expect(
    'Inbox turn: a bare photo counts as nothing to answer, a captioned one uses the caption',
    "if kind == 'image':\n        return conversations.chu_thich_anh(last.get('text'))"
    in runtime_source
    and 'customer_said = _customer_text(last)' in runtime_source
    and '(not last or not customer_said)' in runtime_source,
)
transport_source = (SERVER / 'channels' / 'zalo_personal.py').read_text(encoding='utf-8')
expect(
    "Transport accepts 'text' and 'image', takes the photo caption and sets co_anh in meta",
    "_TURN_KINDS = ('text', 'image', 'file', 'reaction', 'video', 'audio', 'sticker')"
    in transport_source
    and "conversations.chu_thich_anh(ev.get('text'))" in transport_source
    and "meta['co_anh'] = True" in transport_source,
)

expect('this file contains no em dash', chr(0x2014) not in open(__file__, encoding='utf-8').read())

if failed_labels:
    print(
        '\nFAIL - test_zalo_anh_chu_thich: '
        + str(len(failed_labels))
        + ' lỗi: '
        + ', '.join(failed_labels)
    )
    sys.exit(1)
print('\nOK - test_zalo_anh_chu_thich: tất cả pass')
