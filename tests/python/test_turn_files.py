"""collect_turn_files picks up files EMBEDDED by a RELATIVE vault path and attaches them to the right chat.

    python tests/run.py turn_files

No network. Regression: images Naota creates are saved under attachments/ and referenced by a
relative path such as ![](attachments/x.png). They were not attached automatically, so the
engine had to curl them itself and ended up sending to the first Telegram ID it knew (the bot
owner) instead of the person in the chat.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import os
import sys
import tempfile
import time
import asyncio
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-turnfiles-'))

import channel_context  # noqa: E402
from telegram_bot import TelegramBot  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


PNG_HEADER = b'\x89PNG\r\n\x1a\n'


def fake_png(path, filler):
    """A tiny file that passes is_file() with a non-zero size."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(PNG_HEADER + filler)
    return path


def norm(path):
    return os.path.normpath(str(path))


vault = Path(tempfile.mkdtemp(prefix='naota-vault-'))
turn_started = time.time() - 1  # files modified after (turn_started - 2) count as new


def files_in_reply(reply, with_vault=True):
    """Run the collector on `reply` and return the normalised paths it found."""
    extra = {'vault_root': str(vault)} if with_vault else {}
    found = channel_context.collect_turn_files(reply, [], turn_started, cwd=os.getcwd(), **extra)
    return [norm(p) for p in found]


new_image = fake_png(vault / 'attachments' / 'naota-img-20260720-abc123.png', b'0' * 64)
relative_reply = f'Đã tạo ảnh con mèo cho anh nhé ![con mèo](attachments/{new_image.name})'

# 1. A relative embed inside the vault resolves to the absolute file.
check(
    'nhúng tương đối: bắt được ảnh trong attachments',
    norm(new_image) in files_in_reply(relative_reply),
)

# 2. Without a vault root there is nothing safe to resolve against, so no guessing.
check(
    'không vault_root: bỏ qua path tương đối',
    norm(new_image) not in files_in_reply(relative_reply, with_vault=False),
)

# 3. Absolute paths keep working as before.
check('path tuyệt đối vẫn bắt', norm(new_image) in files_in_reply(f'File nằm ở {norm(new_image)}'))

# 4. An http(s) image in markdown is not a local file.
check(
    'URL không bị thu làm file',
    files_in_reply('Xem tại ![logo](https://example.com/logo.png) nhé') == [],
)

# 5. A ../ path that climbs out of the vault is refused.
outside_file = Path(tempfile.mkdtemp(prefix='naota-outside-')) / 'secret.txt'
outside_file.write_text('bí mật', encoding='utf-8')
escaping_path = os.path.relpath(outside_file, vault).replace(os.sep, '/')
check(
    'chống thoát vault: ../ ra ngoài bị chặn',
    norm(outside_file) not in files_in_reply(f'tài liệu ![x]({escaping_path})'),
)

# 6. A file older than the turn is not sent again.
stale_image = fake_png(vault / 'attachments' / 'cu.png', b'0' * 32)
os.utime(stale_image, (turn_started - 100, turn_started - 100))
check(
    'file cũ không auto-gửi lại',
    norm(stale_image) not in files_in_reply(f'ảnh cũ ![cu](attachments/{stale_image.name})'),
)

# 7. Real regression: a "99 - Attachments" folder with spaces (ChatGPT/Codex over Telegram).
SPACED_REL = '99 - Attachments/claude-workforce-vietnamese-4x5.png'
spaced_image = fake_png(vault / SPACED_REL, b'1' * 64)
spaced_reply = f'![claude workforce tiếng việt]({SPACED_REL})'
spaced_found = channel_context.collect_turn_files(
    spaced_reply, [], turn_started, cwd=os.getcwd(), vault_root=str(vault)
)
check(
    'markdown path có khoảng trắng được bắt',
    norm(spaced_image) in [norm(p) for p in spaced_found],
)


def strip_attached(text):
    return channel_context.strip_attached_media(text, spaced_found, str(vault))


# 8. Once attached, the local image markdown leaves the text so Telegram shows only the photo.
check('đã attach thì bỏ markdown ảnh local', strip_attached(spaced_reply) == '')
check(
    'giữ phần lời, chỉ bỏ markdown ảnh',
    strip_attached('Đã tạo ảnh cho anh:\n' + spaced_reply) == 'Đã tạo ảnh cho anh:',
)

# 9. An <angle-bracketed> path also works; web images and plain links stay in the text.
check(
    'markdown path có khoảng trắng bọc <> được bắt',
    norm(spaced_image) in files_in_reply(f'![ảnh](<{SPACED_REL}>)'),
)
WEB_IMAGE = '![ảnh web](https://example.com/a.png)'
check('ảnh URL không bị xoá', strip_attached(WEB_IMAGE) == WEB_IMAGE)
check(
    'link thường không bị xoá', strip_attached(f'[mở file]({SPACED_REL})').startswith('[mở file]')
)

# 10. A reply that is only a file: Telegram must not send an empty-text message before it.
texts_sent = []
files_sent = []


async def answer_with_file_only(text, meta, progress):
    return {'text': '', 'files': [str(spaced_image)]}


async def do_nothing(*args, **kwargs):
    return None


async def record_text(client, chat, text, reply_markup=None):
    texts_sent.append(text)


async def record_file(path, caption='', chat=None):
    files_sent.append((path, chat))
    return True, ''


bot = TelegramBot('fake-token', '123', answer_with_file_only)
bot._typing = do_nothing
bot._send_status = do_nothing
bot._del_msg = do_nothing
bot._send = record_text
bot.send_file = record_file
asyncio.run(bot._handle_turn(object(), '123', 'tạo ảnh', {'chat_id': '123'}))
check('reply chỉ có file: không gửi text rỗng', texts_sent == [])
check('reply chỉ có file: vẫn gửi ảnh đúng chat', files_sent == [(str(spaced_image), '123')])

if failures:
    print(f'\nFAIL - {len(failures)} test: {failures}')
    sys.exit(1)
print('\nOK - test_turn_files: tất cả pass')
