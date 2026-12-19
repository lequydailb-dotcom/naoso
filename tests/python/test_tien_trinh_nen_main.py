"""How main.py wires up background jobs: the finish notice reaches the right channel, a follow-up
turn opens, and there is a depth cap.

Run with `python tests/run.py tien_trinh_nen_main`.
"""

import os
import tempfile
import time

from _paths import ROOT, SERVER  # noqa: E402,F401

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-ttnm-'))
import asyncio  # noqa: E402

import main  # noqa: E402
import tien_trinh_nen as T  # noqa: E402

fails = []


def check(name, cond, extra=''):
    shown = f'  [{extra}]' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        fails.append(name)


notices = []  # (owner, text, kwargs) handed to _notify_owner
follow_ups = []  # (prompt, depth) handed to the web chat's follow-up runner
bell = []  # (owner, text, kwargs) dropped into the inbox


async def fake_notify_owner(owner, text, **kwargs):
    notices.append((owner, text, kwargs))
    return True, ''


async def web_follow_up(text, depth):
    follow_ups.append((text, depth))


async def fake_inbox(owner, text, **kwargs):
    bell.append((owner, text, kwargs))
    return {'id': 'i1'}


main._notify_owner = fake_notify_owner
main._NOI_TIEP_WEB['s1'] = web_follow_up

brain_root = tempfile.mkdtemp(prefix='naota-ttnm-brain-')
os.makedirs(os.path.join(brain_root, 'exports'))
new_video = os.path.join(brain_root, 'exports', 'gioi-thieu.mp4')
open(new_video, 'w').close()


def finished_job(**overrides):
    """A job record as tien_trinh_nen hands it over: done after about four minutes."""
    now = time.time()
    job = {
        'id': 'j1',
        'pgid': 1,
        'mo_ta': 'ffmpeg -i in.mp4 out.mp4',
        'cwd': brain_root,
        'brain_root': brain_root,
        'chat_id': 'web:s1',
        'bat_dau': now - 250,
        'ket_thuc': now,
        'trang_thai': 'xong',
        'sau_khi_xong': 'ghép tiếng, gửi video',
        'noi_tiep': True,
        'do_sau': 0,
        'file_moi': [new_video],
    }
    job.update(overrides)
    return job


def finish(**overrides):
    notices.clear()
    follow_ups.clear()

    async def go():
        await main._khi_tien_trinh_xong(finished_job(**overrides))
        # The follow-up turn is started with create_task; give it a moment to run.
        await asyncio.sleep(0.05)

    asyncio.run(go())


def last_text():
    return notices[-1][1] if notices else ''


def last_card():
    return (notices[-1][2].get('viec') or {}) if notices else {}


def long_turn_done(turn_id, prompt, answer, seconds):
    asyncio.run(main._bao_luot_dai_xong('s1', 'brain', turn_id, prompt, answer, seconds))


# 1. Done, with a follow-up instruction, from a web chat: notify and open a follow-up turn.
finish()
check('báo xong về đúng khung chat đã giao', notices and notices[-1][0] == 'web:s1')
check(
    'báo xong mang thẻ việc chạy nền (kind job, done)',
    last_card().get('kind') == 'job' and last_card().get('status') == 'done',
)
check(
    'báo xong có link file mới, đường dẫn tương đối trong brain',
    bool(notices) and '[gioi-thieu.mp4](exports/gioi-thieu.mp4)' in last_text(),
    last_text(),
)
check('báo xong nói thời gian chạy', bool(notices) and '4 phút' in last_text(), last_text())
check('mở lượt nối tiếp đúng một lần', len(follow_ups) == 1)
check(
    'lượt nối tiếp mang lời dặn và độ sâu +1',
    bool(follow_ups)
    and 'Làm tiếp: ghép tiếng, gửi video' in follow_ups[0][0]
    and follow_ups[0][1] == 1,
)

# 2. Depth cap reached: notify only, and invite the owner to say "làm tiếp".
finish(do_sau=T.TRAN_NOI_TIEP)
check('chạm trần độ sâu thì không tự mở lượt nữa', follow_ups == [])
check("chạm trần thì mời nhắn 'làm tiếp'", bool(notices) and 'làm tiếp' in last_text())

# 3. No instruction and no promise: notify only.
finish(noi_tiep=False, sau_khi_xong='')
check('không dặn không hứa thì chỉ báo, không mở lượt', len(notices) == 1 and follow_ups == [])

# 4. Telegram has no automatic follow-up turn, so it invites "làm tiếp" instead.
finish(chat_id='12345')
check('Telegram: báo về đúng chat_id', bool(notices) and notices[-1][0] == '12345')
check(
    "Telegram: không tự mở lượt, mời nhắn 'làm tiếp'",
    follow_ups == [] and 'làm tiếp' in last_text(),
)

# 5. Stopped: the card says cancelled and nothing follows.
finish(trang_thai='huy')
check(
    'bị dừng thì thẻ cancelled và không nối tiếp',
    (notices[-1][2].get('viec') or {}).get('status') == 'cancelled' and follow_ups == [],
)

# 6. The "watching it" line is empty when nothing runs in the background.
watching = asyncio.run(main._nhan_nuoi_tien_trinh('chat:khong-co:1', 'brain', 'web:s9', 'xong'))
check('không có gì chạy ngầm thì không báo gì', watching == '')

# 7. The Telegram handler does not promise to carry on by itself.
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
check('Telegram nhận theo dõi với tu_lam_tiep=False', 'tu_lam_tiep=False' in main_source)

# 8. A long chat turn, or a background job's follow-up, rings the bell when it ends.
main._bo_vao_hom_thu = fake_inbox
os.environ.pop('NAOTA_LONG_TURN_NOTIFY_S', None)
long_turn_done('chat:s1:1', 'hi', 'Hello', 12)
check('a short turn does not ring the bell', bell == [])
long_turn_done(
    'chat:s1:2',
    'make the video',
    '**Video is ready**\n[video.mp4](exports/video.mp4)',
    640,
)
check(
    'a long turn leaves its answer in the bell of its own chat',
    bool(bell) and bell[-1][0] == 'web:s1',
)
bell_options = bell[-1][2] if bell else {}
check(
    'the notice pushes only where Naota is not on screen, once per turn',
    bell_options.get('push_if_away') is True and bell_options.get('dedup') == 'turn:chat:s1:2',
)
check(
    'the notice says how long it took',
    '10' in str(bell_options.get('label') or ''),
    bell_options.get('label'),
)
bell.clear()
long_turn_done(
    'chat:s1:3',
    main.turn_done_notice.FOLLOWUP_HEAD + ' ffmpeg',
    'Added the audio, here it is',
    20,
)
check("a background job's follow-up rings however short", len(bell) == 1)

if fails:
    raise SystemExit(f'\nFAIL - test_tien_trinh_nen_main: {len(fails)} lỗi')
print('\nOK - test_tien_trinh_nen_main: tất cả pass')
