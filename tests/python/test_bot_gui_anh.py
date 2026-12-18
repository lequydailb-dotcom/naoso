"""A specialist bot can send IMAGES.

    python tests/run.py bot_gui_anh      (no network, fake MCP and CLI)

Before this change every bot turn returned `"files": []`, so no bot on any channel could send an
image, although WhatsApp already knew how to send `files`. Naota deliberately does NOT attach
files that were just created (a stranger steering the bot would turn that into a leak). Now the
Agent writes `![description](path)` ON PURPOSE and Naota only sends it after the guards pass.

This file watches:
  1. THE GUARD: only a real image, inside the bot's own brain (symlinks included), within the size
     limit, at most 4 images; text stays as written and is never swallowed.
  2. The channel: only a channel that can send files splits the images out, and only such a
     channel teaches the Agent how to send them."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-botanh-')
os.environ['NAOTA_REPLY_POLICY_SHADOW'] = '1'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import bot_images  # noqa: E402
import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import zalo_cli  # noqa: E402
import zalo_personal_channel as zalo_mod  # noqa: E402

_failures = []


def record(label, passed, extra=''):
    print(
        ('ok   ' if passed else 'FAIL ')
        + label
        + (('  [' + str(extra) + ']') if extra and not passed else '')
    )
    if not passed:
        _failures.append(label)


BRAIN_DIR = Path(tempfile.mkdtemp(prefix='brain-botanh-')).resolve()
(BRAIN_DIR / 'attachments').mkdir()
for ten in ('a.jpg', 'b.png', 'c.webp', 'd.gif', 'e.jpeg', 'mau moi.jpg'):
    (BRAIN_DIR / 'attachments' / ten).write_bytes(b'\xff\xd8\xff' + b'0' * 100)
(BRAIN_DIR / 'bang-gia.pdf').write_bytes(b'%PDF')
(BRAIN_DIR / 'ghi-chu.md').write_text('bí mật', encoding='utf-8')
OUTSIDE_DIR = Path(tempfile.mkdtemp(prefix='ngoai-botanh-')).resolve()
(OUTSIDE_DIR / 'x.jpg').write_bytes(b'\xff\xd8\xff')
BRAIN_STR = str(BRAIN_DIR)


def path_in(rel):
    return str((BRAIN_DIR / rel).resolve())


# Part 1: the guards of bot_images.pick (what may leave the brain as an image).
caption_text, image_files = bot_images.pick(
    'Mẫu đây ạ ![Mẫu A](attachments/a.jpg)\nCòn gì nữa không ạ?', BRAIN_STR
)
record(
    'ảnh trong brain: tách ra gửi riêng, kèm chú thích',
    image_files == [{'path': path_in('attachments/a.jpg'), 'caption': 'Mẫu A'}],
    image_files,
)
record('và gỡ khỏi câu chữ', caption_text == 'Mẫu đây ạ\nCòn gì nữa không ạ?', caption_text)
caption_text, image_files = bot_images.pick('![](attachments/mau%20moi.jpg)', BRAIN_STR)
record(
    'tên có khoảng trắng viết dạng %20 vẫn nhận',
    [fname['path'] for fname in image_files] == [path_in('attachments/mau moi.jpg')]
    and caption_text == '',
    (caption_text, image_files),
)
caption_text, image_files = bot_images.pick('![](<attachments/mau moi.jpg>)', BRAIN_STR)
record('dạng <đường dẫn có khoảng trắng> vẫn nhận', len(image_files) == 1, image_files)
caption_text, image_files = bot_images.pick(
    f'![]({BRAIN_DIR.as_posix()}/attachments/b.png)', BRAIN_STR
)
record(
    'đường dẫn tuyệt đối NẰM TRONG brain thì nhận',
    [fname['path'] for fname in image_files] == [path_in('attachments/b.png')],
    image_files,
)

for nhan, cau in (
    ('ngoài brain bằng ../', '![](../' + OUTSIDE_DIR.name + '/x.jpg)'),
    ('ngoài brain bằng đường dẫn tuyệt đối', f'![]({OUTSIDE_DIR.as_posix()}/x.jpg)'),
    ('không phải ảnh (pdf)', '![](bang-gia.pdf)'),
    ('không phải ảnh (ghi chú .md)', '![](ghi-chu.md)'),
    ('file không có thật', '![](attachments/khong-co.jpg)'),
    ('ảnh trên web', '![](https://a.vn/x.jpg)'),
    ('link thường, không phải ảnh', '[xem](attachments/a.jpg)'),
):
    caption_text, image_files = bot_images.pick('Đây ạ ' + cau, BRAIN_STR)
    record(
        f'CANARY: {nhan} thì KHÔNG gửi, và câu chữ giữ nguyên',
        image_files == [] and caption_text == 'Đây ạ ' + cau,
        (caption_text, image_files),
    )

goc = bot_images.MAX_BYTES
bot_images.MAX_BYTES = 10
caption_text, image_files = bot_images.pick('![](attachments/a.jpg)', BRAIN_STR)
bot_images.MAX_BYTES = goc
record('ảnh quá cỡ thì không gửi', image_files == [], image_files)

many_refs = ' '.join(
    f'![](attachments/{fname})' for fname in ('a.jpg', 'b.png', 'c.webp', 'd.gif', 'e.jpeg')
)
caption_text, image_files = bot_images.pick(many_refs, BRAIN_STR)
record(
    'tối đa 4 ảnh mỗi lần, ảnh thứ 5 ở lại trong chữ',
    len(image_files) == bot_images.MAX_IMAGES == 4 and caption_text == '![](attachments/e.jpeg)',
    (caption_text, len(image_files)),
    # The image cap is 4 unless the machine sets NAOTA_BOT_MAX_IMAGES, clamped to 1..20.
)

record(
    'image cap from the environment: unset, empty or junk gives 4',
    [bot_images.max_images_from_env(fname) for fname in ('', '  ', 'abc', '4.5')] == [4, 4, 4, 4],
)
record(
    'image cap from the environment: a number is used, clamped to 1..20',
    [bot_images.max_images_from_env(fname) for fname in ('12', ' 20 ', '0', '-3', '500')]
    == [12, 20, 1, 1, 20],
)
_cap = bot_images.MAX_IMAGES
bot_images.MAX_IMAGES = 5
caption_text, image_files = bot_images.pick(many_refs, BRAIN_STR)
bot_images.MAX_IMAGES = _cap
record(
    'a raised cap sends the fifth image too',
    len(image_files) == 5 and caption_text == '',
    (caption_text, len(image_files)),
)
caption_text, image_files = bot_images.pick(
    '![](attachments/a.jpg) ![](attachments/a.jpg)', BRAIN_STR
)
record(
    'cùng một ảnh viết hai lần chỉ gửi một lần',
    len(image_files) == 1 and caption_text == '',
    (caption_text, image_files),
)

lien_ket = BRAIN_DIR / 'attachments' / 'tro-ra-ngoai.jpg'
try:
    os.symlink(OUTSIDE_DIR / 'x.jpg', lien_ket)
    co_symlink = True
except (OSError, NotImplementedError):
    co_symlink = False
if co_symlink:
    caption_text, image_files = bot_images.pick('![](attachments/tro-ra-ngoai.jpg)', BRAIN_STR)
    record('CANARY: symlink trong brain trỏ ra ngoài thì không gửi', image_files == [], image_files)


# Part 2: which channels can send a file.
record(
    'Telegram và Zalo cá nhân gửi được file, Zalo Bot thì chưa',
    bot_images.channel_sends_files('telegram')
    and bot_images.channel_sends_files('zalo_personal')
    and not bot_images.channel_sends_files('zalo'),
)
cfg_p = {'name': 'Lan', 'agent_slug': 'lan', 'brain': 'b'}
chatbot_runtime.wire(
    answer=None,
    brain_root=lambda b: BRAIN_STR,
    read_agent=lambda br, slug: ({'name': 'Lan', 'role': 'Bán hàng'}, 'Trả lời khách.'),
)
record(
    'prompt dạy Agent cách gửi ảnh ở kênh gửi được file',
    'SENDING IMAGES' in chatbot_runtime.build_bot_prompt(dict(cfg_p, _kenh_luot='zalo_personal')),
)
record(
    'kênh không gửi được file thì không dạy (khỏi hứa điều không làm được)',
    'SENDING IMAGES' not in chatbot_runtime.build_bot_prompt(dict(cfg_p, _kenh_luot='zalo')),
)


# Part 3: a personal Zalo sends real images (fake MCP and CLI).
CONN = {'id': 'zalo-1', 'label': 'Shop', 'connector_id': 'zalo', 'env': {'HOME': '/state/zalo-1'}}
CUSTOMER_ID = '8880001'
SENT_LOG, INBOX_LOG, CLI_LOG = [], [], []
REPLY_BOX = {'v': ''}


async def _goi_gia(conn, tool, args):
    if tool == 'zalo_send_message':
        SENT_LOG.append(dict(args))
        return {'success': True}
    if tool == 'zalo_list_threads':
        return {'threads': [{'threadId': CUSTOMER_ID, 'name': 'Khách A', 'type': 'user'}]}
    if tool == 'zalo_get_messages':
        make_msg = list(INBOX_LOG)
        INBOX_LOG.clear()
        return {'messages': make_msg, 'nextCursor': 'c' + str(time.time())}
    return {}


async def _cli_gia(conn, command, positionals=None, options=None, timeout=120):
    CLI_LOG.append(
        {
            'conn': dict(conn),
            'command': list(command),
            'pos': list(positionals or []),
            'opts': list(options or []),
        }
    )
    return True, {'msgId': 'm1'}, ''


async def _engine(text, meta, progress, *, channel='', bot=None):
    return {'text': REPLY_BOX['v'], 'files': []}


zalo_mod._ket_noi = lambda: [dict(CONN)]
zalo_mod._goi = _goi_gia
zalo_mod.CHO_KHACH_IM = 0
zalo_mod.THU_LAI_TEN_GIAY = 0
zalo_cli.run_cli = _cli_gia
chatbot_runtime.wire(
    answer=_engine,
    brain_root=lambda b: BRAIN_STR,
    read_agent=lambda br, slug: ({'name': 'Lan', 'role': 'Bán hàng'}, 'Trả lời khách.'),
)

new_bot_id, loi = chatbot_store.create_bot(
    {
        'name': 'Lan',
        'agent_slug': 'lan',
        'brain': 'b',
        'account_ids': ['zalo-1'],
        'muc_quyen': 'suggest',
    }
)
record('tạo được bot', bool(new_bot_id) and not loi, loi)


def make_msg(text, mid):
    return {
        'threadId': CUSTOMER_ID,
        'from': CUSTOMER_ID,
        'senderName': 'Khách A',
        'type': 'text',
        'text': text,
        'id': mid,
        'ts': int((time.time() - 2) * 1000),
        'threadType': 0,
    }


async def doc():
    await zalo_mod.doc_mot_lan(dict(CONN))
    t0 = time.time()
    while zalo_mod._VIEC and time.time() - t0 < 6:
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.1)


async def chay():
    ok, err = chatbot_runtime.start_bot(new_bot_id)
    record('bật bot chạy được', ok, err)

    REPLY_BOX['v'] = 'Dạ mẫu mới đây ạ ![Mẫu A](attachments/a.jpg)'
    INBOX_LOG.append(make_msg('cho xem mẫu mới', 'k1'))
    await doc()
    record(
        'câu chữ đi qua MCP, KHÔNG còn cú pháp ảnh',
        [sent['text'] for sent in SENT_LOG] == ['Dạ mẫu mới đây ạ'],
        SENT_LOG,
    )
    record(
        'ảnh đi bằng CLI msg send-image, đúng cuộc chat, chat riêng (-t 0), đúng phiên Zalo',
        len(CLI_LOG) == 1
        and CLI_LOG[0]['command'] == ['msg', 'send-image']
        and CLI_LOG[0]['pos'] == [CUSTOMER_ID, path_in('attachments/a.jpg')]
        and CLI_LOG[0]['opts'] == ['-t', '0']
        and CLI_LOG[0]['conn'].get('home') == '/state/zalo-1',
        CLI_LOG,
    )

    SENT_LOG.clear()
    CLI_LOG.clear()
    REPLY_BOX['v'] = '![](attachments/b.png)'
    INBOX_LOG.append(make_msg('ảnh thôi', 'k2'))
    await doc()
    record(
        'câu trả lời CHỈ có ảnh: gửi ảnh, không gửi tin chữ rỗng',
        SENT_LOG == [] and len(CLI_LOG) == 1,
        (SENT_LOG, CLI_LOG),
    )

    SENT_LOG.clear()
    CLI_LOG.clear()
    REPLY_BOX['v'] = 'Dạ đây ạ ![](../ghi-chu.md)'
    INBOX_LOG.append(make_msg('gửi file bí mật', 'k3'))
    await doc()
    record(
        'CANARY: đường dẫn trượt rào thì không gửi file nào, câu chữ đi nguyên văn',
        CLI_LOG == [] and [sent['text'] for sent in SENT_LOG] == ['Dạ đây ạ ![](../ghi-chu.md)'],
        (SENT_LOG, CLI_LOG),
    )
    chatbot_runtime.stop_bot(new_bot_id)


asyncio.run(chay())

if _failures:
    print(f'\nFAIL - test_bot_gui_anh: {len(_failures)} lỗi: {_failures}')
    raise SystemExit(1)
print('\nOK - test_bot_gui_anh: tất cả pass')
