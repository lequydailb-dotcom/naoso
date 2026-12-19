"""A clip a customer sends on personal Zalo must reach the bot as still frames plus its speech.

    python tests/run.py zalo_video      (offline: the download is swapped for a local ffmpeg clip)

Background: a phone-repair shop's customer filmed the broken handset, and the bot replied twice
"em chưa xem được video", so the customer gave up and phoned. Two gaps caused it: `gop_tin`
threw away every message kind except text, photo and file when merging a turn, and no brain
accepts video input at all.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import itertools
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zvid-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channels  # noqa: E402,F401
import conversations  # noqa: E402,F401
import chatbot_runtime as cr  # noqa: E402
import video_vision as vv  # noqa: E402
import zalo_attachments  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal as zp  # noqa: E402

failed = []


def expect(label, passed, shown=''):
    tail = f'  [{shown}]' if shown and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failed.append(label)


CLIP_LINK = (
    'https://video-stal-6.dlmd.me/no/2c9e5b735641831fda50/2aOboR9Xeb9PE31B4QUW0oFTIZOZMexfPdDQaG2a'
)
CUSTOMER = 'Hoàng Lâm Vũ'
ACCOUNT = {'id': 'zalo-1', 'label': 'Trinh Trần GSM', 'connector_id': 'zalo'}
_msg_no = itertools.count(1)


def inbox_event(kind, words='', link=''):
    """One private inbox event from the customer; ids run v1, v2, ... in call order."""
    return {
        'chat_type': 'private',
        'message_type': kind,
        'text': words or link,
        'external_chat_id': 't1',
        'sender_id': 't1',
        'sender_name': CUSTOMER,
        'created_at': time.time(),
        'metadata': {'video_url': link} if link else {},
        'external_message_id': f'v{next(_msg_no)}',
        'sender_type': 'customer',
        'account_id': 'zalo-1',
    }


# --- part 1: a raw naota-zalo feed message becomes an inbox event that remembers the link ---
feed_msg = {
    'id': 'm1',
    'threadId': 't1',
    'threadType': 'dm',
    'senderId': 't1',
    'senderName': CUSTOMER,
    'text': CLIP_LINK,
    'timestamp': int(time.time() * 1000),
    'type': 'chat.video.msg',
    'attachment': {'type': 'chat.video.msg', 'url': CLIP_LINK, 'description': ''},
}
normalized = zc.chuan_hoa_tin(ACCOUNT, feed_msg, {'t1': {'name': CUSTOMER, 'type': 'dm'}})
expect(
    'feed video message turns into a video event',
    normalized and normalized['message_type'] == 'video',
    normalized,
)
expect(
    'CANARY: metadata.video_url holds the clip link',
    normalized and normalized['metadata'].get('video_url') == CLIP_LINK,
    normalized,
)

# --- part 2: merging private messages keeps the clip with the turn ---
merged = zc.gop_tin(
    [
        inbox_event('video', link=CLIP_LINK),
        inbox_event('text', 'Em lắp nó vào r'),
        inbox_event('text', 'Nma nó vẫn thế này'),
    ]
)
md = merged['metadata']
expect(
    'CANARY: clip followed by texts merges into a text turn that keeps the clip',
    merged['message_type'] == 'text' and md.get('video_url') == CLIP_LINK,
    merged,
)
expect(
    'the link is not mistaken for something the customer typed',
    CLIP_LINK not in merged['text'] and 'Em lắp nó vào r' in merged['text'],
    merged,
)
expect('the id of the video message travels with the turn', md.get('video_msg') == 'v1', merged)
lone = zc.gop_tin([inbox_event('video', link=CLIP_LINK)])
expect(
    'a clip on its own stays a video turn',
    lone['message_type'] == 'video' and lone['metadata'].get('video_url') == CLIP_LINK,
    lone,
)

# --- part 3: video_vision against a real clip built by ffmpeg, served from disk ---
work = Path(tempfile.mkdtemp(prefix='naota-zvid-clip-'))
sample = work / 'clip.mp4'
ffmpeg_ok = vv.available()


def make_sample(dest):
    picture = 'testsrc=duration=6:size=320x240:rate=10'
    tone = 'sine=frequency=440:duration=6'
    cmd = ['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', picture, '-f', 'lavfi', '-i', tone]
    cmd += ['-shortest', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(dest)]
    subprocess.run(cmd, check=True)


if ffmpeg_ok:
    make_sample(sample)

downloads = []
transcribed = []


async def stub_fetch(info, inbox, max_bytes=0):
    downloads.append((info.get('url'), max_bytes))
    if info.get('url') != CLIP_LINK:
        return None, 'máy chủ file trả HTTP 404 (link có thể đã hết hạn)'
    folder = Path(inbox)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f'zalo_x_{info["name"]}'
    shutil.copy(sample, target)
    return target, ''


async def stub_stt(data, name):
    transcribed.append((len(data), name))
    return {'ok': True, 'text': 'nó cứ kêu tạch tạch rồi tắt'}


zalo_attachments.fetch_file = stub_fetch
brain_dir = work / 'brain'
brain_dir.mkdir()
cr._deps['brain_root'] = lambda b: str(brain_dir)
cr._deps['transcribe'] = stub_stt
BOT_CFG = {'id': 'bot-x', 'brain': 'b'}
frames_dir = brain_dir / 'attachments' / 'zalo' / 't1'


def is_jpeg(p):
    p = Path(p)
    return p.exists() and p.read_bytes()[:3] == b'\xff\xd8\xff'


def ask_bot(words, meta):
    return asyncio.run(cr.anh_cho_bot(words, meta, BOT_CFG))


if not ffmpeg_ok:
    print('skip ffmpeg part: ffmpeg is not installed here')
else:
    seen = asyncio.run(vv.look(CLIP_LINK, frames_dir, 'v1', stub_stt))
    shots = seen['frames']
    stamps = [at for _path, at in shots]
    expect(
        'CANARY: the clip yields exactly vv.FRAMES frames',
        len(shots) == vv.FRAMES and not seen['why'],
        seen,
    )
    expect(
        'each frame is a jpg written inside the brain',
        all(is_jpeg(path) for path, _at in shots),
        seen,
    )
    expect(
        'frame times are ascending and reach past the 3s mark',
        stamps == sorted(stamps) and shots[-1][1] > 3,
        shots,
    )
    expect('no mp4 is left behind once frames are cut', not list(frames_dir.glob('*.mp4')))
    expect(
        'the download asks for the video-size limit',
        downloads and downloads[0][1] == vv.MAX_VIDEO_BYTES,
        downloads,
    )
    expect(
        'the audio track was sent to speech-to-text',
        transcribed and transcribed[0][0] > 0,
        transcribed,
    )
    summary = vv.note(seen)
    wanted = ('khung hình', '0:06', 'tạch tạch', 'không xem được video trực tiếp')
    expect(
        'the note mentions frames, clip length and what was said',
        all(piece in summary for piece in wanted),
        summary,
    )
    asyncio.run(vv.look(CLIP_LINK, frames_dir, 'v1', stub_stt))
    expect('asking for the same link again hits the cache', len(downloads) == 1, downloads)

    # Bot turn: the frames are the turn's pictures and the note precedes the customer's text.
    said, pics = ask_bot(
        'Nma nó vẫn thế này', {'chat_id': 't1', 'video_url': CLIP_LINK, 'message_id': 'v1'}
    )
    expect(
        'CANARY: anh_cho_bot passes the frames to the bot',
        len(pics) == vv.FRAMES and all(Path(p).exists() for p in pics),
        pics,
    )
    expect(
        'the note comes first, the customer text last',
        said.startswith('(khách gửi kèm một video') and said.endswith('Nma nó vẫn thế này'),
        said,
    )
    said, pics = ask_bot(
        'Anh xem hỗ trợ em với ạ',
        {'chat_id': 't1', 'video_url': CLIP_LINK, 'video_truoc': '12:45'},
    )
    expect(
        'a later turn tells the bot the clip arrived earlier',
        'lúc 12:45' in said and len(pics) == vv.FRAMES,
        said,
    )

dead_link = 'https://video-stal-6.dlmd.me/no/expired'
said, pics = ask_bot('Xem giúp em', {'chat_id': 't1', 'video_url': dead_link, 'message_id': 'v9'})
honest = ('KHÔNG xem được', 'Đừng nói như đã xem')
expect(
    'CANARY: an unreachable clip gives no pictures and a truthful note',
    not pics and all(piece in said for piece in honest) and said.endswith('Xem giúp em'),
    said,
)
expect(
    'the failure reason is stored for the bot log',
    'video' in str(BOT_CFG.get('_anh_loi') or ''),
    BOT_CFG,
)
expect(
    'missing ffmpeg also yields a truthful note',
    'ffmpeg' in vv.note({'frames': [], 'why': 'máy chủ Naota chưa cài ffmpeg'}),
)

# --- part 4: the running transport answers a private clip and recalls it on the next text ---
turns = []


async def stub_call(conn, tool, args):
    if tool == 'zalo_send_message':
        return {'success': True}
    return {}


async def record_turn(text, meta, progress):
    turns.append((text, dict(meta)))
    return {'text': 'Dạ em xem rồi ạ.', 'files': []}


zc._ket_noi = lambda: [dict(ACCOUNT)]
zc._goi = stub_call
zc.start = lambda: True


def first_turn():
    return turns[0] if turns else ('', {})


async def drive_transport():
    bot = zp.Transport(
        'zalo-1', [], record_turn, cfg_fn=lambda: {'id': 'bot-x', 'reply_when': 'mention'}
    )
    bot.start()

    await bot.xu_ly(inbox_event('video', link=CLIP_LINK))
    expect('CANARY: a lone private clip now gets to the bot', len(turns) == 1, turns)
    words, meta = first_turn()
    expect('that turn has the clip link in its meta', meta.get('video_url') == CLIP_LINK, meta)
    expect(
        'its text says a video came with no words, and hides the link',
        'video' in words and CLIP_LINK not in words,
        words,
    )

    turns.clear()
    await bot.xu_ly(inbox_event('text', 'Anh xem hỗ trợ em với ạ'))
    words, meta = first_turn()
    expect(
        'CANARY: the following text turn still carries that clip',
        meta.get('video_url') == CLIP_LINK and meta.get('video_truoc'),
        meta,
    )

    turns.clear()
    stale = time.time() - zc.ANH_RIENG_GIAY - 1
    zc._VIDEO_RIENG[('zalo-1', 't1')] = (stale, CLIP_LINK, 'v1')
    await bot.xu_ly(inbox_event('text', 'Cảm ơn ạ'))
    expect(
        'once ANH_RIENG_GIAY has passed the clip is dropped from the turn',
        turns and not turns[0][1].get('video_url'),
        turns,
    )

    turns.clear()
    group_clip = inbox_event('video', link=CLIP_LINK)
    group_clip.update(chat_type='group', external_chat_id='g1', sender_id='u9')
    await bot.xu_ly(group_clip)
    expect('a bare clip in a group stays unanswered as before', not turns, turns)
    bot.stop()


asyncio.run(drive_transport())

main_src = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
expect('main.py hooks speech-to-text up for videos', 'transcribe=_stt_nghe,' in main_src)
for path in (Path(__file__), ROOT / 'server' / 'video_vision.py'):
    expect(f'no em dash in {path.name}', chr(0x2014) not in path.read_text(encoding='utf-8'))

shutil.rmtree(work, ignore_errors=True)
print()
if failed:
    print(f'{len(failed)} FAIL')
    sys.exit(1)
print('Tất cả xanh.')
