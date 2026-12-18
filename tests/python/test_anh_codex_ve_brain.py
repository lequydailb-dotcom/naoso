"""Images that Codex draws by itself must come back into the brain and show up in the chat at once.

    python tests/run.py anh_codex_ve_brain      (no network)

The bug: Naota (ChatGPT engine over Codex) was asked for three 9:16 recipe images. Codex draws with
its own `imagegen` skill and saves to `~/.codex/generated_images/<thread>/exec-*.png`, OUTSIDE the
brain. The answer linked `[Result](/home/naota/.codex/generated_images/...png)`: clicking gave a 404,
the image did not show in the chat, a "not found in the brain" line was added, and the user had to
save the images by hand.

This file rebuilds that scene (a temporary CODEX_HOME plus a fake Codex CLI that prints JSONL) and
checks:
  1. The link in the answer becomes an embedded image `![..](attachments/..)`, and the file really
     exists in the brain.
  2. An image drawn in the turn but forgotten in the answer is still embedded at the end.
  3. Old images from an earlier turn and images of another thread are NOT pulled in.
  4. A path outside generated_images (a system file, say) is never copied into the brain.
  5. Running again creates no duplicate; a Coding session (cwd is a repo) still sends images to the
     brain."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

SCRATCH = Path(tempfile.mkdtemp(prefix='naota-anhcodex-'))
os.environ['CODEX_HOME'] = str(SCRATCH / 'codexhome')
os.environ.setdefault('NAOTA_STATE_DIR', str(SCRATCH / 'state'))

import anh_codex  # noqa: E402
from claude_cli import CodexCLI  # noqa: E402

_failures = []


def record(label, passed, extra=''):
    print(
        ('ok   ' if passed else 'FAIL ')
        + label
        + (('  [' + str(extra) + ']') if extra and not passed else '')
    )
    if not passed:
        _failures.append(label)


PNG_BYTES = (
    b'\x89PNG\r\n\x1a\n'
    + (13).to_bytes(4, 'big')
    + b'IHDR'
    + b'\x00' * 13
    + b'\x00' * 4
    + (0).to_bytes(4, 'big')
    + b'IEND'
    + b'\xaeB`\x82'
)

THREAD_ID = '01a0e847-be5a-7670-a937-686c13489694'
gen_dir = Path(os.environ['CODEX_HOME']) / 'generated_images'
thread_dir = gen_dir / THREAD_ID
thread_dir.mkdir(parents=True)
brain_dir = SCRATCH / 'brain'
brain_dir.mkdir()


# An image from an EARLIER turn in the same thread, and one from another thread; neither may be picked up.
earlier_png = thread_dir / 'exec-earlier_png.png'
earlier_png.write_bytes(PNG_BYTES)
os.utime(earlier_png, (time.time() - 3600, time.time() - 3600))
other_thread = gen_dir / 'thread-khac'
other_thread.mkdir()
(other_thread / 'exec-khac.png').write_bytes(PNG_BYTES)
os.utime(other_thread / 'exec-khac.png', (time.time() - 3600, time.time() - 3600))

started = time.time()
a1, a2, a3, a4 = (thread_dir / f'exec-{suffix}.png' for suffix in ('aaa', 'bbb', 'ccc', 'ddd'))
for png in (a1, a2, a3, a4):
    png.write_bytes(PNG_BYTES)

secret_png = SCRATCH / 'bi-mat.png'
secret_png.write_bytes(PNG_BYTES)

cau = (
    'Em đã làm 3 ảnh mẫu dọc 9:16:\n\n'
    f'1. [Thành phẩm]({a1.as_posix()})\n'
    f'2. [Cận cảnh phần nhân](<{a2.as_posix()}>)\n'
    f'3. Ảnh thưởng thức ở `{a3.as_posix()}`.\n\n'
    f'Thêm: [file lạ]({secret_png.as_posix()})'
)
fresh, found = anh_codex.dua_anh_ve_brain(cau, THREAD_ID, started, str(brain_dir))
attach_dir = brain_dir / 'attachments'
label = sorted(png.name for png in attach_dir.iterdir()) if attach_dir.is_dir() else []

record('ảnh được chép vào attachments/ của brain', len(label) == 4, label)
record(
    'link markdown thành ảnh nhúng',
    '1. ![Thành phẩm](attachments/codex-01a0e847-exec-aaa.png)' in fresh,
    fresh,
)
record(
    'link dạng <...> cũng thành ảnh nhúng',
    '![Cận cảnh phần nhân](attachments/codex-01a0e847-exec-bbb.png)' in fresh,
    fresh,
)
record(
    'đường trong backtick đổi sang đường trong brain',
    '`attachments/codex-01a0e847-exec-ccc.png`' in fresh,
    fresh,
)
record(
    'ảnh chỉ nhắc trong backtick vẫn được nhúng ở cuối',
    '![](attachments/codex-01a0e847-exec-ccc.png)' in fresh,
    fresh,
)
record(
    'ảnh vẽ trong lượt mà không nhắc tới vẫn được nhúng',
    '![](attachments/codex-01a0e847-exec-ddd.png)' in fresh,
    fresh,
)
record(
    'không còn đường generated_images nào trong câu trả lời', 'generated_images' not in fresh, fresh
)
record(
    'ảnh cũ của lượt trước không bị kéo vào',
    'exec-cu' not in fresh and not any('exec-cu' in suffix for suffix in label),
)
record('ảnh của thread khác không bị kéo vào', not any('khac' in suffix for suffix in label))
record(
    'file ngoài generated_images giữ nguyên, không chép',
    f'[file lạ]({secret_png.as_posix()})' in fresh
    and not any('bi-mat' in suffix for suffix in label),
)
record(
    'trả đúng danh sách đường tuyệt đối trong brain',
    len(found) == 4 and all(Path(x).is_file() and Path(x).parent == attach_dir for x in found),
    found,
)
record(
    'PNG được gắn nhãn Naota như ảnh tự tạo',
    b'naota' in (attach_dir / 'codex-01a0e847-exec-aaa.png').read_bytes().lower(),
)


# Re-running (resume, called twice) must not create duplicate copies.
moi2, _ = anh_codex.dua_anh_ve_brain(cau, THREAD_ID, started, str(brain_dir))
record('chạy lại không đẻ bản sao', len(list(attach_dir.iterdir())) == 4)
record('chạy lại ra đúng câu như lần đầu', moi2 == fresh)


# With no image at all the text comes back unchanged.
plain_text = 'Chào chị, em chưa vẽ gì.'
record(
    'không có ảnh thì trả nguyên văn',
    anh_codex.dua_anh_ve_brain(plain_text, '', started, str(brain_dir))[0] == plain_text,
)
record('thread id lạ (trèo thư mục) bị bỏ qua', anh_codex.anh_moi_cua_thread('../x', 0) == [])


import main  # noqa: E402


# The link checker in main no longer reports a missing file. The odd file stays outside the brain but
# it exists, so it is not reported either: only a link to no file at all is.
_bao = main._missing_file_links(str(brain_dir), fresh)
record("main không còn báo 'không tìm thấy trong brain' cho ảnh Codex", _bao == [], _bao)
record(
    'a link to a file that does not exist is still reported',
    main._missing_file_links(str(brain_dir), f"[x]({(SCRATCH / 'khong-co.png').as_posix()})")
    == [(SCRATCH / 'khong-co.png').as_posix()],
)


# Full pass through CodexCLI.query with a fake Codex CLI; the cwd is a repo (a Coding page session).
repo_dir = SCRATCH / 'repo'
repo_dir.mkdir()
brain_dir2 = SCRATCH / 'brain2'
brain_dir2.mkdir()
THREAD_ID2 = '019fa10e-5df0-73f1-8ec8-5ae78f0bc71f'
out_png = gen_dir / THREAD_ID2 / 'call_xyz.png'
script = (
    'import json, pathlib\n'
    f"print(json.dumps({{'type': 'thread.started', 'thread_id': {THREAD_ID2!r}}}), flush=True)\n"
    f'p = pathlib.Path({str(out_png)!r}); p.parent.mkdir(parents=True, exist_ok=True)\n'
    f'p.write_bytes({PNG_BYTES!r})\n'
    f"print(json.dumps({{'type': 'item.completed', 'item': {{'type': 'agent_message', "
    f"'text': 'Xong: [ảnh](' + p.as_posix() + ')'}}}}), flush=True)\n"
    "print(json.dumps({'type': 'turn.completed', 'usage': {}}), flush=True)\n"
)
codex = CodexCLI(cwd=str(repo_dir))
codex.cli_path = sys.executable
codex.vault_root = str(brain_dir2)
codex._build_args = lambda: [sys.executable, '-c', script]


async def _gom():
    return [evt async for evt in codex.query('vẽ giúp')]


evs = asyncio.run(_gom())
final = next((evt for evt in evs if evt.get('type') == 'final'), {})
record(
    'CodexCLI: câu cuối nhúng ảnh trong brain',
    final.get('content') == 'Xong: ![ảnh](attachments/codex-019fa10e-call_xyz.png)',
    final.get('content'),
)
record(
    'CodexCLI: ảnh vào brain chứ không vào repo',
    (brain_dir2 / 'attachments' / 'codex-019fa10e-call_xyz.png').is_file()
    and not (repo_dir / 'attachments').exists(),
)


# _apply_codex_hub attaches the brain to CodexCLI (dashboard chat, Telegram and workflow paths).
cc = CodexCLI(cwd=str(repo_dir))
main._apply_codex_hub(cc, str(brain_dir2))
record('_apply_codex_hub đặt vault_root', cc.vault_root == str(brain_dir2))

print()
if _failures:
    print(f'{len(_failures)} FAIL')
    sys.exit(1)
print('TẤT CẢ OK')
