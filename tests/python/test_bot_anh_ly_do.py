"""When a bot cannot see a customer's photo, the bot log says WHY.

    python tests/run.py bot_anh_ly_do      (no network)

Seen in practice: a Zalo group bot kept answering "Em không xem được ảnh kèm tin này", even after
the earlier fix. That sentence is the `_KEM_ANH` label, meaning Naota knew the message had a photo
but no photo reached the model. Four possibilities: the message carried no image link, the
download failed, the bot's brain takes no images (Antigravity, Grok Build), or the model refused
the image. Until this release the reason only went to the server's stderr, and with the bot on a
VPS nobody could read it. The reason now goes into the `canh_bao` field of the bot log.
"""

from _paths import SERVER  # noqa: E402  (also puts server/ on sys.path)
import asyncio
import contextlib
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-anhlydo-')
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import chatbot_runtime  # noqa: E402
import image_vision  # noqa: E402

failed = []


def check(label, passed, detail=''):
    print(('ok   ' if passed else 'FAIL ') + label + ('' if passed else f'  [{str(detail)[:300]}]'))
    if not passed:
        failed.append(label)


BRAIN = Path(tempfile.mkdtemp(prefix='naota-brain-anhlydo-'))
chatbot_runtime._deps['brain_root'] = lambda brain: BRAIN
GROUP_PHOTO = {
    'chat_id': 'g1',
    'chat_type': 'group',
    'user_id': 'u1',
    'co_anh': True,
    'message_id': 'm1',
}


async def no_wait(_seconds):
    return None


async def download_refused(url, folder, msg):
    return None, 'máy chủ ảnh trả HTTP 403 (link có thể đã hết hạn)'


async def download_works(url, folder, msg):
    target_dir = Path(folder)
    target_dir.mkdir(parents=True, exist_ok=True)
    picture = target_dir / 'ok.png'
    picture.write_bytes(b'\x89PNG\r\n\x1a\n')
    return picture, ''


def photo_turn(**meta_changes):
    """Runs anh_cho_bot for one group message; returns (text, paths, bot config after the turn)."""
    bot_config = {'brain': str(BRAIN)}
    meta = dict(GROUP_PHOTO, **meta_changes)
    text, paths = asyncio.run(chatbot_runtime.anh_cho_bot('@bot xem', meta, bot_config))
    return text, paths, bot_config


real_fetch = image_vision.fetch_image
real_sleep = chatbot_runtime.asyncio.sleep
chatbot_runtime.asyncio.sleep = no_wait
try:
    image_vision.fetch_image = download_refused
    text, paths, bot_config = photo_turn(image_url='https://f1.zdn.vn/a.jpg')
    check(
        'tải ảnh hỏng: lượt mang nhãn không xem được',
        paths == [] and text.startswith(chatbot_runtime._KEM_ANH),
        text,
    )
    check(
        'tải ảnh hỏng: lý do vào cfg cho nhật ký',
        'HTTP 403' in bot_config.get('_anh_loi', ''),
        bot_config,
    )

    _, _, bot_config = photo_turn(image_url='')
    check(
        'tin ảnh không kèm link: ghi rõ là thiếu link',
        'không kèm link' in bot_config.get('_anh_loi', ''),
        bot_config,
    )

    image_vision.fetch_image = download_works
    _, paths, bot_config = photo_turn(image_url='https://f1.zdn.vn/b.jpg', message_id='m2')
    check(
        'tải được ảnh: không ghi lý do nào',
        len(paths) == 1 and '_anh_loi' not in bot_config,
        bot_config,
    )
finally:
    image_vision.fetch_image = real_fetch
    chatbot_runtime.asyncio.sleep = real_sleep

# ---- wired into the log and into both of the bot's reply paths ----
runtime_source = (SERVER / 'chatbot_runtime.py').read_text(encoding='utf-8')
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'nhật ký bot gộp lý do ảnh vào canh_bao',
    "found.get('canh_bao_link'), cfg.get('_anh_loi'))" in runtime_source,
)
# The photo step runs in one asyncio.gather with the documents; the previous reason is still
# cleared before it starts.
cleared_at = runtime_source.find("cfg.pop('_anh_loi', None)")
photo_call = 'anh_cho_bot(prompt_text, gan_anh_cho(bot_id, meta, text), cfg)'
check(
    'mỗi lượt xoá lý do của lượt trước',
    cleared_at > 0 and runtime_source.find(photo_call, cleared_at) > cleared_at,
)
# Both cases now borrow another brain's eyes first (test_bot_mat_muon.py); the warning is still
# written when nobody can look on the bot's behalf.
check(
    'bộ não không nhận ảnh: cả hai đường trả lời mượn mắt, ghi cảnh báo khi không ai xem hộ',
    '_anh_khong_gui_duoc(prov), clock=clock)' in main_source
    and main_source.count('await _bot_prepare_photos(') == 2,
)
check(
    'model từ chối ảnh: cả hai đường trả lời ghi LỖI GỐC vào cảnh báo',
    'không nhận ảnh (lỗi gốc: {root_error}).' in main_source
    and main_source.count('await _bot_describe_refused_photos(') == 2,
)

import main  # noqa: E402

no_vision_warning = main._anh_khong_gui_duoc('antigravity-cli')
check(
    'câu cảnh báo bộ não không nhận ảnh chỉ đường đổi model',
    'không nhận ảnh' in no_vision_warning and 'Đổi model' in no_vision_warning,
)

print()
if failed:
    print(f'ĐỎ {len(failed)} mục: ' + ', '.join(failed))
    sys.exit(1)
print('Tất cả xanh.')
