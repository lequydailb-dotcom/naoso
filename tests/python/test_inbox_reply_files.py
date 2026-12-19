"""`inbox_reply` can send pictures and files that already live in the brain.

    python tests/run.py inbox_reply_files      (no network: channel sends and Meta's Graph API are faked)

An engine told "send her the price list" used to have no way to send the image waiting in
`attachments/`. The tool now accepts `files`, which travel through
`routes.conversations.owner_send_file`, the same path the inbox + button uses. Ordered by how
badly a regression would hurt:

  1. Nothing from outside the brain can reach a customer. `..`, an absolute path elsewhere, a
     symlink leading out, a hidden folder, a folder, an empty or oversized file and too many
     files are all refused before ANY file goes out.
  2. Messenger: files use the conversation's Page and chat, the text becomes the first file's
     caption, and each one is stored as an owner image or file message (flagged as sent by the
     tool) that the chat can display; the bot keeps running.
  3. Messenger's 24-hour window applies just like for text: Meta refuses, the model gets the
     reason in English, nothing is stored and no copy is kept. The echo of a sent image carries
     the Page's echo tag, so it is not filed a second time.
  4. A channel that cannot send files, an Instagram comment, and a document on a Facebook
     comment are refused, by the inbox route too (before anything is stored).
  5. A failure after the first file lists what already went, so the model never resends it.
  6. Personal Zalo: the image echo is remembered and the chat counts as answered, same as text.
  7. The tool keeps `min_mode: full`, an English schema and description, and text stays
     optional when files are given.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-inbox-reply-files-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402
import channel_accounts  # noqa: E402
import channels  # noqa: E402
import conversations  # noqa: E402
import localefmt  # noqa: E402
import messenger_bot  # noqa: E402
import routes.conversations as conversation_routes  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += '  [' + str(detail) + ']'
    print(line)
    if not passed:
        failures.append(label)


STATE_DIR = os.environ['NAOTA_STATE_DIR']
if STATE_DIR not in str(conversations.DB_PATH):
    print(f'FAIL inbox store sits outside the temp folder: {conversations.DB_PATH}. STOP.')
    sys.exit(1)

# A brain holding real files, plus things that must never leave it.
BRAIN = Path(tempfile.mkdtemp(prefix='naota-brain-'))
OUTSIDE = Path(tempfile.mkdtemp(prefix='naota-outside-'))
PNG = b'\x89PNG\r\n\x1a\n' + b'0' * 64
PDF = b'%PDF-1.4 bang gia'
ATTACHMENTS = BRAIN / 'attachments'
ATTACHMENTS.mkdir()
for name, content in (
    ('bang-gia.png', PNG),
    ('catalog.pdf', PDF),
    ('mau-2.jpg', PNG),
    ('empty.png', b''),
):
    (ATTACHMENTS / name).write_bytes(content)
(BRAIN / '.secrets').mkdir()
(BRAIN / '.secrets' / 'key.png').write_bytes(PNG)
(OUTSIDE / 'secret.png').write_bytes(PNG)
SYMLINKS_WORK = True
try:
    os.symlink(OUTSIDE / 'secret.png', ATTACHMENTS / 'link-out.png')
    os.symlink(ATTACHMENTS / 'bang-gia.png', ATTACHMENTS / 'link-in.png')
except (OSError, NotImplementedError):
    SYMLINKS_WORK = False
OUTSIDE_SECRET = '../' + OUTSIDE.name + '/secret.png'
PRICE_LIST = 'attachments/bang-gia.png'

# Load the plugin the way the hub does.
spec = importlib.util.spec_from_file_location(
    'inbox_reply_plugin', ROOT / 'system/plugins/inbox-reply/plugin.py'
)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)


class PluginContext:
    vault_root = str(BRAIN)

    def __init__(self):
        self.tools = {}

    def register_tool(self, name, handler, min_mode, description='', schema=None, **kw):
        self.tools[name] = {
            'handler': handler,
            'min_mode': min_mode,
            'description': description,
            'schema': schema,
        }


class ContextWithoutBrain:
    vault_root = ''


context = PluginContext()
plugin.register(context)


def call(args, ctx=context):
    return asyncio.run(context.tools['inbox_reply']['handler'](args, ctx))


def went_out(output):
    return json.loads(output).get('ok') is True


# Channel sends are fakes unless a section switches back to the real ones.
sent_files = []
sent_texts = []
fail_upload = {'suffix': ''}


async def fake_send_file(kenh, tk, chat_id, path, caption='', chat_type='private'):
    path = Path(path)
    sent_files.append(
        {
            'kenh': kenh,
            'id': tk.get('id'),
            'token': bool(tk.get('token')),
            'chat': chat_id,
            'name': path.name,
            'exists': path.is_file(),
            'caption': caption,
            'in_state': STATE_DIR in str(path),
        }
    )
    if fail_upload['suffix'] and path.name.endswith(fail_upload['suffix']):
        return False, 'Meta refused the upload'
    return True, ''


async def fake_send_text(kenh, tk, chat_id, text, chat_type='private', **extra):
    sent_texts.append({'kenh': kenh, 'chat': chat_id, 'text': text})
    return True, ''


real_send_file = channels.send_file
real_send_text = channels.gui
channels.send_file = fake_send_file
channels.gui = fake_send_text

PAGE_ID = '1234567890123'
PAGE_TOKEN = 'EAA' + 't' * 60
PAGE_CREDENTIALS = f'{PAGE_ID} {PAGE_TOKEN} ' + 'c' * 32
page_account, account_error = channel_accounts.create_account(
    {
        'channel': 'messenger',
        'token': PAGE_CREDENTIALS,
        'external_id': PAGE_ID,
        'label': 'Shop',
        'meta': {'bot_name': 'Shop'},
    }
)
check('there is a Messenger account to use', bool(page_account), account_error)


def open_chat(external_id, channel='messenger', account=None, bot='bot-shop'):
    event = {
        'channel': channel,
        'account_id': account or page_account,
        'account_name': 'Shop',
        'bot_id': bot,
        'external_chat_id': external_id,
        'chat_type': 'private',
        'sender_type': 'customer',
        'sender_id': external_id,
        'sender_name': 'Chị Lan',
        'text': 'Cho em xin bảng giá',
        'external_message_id': external_id + '-1',
    }
    return conversations.ghi_su_kien(event)['conversation_id']


def owner_messages(conversation_id):
    messages = conversations.tin_nhan(conversation_id, limit=100)
    return [message for message in messages if message['sender_type'] == 'human']


def message_count(conversation_id, limit):
    return len(conversations.tin_nhan(conversation_id, limit=limit))


def kept_copies(conversation_id):
    folder = conversation_routes._sent_dir(conversation_id)
    if not folder.is_dir():
        return []
    return sorted(entry.name for entry in folder.iterdir())


# 7. What the tool promises the model.
reply_tool = context.tools['inbox_reply']
properties = (reply_tool['schema'] or {}).get('properties') or {}
check(
    'inbox_reply still needs min_mode full',
    reply_tool['min_mode'] == 'full',
    reply_tool['min_mode'],
)
check(
    'files is an optional string list and conversation_id the only required field',
    properties.get('files', {}).get('type') == 'array'
    and reply_tool['schema'].get('required') == ['conversation_id'],
    properties,
)
text_for_model = json.dumps(
    [tool['description'] for tool in context.tools.values()]
    + [reply_tool['schema'], context.tools['inbox_find']['schema']],
    ensure_ascii=False,
)
VIETNAMESE_LETTERS = 'ăâđêôơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ'
check(
    'every description and schema the model sees is in English',
    not any(letter in text_for_model for letter in VIETNAMESE_LETTERS),
    text_for_model[:300],
)

# 2. Messenger: two files with a caption.
customer_chat = open_chat('777')
CAPTION = 'Dạ em gửi chị bảng giá ạ'
output = call(
    {
        'conversation_id': customer_chat,
        'text': CAPTION,
        'files': [PRICE_LIST, str(ATTACHMENTS / 'catalog.pdf')],
    }
)
result = json.loads(output) if output.startswith('{') else {}
check(
    'both files go out',
    result.get('ok') is True and result.get('files_sent') == ['bang-gia.png', 'catalog.pdf'],
    output,
)
check(
    "they use the chat's Page account and chat id, sent from copies in the state folder",
    len(sent_files) == 2
    and all(
        item['kenh'] == 'messenger'
        and item['id'] == page_account
        and item['token']
        and item['chat'] == '777'
        and item['exists']
        and item['in_state']
        for item in sent_files
    ),
    sent_files,
)
check(
    'only the first file carries the text as its caption',
    [item['caption'] for item in sent_files] == [CAPTION, ''] and not sent_texts,
    (sent_files, sent_texts),
)
stored = owner_messages(customer_chat)


def sent_by_tool(message):
    metadata = message.get('metadata') or {}
    return metadata.get('via') == 'tool' and metadata.get('tu_naota')


check(
    'they are stored as owner image then file, flagged as sent by the tool',
    [message['message_type'] for message in stored] == ['image', 'file']
    and all(sent_by_tool(message) for message in stored)
    and stored[0]['text'] == CAPTION
    and stored[1]['text'] == '[catalog.pdf]',
    stored,
)
kept = ((stored[0].get('metadata') or {}).get('sent_file') or {}) if stored else {}
check(
    'each stored message points at its kept copy, as the + button does',
    kept.get('name') == 'bang-gia.png'
    and kept.get('size') == len(PNG)
    and Path(kept.get('p', '')).is_file(),
    kept,
)
check(
    'sending files from chat leaves the bot of that chat running',
    conversations.chi_tiet(customer_chat)['mode'] == 'ai',
)
client = TestClient(main.app)
media = client.get(f'/conversations/{customer_chat}/media', params={'p': kept.get('p', '')})
check(
    'the inbox can display the sent image',
    media.status_code == 200 and media.content == PNG,
    media.status_code,
)

sent_files.clear()
output = call({'conversation_id': customer_chat, 'files': [PRICE_LIST]})
check(
    'files may come without any text',
    went_out(output) and sent_files and sent_files[0]['caption'] == '',
    output,
)
check(
    'such a message is stored under the file name',
    owner_messages(customer_chat)[-1]['text'] == '[bang-gia.png]',
)

sent_files.clear()
sent_texts.clear()
long_text = 'Bảng giá chi tiết: ' + 'x' * (conversation_routes.MAX_CAPTION + 50)
output = call({'conversation_id': customer_chat, 'text': long_text, 'files': [PRICE_LIST]})
check(
    'text too long for a caption is sent as its own message after the file',
    went_out(output)
    and sent_files
    and sent_files[0]['caption'] == ''
    and sent_texts
    and sent_texts[0]['text'] == long_text,
    (output, sent_files, sent_texts),
)

sent_texts.clear()
output = call({'conversation_id': customer_chat, 'text': 'Dạ shop còn ạ'})
check(
    'a reply with only text works as it always did',
    went_out(output) and len(sent_texts) == 1,
    output,
)
check(
    'a call with neither text nor files is refused',
    call({'conversation_id': customer_chat, 'files': []}).startswith('ERROR:'),
)

# 1. Nothing from outside the brain, and nothing half sent.
sent_files.clear()
sent_texts.clear()
messages_before = message_count(customer_chat, 200)
copies_before = len(kept_copies(customer_chat))
refused_sets = {
    'a path climbing out': [OUTSIDE_SECRET],
    'an absolute path elsewhere': [str(OUTSIDE / 'secret.png')],
    'a hidden folder': ['.secrets/key.png'],
    'a folder': ['attachments'],
    'a missing file': ['attachments/nope.png'],
    'an empty file': ['attachments/empty.png'],
    'a good file next to a bad one': [PRICE_LIST, OUTSIDE_SECRET],
    'too many files': [PRICE_LIST] * (plugin.MAX_FILES + 1),
    'a blank path': [PRICE_LIST, '  '],
}
if SYMLINKS_WORK:
    refused_sets['a symlink pointing out of the brain'] = ['attachments/link-out.png']
for reason, files in refused_sets.items():
    output = call({'conversation_id': customer_chat, 'text': 'x', 'files': files})
    check(
        f'refused: {reason}',
        output.startswith('ERROR:') and 'Nothing was sent' in output,
        output,
    )
size_cap = conversation_routes.MAX_SENT_FILE
conversation_routes.MAX_SENT_FILE = 10
output = call({'conversation_id': customer_chat, 'files': [PRICE_LIST]})
conversation_routes.MAX_SENT_FILE = size_cap
check(
    'refused: a file over the size cap',
    output.startswith('ERROR:') and 'larger than' in output,
    output,
)
check(
    'none of those refusals sent, stored or kept anything',
    not sent_files
    and not sent_texts
    and message_count(customer_chat, 200) == messages_before
    and len(kept_copies(customer_chat)) == copies_before,
    (sent_files, sent_texts),
)
output = call({'conversation_id': customer_chat, 'files': [PRICE_LIST]}, ctx=ContextWithoutBrain())
check(
    'without a brain the call cannot take files',
    output.startswith('ERROR:') and 'no brain' in output,
    output,
)
if SYMLINKS_WORK:
    sent_files.clear()
    output = call({'conversation_id': customer_chat, 'files': ['attachments/link-in.png']})
    check(
        'a symlink that stays inside the brain is allowed',
        went_out(output) and sent_files and sent_files[0]['name'].endswith('bang-gia.png'),
        output,
    )
sent_files.clear()
output = call({'conversation_id': customer_chat, 'files': [PRICE_LIST, './' + PRICE_LIST]})
check(
    'one file listed twice is sent once',
    went_out(output) and len(sent_files) == 1,
    output,
)

# 4. What a channel or a comment cannot carry.
sent_files.clear()
threads_chat = open_chat('thr:42', channel='threads', account='th1', bot='')
output = call({'conversation_id': threads_chat, 'files': [PRICE_LIST]})
check(
    'a channel that cannot send files says so and sends nothing',
    output.startswith('ERROR:') and 'cannot send images or files' in output and not sent_files,
    output,
)
upload = client.post(
    f'/conversations/{threads_chat}/send-file', files={'file': ('a.png', PNG, 'image/png')}
)
check(
    'the inbox route turns it down before storing anything',
    upload.status_code == 400
    and upload.json().get('code') == 'unsupported'
    and not kept_copies(threads_chat)
    and not sent_files,
    upload.text,
)
instagram_comment = open_chat('igc:c9')
output = call({'conversation_id': instagram_comment, 'files': [PRICE_LIST]})
check(
    'an Instagram comment cannot take a file',
    output.startswith('ERROR:') and 'Instagram' in output and not sent_files,
    output,
)
facebook_comment = open_chat('cmt:555_9')
output = call(
    {'conversation_id': facebook_comment, 'files': [PRICE_LIST, 'attachments/catalog.pdf']}
)
check(
    'a Facebook comment with a document is refused before the image is sent',
    output.startswith('ERROR:') and not sent_files,
    output,
)
output = call({'conversation_id': facebook_comment, 'files': [PRICE_LIST]})
check(
    'a Facebook comment with an image is sent',
    went_out(output) and sent_files[-1]['chat'] == 'cmt:555_9',
    output,
)

# 5. A failure partway through.
sent_files.clear()
partial_chat = open_chat('778')
fail_upload['suffix'] = 'catalog.pdf'
output = call(
    {
        'conversation_id': partial_chat,
        'text': 'Gửi chị',
        'files': [PRICE_LIST, 'attachments/catalog.pdf', 'attachments/mau-2.jpg'],
    }
)
fail_upload['suffix'] = ''
check(
    'the error says what failed and what was already sent',
    output.startswith('ERROR:')
    and 'Meta refused the upload' in output
    and 'do not send again: bang-gia.png' in output
    and 'Not sent: mau-2.jpg' in output,
    output,
)
check(
    'only the file that went out is stored',
    [message['message_type'] for message in owner_messages(partial_chat)] == ['image'],
    owner_messages(partial_chat),
)
check(
    'the failed file leaves no copy behind',
    len(kept_copies(partial_chat)) == 1,
    kept_copies(partial_chat),
)

# 3. Messenger's 24-hour window, using the real channel code and transport.
channels.send_file = real_send_file
channels.gui = real_send_text
graph_requests = []
graph_state = {'outside_window': True}
WINDOW_ERROR = {
    'error': {
        'code': 10,
        'error_subcode': 2018278,
        'message': '(#10) This message is sent outside of allowed window.',
    }
}


def fake_graph(request):
    graph_requests.append(
        {'path': request.url.path, 'body': request.content.decode('utf-8', 'replace')}
    )
    if graph_state['outside_window']:
        return httpx.Response(400, json=WINDOW_ERROR)
    return httpx.Response(200, json={'recipient_id': '779', 'message_id': 'm_1'})


original_client = httpx.AsyncClient


class GraphClient(original_client):
    def __init__(self, *args, **kwargs):
        kwargs['transport'] = httpx.MockTransport(fake_graph)
        super().__init__(*args, **kwargs)


httpx.AsyncClient = GraphClient
late_chat = open_chat('779')
messages_before = message_count(late_chat, 50)
# The screen is set to Vietnamese; the model must still get English.
language_token = localefmt.dat_ngon_ngu_yeu_cau('vi')
try:
    output = call(
        {'conversation_id': late_chat, 'text': 'Dạ em gửi chị ảnh', 'files': [PRICE_LIST]}
    )
    text_output = call({'conversation_id': late_chat, 'text': 'Dạ em gửi chị ảnh'})
finally:
    localefmt.bo_ngon_ngu_yeu_cau(language_token)
check(
    'past the 24-hour window Meta refuses the file and the model is told why, in English',
    output.startswith('ERROR:')
    and '24 hours' in output
    and '2018278' in output
    and 'Nothing was sent' in output,
    output,
)
check(
    'a text reply hits the same rule with the same words',
    text_output.startswith('ERROR:') and '24 hours' in text_output,
    text_output,
)
check(
    "the upload was aimed at the Page's Send API",
    graph_requests and graph_requests[0]['path'].endswith(f'/{PAGE_ID}/messages'),
    graph_requests[:1],
)
check(
    'nothing was stored and no copy kept',
    message_count(late_chat, 50) == messages_before and not kept_copies(late_chat),
)
upload = client.post(
    f'/conversations/{late_chat}/send-file', files={'file': ('a.png', PNG, 'image/png')}
)
check(
    'the inbox route gives the same reason',
    upload.status_code == 400
    and upload.json().get('code') == 'send_failed'
    and '24' in upload.json().get('error', ''),
    upload.text,
)

graph_requests.clear()
graph_state['outside_window'] = False
output = call({'conversation_id': late_chat, 'files': [PRICE_LIST]})
check('inside the window the image is sent', went_out(output), output)
check(
    "and it carries the Page's echo tag",
    graph_requests and '"metadata": "naota"' in graph_requests[0]['body'],
    graph_requests[:1],
)
staff_events = []


async def record_staff_event(kind, payload):
    staff_events.append((kind, payload))


page_bot = messenger_bot.MessengerBot(PAGE_CREDENTIALS, '', None, giau_trang_thai=True)
page_bot.event_fn = record_staff_event
image_echo = {
    'recipient': {'id': '779'},
    'message': {
        'mid': 'm_1',
        'is_echo': True,
        'metadata': messenger_bot.ECHO_TAG,
        'attachments': [{'type': 'image', 'payload': {'url': 'https://cdn.example/x.png'}}],
    },
}
asyncio.run(page_bot._on_staff(image_echo))
check(
    'so the echo is dropped instead of being filed again as a staff message',
    staff_events == [],
    staff_events,
)
httpx.AsyncClient = original_client

# 6. Personal Zalo: the echo is remembered and the chat counts as answered.
import channels.zalo_personal as zalo_channel  # noqa: E402
import zalo_personal_channel as zalo_reader  # noqa: E402

zalo_sends = []


async def fake_send_images(tk, chat_id, paths, chat_type='private'):
    zalo_sends.append({'account': tk.get('id'), 'chat': chat_id, 'paths': list(paths)})
    return True, ''


original_connection = zalo_reader.ket_noi_theo_id
original_send_images = zalo_channel.gui_anh
zalo_reader.ket_noi_theo_id = lambda conn_id: {'id': 'zconn1'} if conn_id == 'zconn1' else None
zalo_channel.gui_anh = fake_send_images
zalo_chat = open_chat('u123', channel='zalo_personal', account='zconn1')
zalo_reader._CHO_CHU[('zconn1', 'u123')] = {'evs': [], 'dau': 0}
output = call({'conversation_id': zalo_chat, 'files': [PRICE_LIST]})
check(
    "a personal Zalo image goes out through that account's session",
    went_out(output)
    and zalo_sends
    and zalo_sends[0]['account'] == 'zconn1'
    and zalo_sends[0]['chat'] == 'u123',
    output,
)
check(
    'its echo is remembered exactly once, so the read loop skips it',
    zalo_reader._la_vong_anh('zconn1', 'u123') and not zalo_reader._la_vong_anh('zconn1', 'u123'),
)
check(
    'the chat counts as answered, just like after a text reply',
    ('zconn1', 'u123') not in zalo_reader._CHO_CHU,
)
zalo_reader.ket_noi_theo_id = original_connection
zalo_channel.gui_anh = original_send_images

if failures:
    print(f'\nFAIL - test_inbox_reply_files: {len(failures)} failed: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_inbox_reply_files: all pass')
