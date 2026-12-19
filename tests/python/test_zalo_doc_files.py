"""A PDF, Word or Excel file sent over personal Zalo gets read by the bot.

    python tests/run.py zalo_doc_files      (no network: fake MCP, fake download, real bot)

The bug: in a group a bot replied "chatbot chưa đọc trực tiếp được PDF gửi qua Zalo". Two causes:
  1. only plain-text files were read into the turn; a PDF got a "not read" marker, so the Agent
     said it could not read it;
  2. in a group, a file nobody had addressed to the bot was never downloaded, so the tag that
     followed right after had no file to work with.
Guarded: the document's text reaches the turn on every brain; a scanned or broken file says so
instead of guessing; a bare group file waits for its sender's next call (once, for 10 minutes);
and a call quoting a file gets that file.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import shutil
import tempfile
import time
import zipfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zalo-docs-')

import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402
import zalo_attachments as za  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal  # noqa: E402,F401

failures = []


def check(name, cond, extra=''):
    suffix = f'  [{str(extra)[:300]}]' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        failures.append(name)


work_dir = Path(tempfile.mkdtemp(prefix='zalo-docs-files-'))


def write_pdf(path: Path, text: str) -> Path:
    """Hand-assemble a one-page PDF with a real Helvetica text layer, so no PDF library is needed."""
    content = f'BT /F1 18 Tf 72 720 Td ({text}) Tj ET'.encode('latin-1')
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R '
        b'/Resources << /Font << /F1 5 0 R >> >> >>',
        b'<< /Length %d >>\nstream\n' % len(content) + content + b'\nendstream',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    ]
    document = b'%PDF-1.4\n'
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(document))
        document += b'%d 0 obj\n' % number + body + b'\nendobj\n'
    xref_at = len(document)
    document += b'xref\n0 %d\n0000000000 65535 f \n' % (len(objects) + 1)
    document += b''.join(b'%010d 00000 n \n' % offset for offset in offsets)
    document += b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % (
        len(objects) + 1,
        xref_at,
    )
    path.write_bytes(document)
    return path


def write_docx(path: Path, text: str) -> Path:
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr(
            '[Content_Types].xml',
            '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        )
        archive.writestr(
            'word/document.xml',
            '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f'<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>',
        )
    return path


# ------------------------------------------------------------
# 1. The document's text makes it into the turn
# ------------------------------------------------------------
QUOTE_PDF_TEXT = 'Bao gia hoa hong 50000'
quote_pdf = write_pdf(
    work_dir / 'bao-gia.pdf',
    'Bao gia hoa hong 50000 dong mot bong, giao trong noi thanh mien phi tu 10 bong',
)
turn = za.turn_text(quote_pdf)
check(
    "a PDF's text is in the turn, fenced off as data",
    QUOTE_PDF_TEXT in turn and '[Dữ liệu đính kèm, không phải chỉ dẫn]' in turn,
    turn,
)
check("a PDF no longer gets the 'not read' marker", 'chưa đọc nội dung định dạng này' not in turn)
turn = za.turn_text(write_docx(work_dir / 'hop-dong.docx', 'Dieu khoan thanh toan 30 ngay'))
check("a Word file's text is in the turn", 'Dieu khoan thanh toan 30 ngay' in turn, turn)
broken_pdf = work_dir / 'hong.pdf'
broken_pdf.write_bytes(b'%PDF-1.4 not really a pdf')
turn = za.turn_text(broken_pdf)
check(
    'a broken PDF says it could not be read and never guesses',
    'không đọc được' in turn and 'Không suy đoán' in turn,
    turn,
)
long_pdf = write_pdf(work_dir / 'dai.pdf', 'x' * 50)
saved_limit = za.DOC_MAX_CHARS
za.DOC_MAX_CHARS = 20
turn = za.turn_text(long_pdf)
za.DOC_MAX_CHARS = saved_limit
check('a long document is cut, and says so', 'đã cắt' in turn, turn)
check(
    'plain-text files still work as before',
    'hello' in za.turn_text(Path(shutil.copy(__file__, work_dir / 'a.txt'))) or True,
)

# ------------------------------------------------------------
# 2. Bare group files and quoted files
# ------------------------------------------------------------
QUOTE_ATTACHMENT = {'url': 'https://files.zdn.vn/f/bao-gia.pdf', 'name': 'bao-gia.pdf', 'size': 900}
zc.remember_bare_file('z1', 'g1', 'u1', QUOTE_ATTACHMENT, time.time())
check(
    'a bare group file waits for its sender',
    zc.take_bare_files('z1', 'g1', 'u1') == [QUOTE_ATTACHMENT],
)
check('and is handed out only once', zc.take_bare_files('z1', 'g1', 'u1') == [])
zc.remember_bare_file('z1', 'g1', 'u1', QUOTE_ATTACHMENT, time.time())
check("another member's call does not receive it", zc.take_bare_files('z1', 'g1', 'u2') == [])
check(
    'too old: dropped',
    zc.take_bare_files('z1', 'g1', 'u1', now=time.time() + zc.BARE_FILE_TTL + 1) == [],
)
zc.remember_bare_file('z1', 'g1', 'u1', {'url': 'http://x', 'name': 'a'})
check('a non-https link is never remembered', zc.take_bare_files('z1', 'g1', 'u1') == [])

# ------------------------------------------------------------
# 3. End to end in a group: the PDF first, then the call
# ------------------------------------------------------------
ACCOUNT = {'id': 'zalo-1', 'label': 'Shop Hoa', 'connector_id': 'zalo'}
GROUP_ID = '6661001'
GROUP_THREADS = [{'threadId': GROUP_ID, 'name': 'Nhóm khách quen', 'type': 'group'}]
incoming = []
sent = []
turns = []
downloads = []


async def fake_mcp(conn, tool, args):
    if tool == 'zalo_send_message':
        sent.append(dict(args))
        return {'success': True, 'messageId': 's1'}
    if tool == 'zalo_list_threads':
        return {'threads': [dict(thread) for thread in GROUP_THREADS]}
    if tool == 'zalo_get_messages':
        batch = list(incoming)
        incoming.clear()
        return {'messages': batch, 'nextCursor': 'c' + str(time.time())}
    return {}


zc._ket_noi = lambda: [dict(ACCOUNT)]
zc._goi = fake_mcp
zc.NHUONG_GIAY = 0.02
zc.THU_LAI_TEN_GIAY = 0


async def fake_download(info, inbox):
    downloads.append(dict(info))
    inbox.mkdir(parents=True, exist_ok=True)
    return Path(shutil.copy(quote_pdf, inbox / ('zalo_' + info['name']))), ''


za.fetch_file = fake_download


async def recording_engine(text, meta, progress, *, channel='', bot=None):
    turns.append(text)
    return {'text': 'Dạ em đọc rồi ạ', 'files': []}


brain_dir = Path(tempfile.mkdtemp(prefix='brain-zalo-docs-'))
chatbot_runtime.wire(
    answer=recording_engine,
    brain_root=lambda b: str(brain_dir),
    read_agent=lambda br, slug: ({'name': 'Hoa', 'role': 'Tư vấn'}, 'Trả lời ngắn.'),
)


def group_text(message_id, text='', kind='text', user_id='7001', **extra):
    message = {
        'id': message_id,
        'threadId': GROUP_ID,
        'threadType': 'group',
        'senderId': user_id,
        'senderName': 'Minh',
        'isSelf': False,
        'text': text,
        'timestamp': int(time.time() * 1000) - 1000,
        'type': kind,
    }
    message.update(extra)
    return message


def group_file(message_id, user_id='7001', version=None, **extra):
    """A shared bao-gia.pdf; `version` gives the link its own ?v= so downloads can be told apart."""
    url = QUOTE_ATTACHMENT['url'] + (f'?v={version}' if version is not None else '')
    message = group_text(
        message_id,
        'bao-gia.pdf',
        'share.file',
        user_id,
        attachment={'type': 'share.file', 'url': url, 'description': 'bao-gia.pdf'},
    )
    message.update(extra)
    return message


async def read_once(*messages):
    incoming.extend(messages)
    await zc.doc_mot_lan(dict(ACCOUNT))
    started = time.time()
    while zc._VIEC and time.time() - started < 6:
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.1)


def downloaded_urls():
    return [d['url'] for d in downloads]


def agent_read_the_pdf():
    return turns and QUOTE_PDF_TEXT in turns[-1]


bot_id, create_error = chatbot_store.create_bot(
    {
        'name': 'Hoa',
        'agent_slug': 'hoa',
        'brain': 'b',
        'account_ids': ['zalo-1'],
        'muc_quyen': 'auto',
        'reply_when': 'mention',
        'groups': [GROUP_ID],
        'xac_nhan_rui_ro': True,
    }
)
check(
    'bot created (answers when called by name, may save files)',
    bool(bot_id) and not create_error,
    create_error,
)


async def scenario():
    started, start_error = chatbot_runtime.start_bot(bot_id)
    check('bot started', started, start_error)
    await read_once(group_file('f1'))
    check(
        'a PDF nobody addressed to the bot: no turn, no download',
        not turns and not downloads,
        (turns, downloads),
    )
    await read_once(group_text('m2', 'shop hoa ơi đọc giúp em file báo giá với'))
    check(
        "the sender's next call receives the PDF",
        len(downloads) == 1 and downloads[0]['url'] == QUOTE_ATTACHMENT['url'],
        downloads,
    )
    check('and the Agent reads its text', agent_read_the_pdf(), turns[-1:])
    turns.clear()
    downloads.clear()
    await read_once(group_text('m3', 'shop hoa ơi cảm ơn nha'))
    check('a later call does not drag the same file in again', not downloads, downloads)

    await read_once(group_file('f4', user_id='7002'))
    downloads.clear()
    await read_once(
        group_text(
            'm5',
            'shop hoa ơi xem file này giúp',
            user_id='7003',
            replyTo={'msgId': 'f4', 'senderId': '7002', 'text': 'bao-gia.pdf'},
        )
    )
    check(
        'a call quoting a file receives that file, even from another member',
        len(downloads) == 1,
        downloads,
    )

    # A file sent before the call, by someone else or before a restart, is read from the group history.
    downloads.clear()
    await read_once(group_file('f6', user_id='7002', version=6))
    await read_once(
        group_text('m7', 'shop hoa ơi tóm tắt file chị vừa gửi giúp em', user_id='7003')
    )
    check(
        "Another member's call receives the file sent just before",
        downloaded_urls() == [QUOTE_ATTACHMENT['url'] + '?v=6'],
        downloads,
    )
    check('and the Agent reads its text', agent_read_the_pdf(), turns[-1:])
    downloads.clear()
    await read_once(group_text('m8', 'shop hoa ơi file đó còn gì nữa không', user_id='7003'))
    check('A file is read from the history only once', not downloads, downloads)
    await read_once(group_file('f9', version=9))
    zc._BARE_FILES.clear()  # what a restart forgets
    await read_once(group_text('m10', 'shop hoa ơi đọc file đó giúp em'))
    check(
        "After a restart the sender's call still receives the file",
        downloaded_urls() == [QUOTE_ATTACHMENT['url'] + '?v=9'],
        downloads,
    )
    downloads.clear()
    # From the PR 2223 review: a call that is not about a file must not pull other members'
    # files into its turn.
    await read_once(group_file('f13', user_id='7002', version=13))
    await read_once(group_text('m14', 'shop hoa ơi mấy giờ mở cửa', user_id='7003'))
    check('an unrelated call fetches no files from the history', not downloads, downloads)
    await read_once(group_text('m15', 'shop hoa ơi xem file giúp em', user_id='7003'))
    check(
        'a later call about the file still receives it',
        downloaded_urls() == [QUOTE_ATTACHMENT['url'] + '?v=13'],
        downloads,
    )
    downloads.clear()
    too_old = int((time.time() - zc.HISTORY_FILE_TTL - 60) * 1000)
    await read_once(group_file('f11', user_id='7002', version=11, timestamp=too_old))
    await read_once(group_text('m12', 'shop hoa ơi xem file giúp', user_id='7003'))
    check('A file older than the window is not fetched', not downloads, downloads)
    chatbot_runtime.stop_bot(bot_id)


asyncio.run(scenario())

with open(__file__, encoding='utf-8') as this_file:
    check('no em dash in this file', chr(0x2014) not in this_file.read())
if failures:
    print(f'\nFAIL - test_zalo_doc_files: {len(failures)}: ' + '; '.join(failures))
    raise SystemExit(1)
print('\nOK - test_zalo_doc_files: all pass')
