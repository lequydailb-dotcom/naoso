"""Background work an engine leaves behind: Naota takes it over, reports when it ends, and carries
on by itself.

The bug that prompted it: "Đang render nền, xong mình ghép tiếng và gửi video", then silence. The
video finished at 14:57, and the owner only found out at 16:14 by asking "xong video chưa". This
test rebuilds that mechanism with REAL processes: an "engine" runs in its own session, starts a
command in the background and exits.

Run with `python tests/run.py tien_trinh_nen`.
"""

import os
import sys
import tempfile
import time

from _paths import ROOT, SERVER  # noqa: E402,F401

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ttn-')
import asyncio  # noqa: E402
import subprocess  # noqa: E402

import background_status  # noqa: E402
import tien_trinh_nen as T  # noqa: E402

fails = []


def check(name, cond, extra=''):
    shown = f'  [{extra}]' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        fails.append(name)


if os.name == 'nt':
    print('BỎ QUA: Windows không có nhóm tiến trình, mọi hàm là no-op.')
    sys.exit(0)

WORKDIR = tempfile.mkdtemp(prefix='naota-ttn-wd-')


def engine_leaving_behind(command: str) -> int:
    """Act like a CLI engine: run in its own session (as claude_cli, grok and agy do), start the
    command in the background, then exit. Returns the engine's pid, which leads the group."""
    shell = subprocess.Popen(
        ['sh', '-c', '(' + command + ') &\nexit 0'],
        cwd=WORKDIR,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    shell.wait()
    return shell.pid


def adopt(tag, chat, pid, **kwargs):
    T.ghi_nhom(tag, pid)
    return T.nhan_nuoi_theo_tag(tag, WORKDIR, chat, **kwargs)


def executable(path, body='#!/bin/sh\nsleep 3\n'):
    with open(path, 'w') as handle:
        handle.write(body)
    os.chmod(path, 0o755)


# ---- 1. The engine left a command running: it is taken over when the turn ends ----
render_pid = engine_leaving_behind('sleep 1.5; echo xong > video.mp4')
T.ghi_nhom('chat:abc:1', render_pid)
T.dat_loi_dan('web:abc', 'ghép tiếng, kiểm tra, gửi video')
adopted = T.nhan_nuoi_theo_tag('chat:abc:1', WORKDIR, 'web:abc', hua=False)
check('lệnh ngầm còn sống được nhận theo dõi', len(adopted) == 1, adopted)
render_job = adopted[0] if adopted else {}
described = render_job.get('mo_ta', '')
check(
    'mô tả là lệnh thật chứ không phải vỏ sh',
    'sleep' in described or 'sh' in described,
    render_job.get('mo_ta'),
)
check(
    'lời dặn op=then gắn vào việc và bật lượt nối tiếp',
    render_job.get('sau_khi_xong') == 'ghép tiếng, kiểm tra, gửi video'
    and render_job.get('noi_tiep') is True,
)
check('việc đang chạy hiện trong danh sách của khung chat', len(T.dang_chay('web:abc')) == 1)
check('chưa xong thì nhịp theo dõi không báo gì', T.kiem_mot_luot() == [])

# The status strip and the empty-promise gate both see this job.
strip = background_status.active_view([], [], [], chat_id='web:abc', jobs=T.dang_chay())
first_item = strip['items'][0]
check(
    'dải trạng thái đếm việc chạy nền là đang chạy',
    strip['running_count'] == 1 and first_item['kind'] == 'job' and first_item['mine'],
)
check(
    'có việc chạy nền thì KHÔNG coi lời hứa là hứa suông',
    background_status.has_pending_work(strip),
)

# Wait past the 1.5 s render so the whole group has exited.
time.sleep(2.2)
finished = T.kiem_mot_luot()
check(
    'nhóm chết hết thì báo xong đúng một lần',
    len(finished) == 1 and finished[0]['trang_thai'] == 'xong',
    finished,
)
new_files = finished[0].get('file_moi') if finished else ''
check(
    'báo xong kèm file mới sinh ra (video.mp4)',
    bool(finished) and any(path.endswith('video.mp4') for path in new_files or []),
    new_files,
)
check('nhịp sau không báo lại', T.kiem_mot_luot() == [])
check('hết việc thì danh sách đang chạy rỗng', T.dang_chay('web:abc') == [])

# ---- 2. Nothing left behind: nothing is adopted, and the instruction is dropped ----
quick = subprocess.Popen(['sh', '-c', 'exit 0'], start_new_session=True)
quick.wait()
T.ghi_nhom('chat:def:1', quick.pid)
T.dat_loi_dan('web:def', 'gửi file')
check(
    'không còn lệnh ngầm thì không nhận gì',
    T.nhan_nuoi_theo_tag('chat:def:1', WORKDIR, 'web:def') == [],
)
check(
    'lời dặn không có việc để gắn thì bị bỏ, không treo sang lượt sau',
    'web:def' not in T._LOI_DAN,
)

# ---- 3. A promise in the answer turns on the follow-up even without an instruction ----
promised = adopt('chat:ghi:1', 'web:ghi', engine_leaving_behind('sleep 5'), hua=True)
check(
    'lời hứa trong câu trả lời bật lượt nối tiếp',
    len(promised) == 1 and promised[0]['noi_tiep'] is True,
)

# ---- 4. An instruction given later (next turn) attaches to the running job ----
attached = T.gan_loi_dan_cho_viec_dang_chay('web:ghi', 'gửi video')
check(
    'dặn muộn gắn vào việc đang chạy',
    bool(attached) and attached.get('sau_khi_xong') == 'gửi video',
)

# ---- 5. Stopping a job ----
T.huy(promised[0]['id'])
time.sleep(0.5)
finished = T.kiem_mot_luot()
check(
    "dừng việc thì nhóm chết và báo 'huy'",
    len(finished) == 1 and finished[0]['trang_thai'] == 'huy',
    finished,
)

# ---- 6. The async callback is called ----
called_with = []


async def on_done(job):
    called_with.append(job['id'])


T.dat_khi_xong(on_done)
asyncio.run(T._goi_khi_xong({'id': 'jtest'}))
check('callback báo xong (async) được gọi', called_with == ['jtest'])

# ---- 7. A failed or stopped turn forgets its tag ----
T.ghi_nhom('chat:zzz:1', 999999)
T.bo_tag('chat:zzz:1')
check('bo_tag dọn tag của lượt không tới bước nhận nuôi', 'chat:zzz:1' not in T._NHOM_THEO_TAG)

# ---- 8. The job book survives a restart ----
T._VIEC.clear()
T._nap()
check('sổ việc nạp lại được từ đĩa', len(T._VIEC) >= 2)

# ---- 9. The promise detector, on the exact sentences from the real chat ----
promise = background_status.detect_promise
check(
    "bắt 'Đang render nền, xong mình ghép tiếng và gửi video.'",
    bool(promise('Đang render nền, xong mình ghép tiếng và gửi video.')),
)
check("bắt 'khoảng 5 phút nữa xong'", bool(promise('Em đang render, khoảng 5 phút nữa xong.')))
check(
    "bắt câu tiếng Anh 'once it is done I will send'",
    bool(promise('Rendering in the background, once it is done I will add audio and send it.')),
)
check(
    "KHÔNG bắt câu giao hàng ngay 'Xong rồi, em gửi anh file đây.'",
    promise('Xong rồi, em gửi anh file đây.') == '',
)
check(
    "KHÔNG bắt câu báo kết quả 'Xong rồi anh. Video đã có đủ hình'",
    promise('Xong rồi anh. Video đã có đủ hình và giọng đọc, file hoàn chỉnh lúc 14:57.') == '',
)

# ---- 9b. An engine's own helper process (an MCP server) is not mistaken for background work ----
executable(os.path.join(WORKDIR, 'mcp-server-demo'))
T.ghi_nhom('chat:mcp:1', engine_leaving_behind('./mcp-server-demo'))
check(
    'co_nhom_song thấy nhóm còn sống mà không lấy khỏi sổ',
    T.co_nhom_song('chat:mcp:1') and 'chat:mcp:1' in T._NHOM_THEO_TAG,
)
check(
    'nhóm chỉ gồm tiến trình MCP thì không nhận nuôi',
    T.nhan_nuoi_theo_tag('chat:mcp:1', WORKDIR, 'web:mcp') == [],
)

# ---- 9c. A helper a TOOL keeps for itself (HyperFrames' warmCheck.js) is not the owner's work ----
hyperframes_dist = os.path.join(WORKDIR, 'node_modules', 'hyperframes', 'dist')
os.makedirs(hyperframes_dist, exist_ok=True)
executable(os.path.join(hyperframes_dist, 'warmCheck.js'))
warm_pid = engine_leaving_behind('./node_modules/hyperframes/dist/warmCheck.js 300000')
check(
    'the warm-keeping helper HyperFrames leaves behind is not adopted, even after a promise',
    adopt('chat:hf:1', 'web:hf', warm_pid, hua=True) == [],
)
helpers = (
    'node /x/node_modules/hyperframes/dist/warmCheck.js 300000',
    '/x/esbuild --service=0.21.5 --ping',
    'java -cp g.jar org.gradle.launcher.daemon.bootstrap.GradleDaemon 8.7',
)
owner_work = ('npx hyperframes render out.mp4', './gradlew build', 'node render.js')
check(
    "helper patterns: tool daemons yes, the owner's own build no",
    all(T.is_tool_helper(cmd) for cmd in helpers)
    and not any(T.is_tool_helper(cmd) for cmd in owner_work),
)
# A record adopted by a version without this check (the reporter's tien_trinh_nen.json held many)
# is dropped silently.
T._VIEC['jold2279'] = {
    'id': 'jold2279',
    'pgid': 999999,
    'mo_ta': 'node /x/hyperframes/dist/warmCheck.js 300000',
    'cwd': WORKDIR,
    'brain_root': WORKDIR,
    'chat_id': 'web:hf',
    'bat_dau': time.time() - 400,
    'trang_thai': 'run',
    'sau_khi_xong': '',
    'noi_tiep': True,
    'do_sau': 0,
}
check(
    'an old warmCheck record ends without a report or a follow-up turn',
    all(job.get('id') != 'jold2279' for job in T.kiem_mot_luot()) and 'jold2279' not in T._VIEC,
)

# ---- 10. Every engine with a shell records its process group ----
for engine_file in ('claude_cli.py', 'grok_cli.py', 'antigravity_cli.py'):
    engine_source = (SERVER / engine_file).read_text(encoding='utf-8')
    check(
        f'{engine_file} ghi nhóm tiến trình cho tien_trinh_nen',
        'tien_trinh_nen.ghi_nhom(self.tag, proc.pid)' in engine_source,
    )

main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
adopt_at = main_source.find('adopted = await _nhan_nuoi_tien_trinh(t.tag')
promise_gate_at = main_source.find('warning = await _canh_bao_hua_suong(t.brain, WEB_CHAT_PREFIX')
check(
    'khung chat web nhận theo dõi TRƯỚC khi xét hứa suông',
    0 < adopt_at < promise_gate_at,
    (adopt_at, promise_gate_at),
)
check(
    'lượt nối tiếp không chặn vòng theo dõi (create_task)',
    'followup = asyncio.create_task(start_followup(' in main_source,
)

if fails:
    raise SystemExit(f'\nFAIL - test_tien_trinh_nen: {len(fails)} lỗi')
print('\nOK - test_tien_trinh_nen: tất cả pass')
