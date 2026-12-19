"""Files in a Zalo OA or Fanpage chat reach the bot: what staff send from the app, and customer documents.

    python tests/run.py chat_staff_files      (offline)

Owner question on 18/11/2026: when a staff member sends the customer a photo or a PDF quote in the
OA, can the bot read it? It could not. The transports threw away every message sent by the OA or
Page itself (`oa_send_*`, Messenger `is_echo`), so neither the inbox nor the bot ever saw it. And a
bot on the default permission level has no tools, so even a PDF from the customer was nothing more
than a server path to it. What this file now holds:
  1. Messages the bot sends are remembered, so their echo can be told apart and skipped
     (`chat_files.is_own_echo`).
  2. A message from staff is passed to `event_fn("staff_sent")` with its files already downloaded.
  3. The runtime stores it in the inbox as `human` together with the file's content, and that
     content shows up in the bot's history.
  4. Inside a turn, a customer's document is replaced by its text.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import zipfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-staff-files-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chat_files  # noqa: E402
import chatbot_runtime  # noqa: E402
import conversations  # noqa: E402
import messenger_bot  # noqa: E402
import zalo_oa_bot  # noqa: E402

failures = []


def check(name, cond, more=''):
    tail = ('  [' + str(more) + ']') if more and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + tail)
    if not cond:
        failures.append(name)


def wait_for(coroutine):
    return asyncio.run(coroutine)


BRAIN_DIR = Path(tempfile.mkdtemp(prefix='naota-staff-brain-'))
DOWNLOADS = BRAIN_DIR / 'inbox' / 'khach'
DOWNLOADS.mkdir(parents=True)


def write_docx(path: Path, text: str) -> Path:
    """A minimal .docx: a zip holding one paragraph in word/document.xml."""
    body = f'<w:document><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('word/document.xml', body)
    return path


# --- 1. which messages are the bot's own echo
PRICE_LINE = 'Dạ chai 500ml giá 85.000đ ạ.'
chat_files.forget_all()
chat_files.remember_sent('zalo_oa', 'u1', PRICE_LINE)
check(
    "the bot's text comes back as its own echo",
    chat_files.is_own_echo('zalo_oa', 'u1', 'Dạ chai 500ml  giá 85.000đ ạ.'),
)
check(
    "a match is used up: the same words again are a person's",
    not chat_files.is_own_echo('zalo_oa', 'u1', PRICE_LINE),
)
chat_files.remember_sent('zalo_oa', 'u1', 'ok')
check('another chat never matches', not chat_files.is_own_echo('zalo_oa', 'u2', 'ok'))
chat_files.remember_sent('messenger', 'p1', kind='file')
check(
    'a file the bot sent matches a file echo, not an image',
    not chat_files.is_own_echo('messenger', 'p1', kind='image')
    and chat_files.is_own_echo('messenger', 'p1', kind='file'),
)
chat_files.remember_id('zalo_oa', 'mid-9')
check(
    'a remembered message id matches',
    chat_files.is_own_echo('zalo_oa', 'zz', message_id='mid-9'),
)
check(
    'staff words never sent by the bot are not an echo',
    not chat_files.is_own_echo('zalo_oa', 'u1', 'Em gửi anh báo giá'),
)

# --- 2. reading each kind of file
quote_docx = write_docx(DOWNLOADS / 'bao-gia.docx', 'Bao gia: Nuoc mam 500ml 85.000d')
read_ok, content = wait_for(chat_files.read_file(quote_docx))
check('a Word file is read', read_ok and '85.000d' in content, (read_ok, content))

note_txt = DOWNLOADS / 'ghi-chu.txt'
note_txt.write_text('Phi ship 30k', encoding='utf-8')
read_ok, content = wait_for(chat_files.read_file(note_txt))
check('a text file is read', read_ok and '30k' in content, (read_ok, content))

photo = DOWNLOADS / 'anh.jpg'
photo.write_bytes(b'\xff\xd8\xff\xe0fakejpeg')
read_ok, content = wait_for(chat_files.read_file(photo))
check('a photo without eyes says so, never guesses', not read_ok and content, (read_ok, content))

vision_calls = {}


async def borrowed_eyes(paths, caption, chat_id):
    """Stand-in vision model: always reads the same price list off the picture."""
    vision_calls['paths'] = paths
    vision_calls['chat'] = chat_id
    return 'Bảng giá: Nước mắm 500ml 85.000đ', 'test/eyes', ''


read_ok, content = wait_for(chat_files.read_file(photo, borrowed_eyes, 'u1'))
check(
    'a photo is read by the borrowed eyes',
    read_ok and '85.000đ' in content and vision_calls.get('chat') == 'u1',
    (read_ok, content),
)

archive_file = DOWNLOADS / 'x.zip'
archive_file.write_bytes(b'PK')
read_ok, content = wait_for(chat_files.read_file(archive_file))
check('an unknown file type is named, not read', not read_ok and '.zip' in content, content)

long_txt = DOWNLOADS / 'big.txt'
long_txt.write_text('a' * (chat_files.FILE_TEXT_CHARS + 500), encoding='utf-8')
read_ok, content = wait_for(chat_files.read_file(long_txt))
check(
    'a long file is cut',
    read_ok and len(content) < chat_files.FILE_TEXT_CHARS + 100 and 'characters cut' in content,
    len(content),
)

# A customer's document turns into its text. Photos, and files living outside the brain, stay as
# they are.
customer_line = f'[Người dùng gửi file qua Zalo OA, đã tải về: {quote_docx}]\nGiá này còn không?'
inlined = wait_for(chat_files.inline_documents(customer_line, BRAIN_DIR))
check(
    "a customer's document becomes its text in the turn",
    '85.000d' in inlined and str(quote_docx) not in inlined and 'Giá này còn không?' in inlined,
    inlined,
)
foreign_docx = write_docx(Path(tempfile.mkdtemp()) / 'khac.docx', 'bi mat')
foreign_line = f'[Người dùng gửi file qua Zalo OA, đã tải về: {foreign_docx}]'
check(
    "a file outside the bot's brain is never read",
    wait_for(chat_files.inline_documents(foreign_line, BRAIN_DIR)) == foreign_line,
)
photo_line = f'[Người dùng gửi ảnh qua Zalo OA, đã tải về: {photo}]'
check(
    'photos are left to the vision path',
    wait_for(chat_files.inline_documents(photo_line, BRAIN_DIR, borrowed_eyes)) == photo_line,
)

# --- 3. Zalo OA: oa_send_* events take the staff path
OA_ID = '579745863508352884'
USER_ID = '2512523625412515'


def oa_with_recorder():
    """An OA bot whose downloads are faked; returns it with the list its events land in."""
    events = []

    async def on_event(kind, payload):
        events.append((kind, payload))

    async def fake_download(client, url, fallbacks=()):
        return b'%PDF-1.4 fake', 'application/pdf'

    oa = zalo_oa_bot.ZaloOABot(
        '{"oa_id": "%s"}' % OA_ID,
        '',
        None,
        giau_trang_thai=True,
        account_id='acc-oa',
        event_fn=on_event,
        download_dir=str(DOWNLOADS),
    )
    oa._download = fake_download
    oa._client = object()
    return oa, events


def oa_event(event_name, message):
    return {
        'event_name': event_name,
        'oa_id': OA_ID,
        'sender': {'id': OA_ID},
        'recipient': {'id': USER_ID},
        'message': message,
    }


chat_files.forget_all()
oa, oa_events = oa_with_recorder()
chat_files.remember_sent(zalo_oa_bot.CHANNEL, USER_ID, 'Dạ em chào chị')
wait_for(oa._on_staff(oa_event('oa_send_text', {'msg_id': 'o1', 'text': 'Dạ em chào chị'})))
check("Zalo OA: the echo of the bot's own text is dropped", oa_events == [], oa_events)

pdf_attachment = {
    'type': 'file',
    'payload': {'url': 'https://f.zalo.me/bao-gia.pdf', 'name': 'bao-gia.pdf'},
}
wait_for(oa._on_staff(oa_event('oa_send_file', {'msg_id': 'o2', 'attachments': [pdf_attachment]})))
first_payload = oa_events[0][1] if oa_events else {}
first_file = (first_payload.get('files') or [{}])[0] if oa_events else {}
check(
    "Zalo OA: a staff member's PDF reaches the bot, downloaded into the brain",
    len(oa_events) == 1
    and oa_events[0][0] == 'staff_sent'
    and first_payload['chat_id'] == USER_ID
    and first_file['name'] == 'bao-gia.pdf'
    and Path(first_file['path']).is_file()
    and first_payload['account_id'] == 'acc-oa',
    oa_events,
)
wait_for(oa._on_staff(oa_event('oa_send_file', {'msg_id': 'o2', 'attachments': []})))
check('Zalo OA: a retried event is not filed twice', len(oa_events) == 1, oa_events)

chat_files.remember_sent(zalo_oa_bot.CHANNEL, USER_ID, kind='image')
image_message = {
    'msg_id': 'o3',
    'text': 'chú thích',
    'attachments': [{'type': 'image', 'payload': {'url': 'https://f.zalo.me/a.jpg'}}],
}
wait_for(oa._on_staff(oa_event('oa_send_image', image_message)))
check("Zalo OA: the echo of the bot's own photo is dropped", len(oa_events) == 1, oa_events)
send_text_event = {
    'event_name': 'oa_send_text',
    'sender': {'id': OA_ID},
    'recipient': {'id': USER_ID},
}
check(
    'Zalo OA: the OA of an oa_send_* event is its sender',
    zalo_oa_bot._oa_of(send_text_event) == OA_ID,
)

# --- 4. Messenger: is_echo messages take the staff path
PAGE_ID = '1234567890123'
PSID = '24987361234567890'
page_events = []


async def on_page_event(kind, payload):
    page_events.append((kind, payload))


async def fake_page_download(client, url):
    return b'\xff\xd8\xff\xe0jpeg', 'image/jpeg'


page_bot = messenger_bot.MessengerBot(
    {'page_id': PAGE_ID, 'access_token': 'EAA' + 'x' * 60, 'app_secret': 'a' * 32},
    '',
    None,
    giau_trang_thai=True,
    event_fn=on_page_event,
    download_dir=str(DOWNLOADS),
)
page_bot._download = fake_page_download
page_bot._client = object()


def page_echo(message):
    return {'sender': {'id': PAGE_ID}, 'recipient': {'id': PSID}, 'message': message}


tagged_echo = {'mid': 'e1', 'is_echo': True, 'text': 'Dạ', 'metadata': messenger_bot.ECHO_TAG}
wait_for(page_bot._on_staff(page_echo(tagged_echo)))
check('Messenger: an echo tagged by the bot is dropped', page_events == [], page_events)
staff_photo = {
    'mid': 'e2',
    'is_echo': True,
    'attachments': [{'type': 'image', 'payload': {'url': 'https://scontent.xx/bang-gia.jpg?x=1'}}],
}
wait_for(page_bot._on_staff(page_echo(staff_photo)))
page_file = (page_events[0][1].get('files') or [{}])[0] if page_events else {}
check(
    "Messenger: a staff member's photo reaches the bot",
    len(page_events) == 1
    and page_events[0][1]['chat_id'] == PSID
    and page_file['kind'] == 'image'
    and page_file['name'] == 'bang-gia.jpg',
    page_events,
)

# --- 5. the runtime stores staff files as human rows, and the history keeps what they say
BOT = {
    'id': 'bot_s',
    'name': 'Shop bot',
    'brain': 'brain-bot',
    'channel': 'zalo_oa',
    'accounts': [],
}
chatbot_runtime.chatbot_store.get_bot = lambda bot_id: dict(BOT) if bot_id == 'bot_s' else None
chatbot_runtime._deps['describe'] = borrowed_eyes
second_quote = write_docx(DOWNLOADS / 'bao-gia-2.docx', 'Bao gia thang 11: Nuoc mam 1 lit 150.000d')


def customer_writes(text, message_id):
    conversations.ghi_su_kien(
        {
            'channel': 'zalo_oa',
            'account_id': 'acc-oa',
            'bot_id': 'bot_s',
            'external_chat_id': USER_ID,
            'sender_type': 'customer',
            'sender_name': 'Lan',
            'text': text,
            'external_message_id': message_id,
        }
    )


def staff_sends(message_id, files, text=None):
    event = {'chat_id': USER_ID, 'account_id': 'acc-oa', 'message_id': message_id}
    if text is not None:
        event['text'] = text
    event['platform'] = 'zalo_oa'
    event['files'] = files
    return wait_for(chatbot_runtime.record_staff_message('bot_s', event))


quote_files = [{'path': str(second_quote), 'kind': 'file', 'name': 'bao-gia-2.docx'}]
customer_writes('Cho em xin báo giá', 'c1')
stored = staff_sends('o9', quote_files, 'Em gửi chị báo giá ạ')
recent = conversations.tin_gan_day('zalo_oa', 'acc-oa', USER_ID, 10)
human_rows = [row for row in recent if row['sender_type'] == 'human']
check(
    'the staff file is one human row in the inbox',
    stored == 1 and len(human_rows) == 1,
    (stored, recent),
)
check(
    "the inbox row shows the file and the staff member's words",
    human_rows
    and 'đã tải về:' in human_rows[0]['text']
    and 'Em gửi chị báo giá ạ' in human_rows[0]['text']
    and human_rows[0]['message_type'] == 'file',
    human_rows,
)
repeat = staff_sends('o9', quote_files, 'Em gửi chị báo giá ạ')
check('the same message id is not filed twice', repeat == 0, repeat)
staff_sends('o10', [{'path': str(photo), 'kind': 'image'}])
customer_writes('Nước mắm 1 lít giá bao nhiêu?', 'c2')

history = chatbot_runtime.private_history(
    BOT, {'chat_id': USER_ID, 'account_id': 'acc-oa', 'message_id': 'c2'}, 30
)
bot_side = '\n'.join(turn['content'] for turn in history if turn['role'] == 'assistant')
check("the bot's history carries what the staff file says", '150.000d' in bot_side, history)
check("the bot's history carries what the staff photo shows", '85.000đ' in bot_side, history)
check("no server path reaches the bot's history", str(DOWNLOADS) not in bot_side, bot_side)

print()
if failures:
    print(f'{len(failures)} FAILED:')
    print('\n'.join('  - ' + name for name in failures))
    sys.exit(1)
print('OK - test_chat_staff_files: all pass')
