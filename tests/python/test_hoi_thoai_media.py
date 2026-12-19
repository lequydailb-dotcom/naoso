"""Ảnh và file khách gửi vào Hộp thư bot, phát qua `/conversations/{id}/media`.

    python tests/run.py hoi_thoai_media

Trước đây khách gửi ảnh thì Hộp thư chỉ ghi "image https://...jpg"; nay ảnh hiện ngay, file bấm là
tải. Các kênh bot (Telegram, Zalo Bot, Slack, WhatsApp...) lưu file của khách vào brain của bot và
ghi đường dẫn vào tin, nên giao diện cần một đường để lấy file ra. Đường đó đọc đĩa theo tham số do
người gọi đưa, vì vậy phần lớn bài này là kiểm an toàn: chỉ phát file THẬT SỰ nằm trong inbox/ hoặc
attachments/ của brain thuộc ĐÚNG hội thoại đang mở.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ht-media-')
BRAINS_DIR = tempfile.mkdtemp(prefix='naota-ht-media-brains-')
os.environ['BRAINS_DIR'] = BRAINS_DIR

OWN_BRAIN = os.path.join(BRAINS_DIR, 'brain')
OTHER_BRAIN = os.path.join(BRAINS_DIR, 'khac')
OWN_INBOX = os.path.join(OWN_BRAIN, 'inbox', 'khach')
OTHER_INBOX = os.path.join(OTHER_BRAIN, 'inbox', 'khach')
for folder in (OWN_INBOX, os.path.join(OWN_BRAIN, 'attachments'), OTHER_INBOX):
    os.makedirs(folder, exist_ok=True)

JPEG_MAGIC = b'\xff\xd8\xff'
PHOTO = os.path.join(OWN_INBOX, 'tg_anh.jpg')
SPREADSHEET = os.path.join(OWN_INBOX, 'bao-gia.xlsx')
PRIVATE_NOTE = os.path.join(OWN_BRAIN, 'bi-mat.md')
FOREIGN_PHOTO = os.path.join(OTHER_INBOX, 'cua-nguoi-khac.jpg')
SAMPLE_FILES = {
    PHOTO: JPEG_MAGIC + b'0' * 40,
    SPREADSHEET: b'PK' + b'0' * 40,
    PRIVATE_NOTE: b'khong duoc lo',
    FOREIGN_PHOTO: JPEG_MAGIC + b'1' * 40,
}
for path, payload in SAMPLE_FILES.items():
    with open(path, 'wb') as handle:
        handle.write(payload)

from fastapi.testclient import TestClient  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402
import main  # noqa: E402

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

failed = []


def expect(label, passed, shown=None):
    tail = '' if passed or shown is None else f'  [{shown}]'
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failed.append(label)


client = TestClient(main.app, base_url='http://localhost')
bot_id, create_error = chatbot_store.create_bot(
    {'name': 'Bot Áo', 'agent_slug': 'cskh', 'brain': OWN_BRAIN, 'token': '1:x'}
)
expect('tạo được bot', bool(bot_id) and not create_error, create_error)
written = conversations.ghi_su_kien(
    {
        'channel': 'telegram',
        'account_id': '1',
        'account_name': 'Bot Áo',
        'bot_id': bot_id,
        'external_chat_id': '777',
        'chat_type': 'private',
        'sender_type': 'customer',
        'sender_id': '777',
        'sender_name': 'Lan',
        'message_type': 'image',
        'text': f'[Người dùng gửi ảnh qua Telegram, đã tải về: {PHOTO}]\nÁo này size M còn không?',
    }
)
conversation_id = written.get('conversation_id')
expect('ghi được tin ảnh', written.get('ok') and conversation_id, written)


def fetch(path, **query):
    query['p'] = path
    return client.get(f'/conversations/{conversation_id}/media', params=query)


def disposition(response):
    return response.headers.get('content-disposition') or ''


photo = fetch(PHOTO)
expect(
    'ảnh khách gửi xem được ngay (inline)',
    photo.status_code == 200 and photo.headers.get('content-disposition') == 'inline',
    (photo.status_code, photo.headers.get('content-disposition')),
)
expect('đúng nội dung ảnh', photo.content.startswith(JPEG_MAGIC))
sheet = fetch(SPREADSHEET)
expect(
    'file khách gửi tải về (attachment)',
    sheet.status_code == 200 and 'attachment' in disposition(sheet),
    sheet.headers.get('content-disposition'),
)
expect('ảnh với dl=1 cũng tải về', 'attachment' in disposition(fetch(PHOTO, dl=1)))

# Everything below must answer 404.
escape_attempts = [
    ('CANARY: ghi chú ngoài inbox/attachments KHÔNG đọc được', PRIVATE_NOTE),
    (
        'CANARY: leo thư mục bằng .. không được',
        os.path.join(OWN_INBOX, '..', '..', 'bi-mat.md'),
    ),
    ('CANARY: file trong brain KHÁC không đọc được', FOREIGN_PHOTO),
    ('CANARY: file hệ thống không đọc được', '/etc/passwd'),
]
for label, path in escape_attempts:
    expect(label, fetch(path).status_code == 404)
expect(
    'hội thoại không tồn tại: 404',
    client.get('/conversations/999999/media', params={'p': PHOTO}).status_code == 404,
)

# A symlink inside the inbox pointing outside: the path is resolved before the check, so it fails.
link_path = os.path.join(OWN_INBOX, 'lien-ket.md')
try:
    os.symlink(PRIVATE_NOTE, link_path)
except (OSError, NotImplementedError):
    print('bỏ qua: máy không tạo được symlink')
else:
    expect(
        'CANARY: symlink trong inbox trỏ ra ngoài không đọc được',
        fetch(link_path).status_code == 404,
    )

print()
if failed:
    print(f'ĐỎ {len(failed)} mục: ' + ', '.join(failed))
    sys.exit(1)
print('Tất cả xanh.')
