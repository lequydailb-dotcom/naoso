"""Trần duyệt của File Manager. Chạy tay hoặc trên CI:

    python tests/run.py files_root

KHÔNG cần mạng. Các ca: chạy localhost thì mở tới cả ổ đĩa (đi ra được tới gốc), chạy public thì
khoá trong brain, biến NAOTA_FILES_ROOT ghi đè được, _safe_path chặn vượt trần, điểm vào mặc định
là brain, và parent=None khi đứng ở trần (ẩn nút Lên).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - nạp server/ vào sys.path (xem tests/python/_paths.py)
import asyncio
import contextlib
import json
import os
import re
import tempfile
import zipfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-filestest-'))

import config  # noqa: E402
import main  # noqa: E402

failures = []


def check(name, cond):
    print(f"{'ok ' if cond else 'FAIL'} {name}")
    if not cond:
        failures.append(name)


# Một brain giả nằm sâu vài cấp, để có chỗ mà bấm "Lên".
SANDBOX = Path(tempfile.mkdtemp(prefix='naota-brainroot-')).resolve()
BRAIN = SANDBOX / 'brains' / 'My Vault'
(BRAIN / '01 - Daily').mkdir(parents=True)
(BRAIN / 'note.md').write_text('hi', encoding='utf-8')
(BRAIN / 'Kế Hoạch Vương.md').write_text(
    'Mở đầu\nDoanh thu mục tiêu 500 triệu trong quý này.\nKết thúc', encoding='utf-8'
)
OUTSIDE = SANDBOX / 'ngoai-vault.txt'
OUTSIDE.write_text('data ngoài brain', encoding='utf-8')  # dữ liệu người dùng cần đọc
DRIVE = Path(BRAIN.anchor)


def use_env(host=None, files_root=None):
    """Set (or clear, with None) the two variables the ceiling depends on; login is never forced."""
    for name, value in (('NAOTA_HOST', host), ('NAOTA_FILES_ROOT', files_root)):
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    os.environ.pop('NAOTA_REQUIRE_LOGIN', None)


@contextlib.contextmanager
def patched(owner, name, value):
    saved = getattr(owner, name)
    setattr(owner, name, value)
    try:
        yield
    finally:
        setattr(owner, name, saved)


def rel(path):
    """`path` relative to the drive, which is the ceiling on localhost."""
    return main._files_rel(DRIVE, path)


def ceiling():
    return main._files_ceiling('brain')


async def listing(path):
    return main.files_list(brain='brain', path=path)  # a plain def (runs in the thread pool)


async def search(q, mode, **extra):
    return await main.files_search(brain='brain', q=q, limit=50, mode=mode, **extra)


def zip_folder(**params):
    params.setdefault('path', BRAIN_REL)
    return asyncio.run(main.files_zip(brain='brain', **params))


def has_status(response, code):
    return hasattr(response, 'status_code') and response.status_code == code


def cookies(response):
    return [value.decode() for key, value in response.raw_headers if key == b'set-cookie']


with contextlib.ExitStack() as restore:
    restore.enter_context(patched(main, '_brain_root', lambda brain: str(BRAIN)))
    restore.enter_context(patched(main, 'BRAINS_DIR', str(SANDBOX / 'brains')))
    restore.callback(use_env)

    # 1. Localhost (mặc định): trần là cả ổ đĩa, đi ra tới gốc được.
    use_env(host='127.0.0.1')
    check('localhost: require_login False', config.require_login() is False)
    check('localhost: trần = ổ đĩa chứa brain', ceiling() == DRIVE)
    check(
        'localhost: đọc được file NGOÀI brain (trong ổ đĩa)',
        main._safe_path('brain', rel(OUTSIDE)) == OUTSIDE,
    )

    # 2. Bind public: khoá trong brain (lỗi thì đóng).
    use_env(host='0.0.0.0')
    check('public: require_login True', config.require_login() is True)
    check('public: trần = brain', ceiling() == BRAIN)
    escaped = True
    with contextlib.suppress(ValueError):
        main._safe_path('brain', '../ngoai-vault.txt')
        escaped = False
    check('public: chặn ../ ra ngoài brain', escaped)

    # 3. NAOTA_FILES_ROOT ghi đè, gồm cả một đường dẫn sai thì rơi về brain.
    for host, files_root, label, expected in (
        ('0.0.0.0', 'drive', 'env=drive: trần = ổ đĩa dù public', DRIVE),
        ('127.0.0.1', 'brain', 'env=brain: khoá brain dù localhost', BRAIN),
        ('127.0.0.1', str(SANDBOX), 'env=path cụ thể: trần = path đó', SANDBOX),
        ('127.0.0.1', str(SANDBOX / 'khong-ton-tai'), 'env=path sai: fallback về brain', BRAIN),
    ):
        use_env(host=host, files_root=files_root)
        check(label, ceiling() == expected)

    # 4. files_list: mặc định vào brain, parent và home đúng chỗ.
    use_env(host='127.0.0.1')  # trần là ổ đĩa
    start = asyncio.run(listing(None))  # None nghĩa là mặc định
    check(
        'list(None) = BRAIN (không phải ổ đĩa)',
        start['path'] == rel(BRAIN) and 'note.md' in {item['name'] for item in start['items']},
    )
    check('list: home trỏ brain', start['home'] == rel(BRAIN))
    check('list: parent brain = thư mục cha (Lên được)', start['parent'] == rel(BRAIN.parent))
    one_up = asyncio.run(listing(start['parent']))
    check(
        'list: lên 1 cấp thấy folder brain',
        'My Vault' in {item['name'] for item in one_up['items']},
    )
    check(
        "list(''): ở trần → parent=None (ẩn nút Lên)",
        asyncio.run(listing(''))['parent'] is None,  # '' là chính trần (ổ đĩa)
    )

    # 5. Tìm file: chế độ tên và chế độ nội dung tách bạch, gõ tiếng Việt không dấu vẫn ra.
    (BRAIN / 'Thư mục trống').mkdir()
    folders = asyncio.run(search('thu muc trong', 'name', include_dirs=True))['items']
    check(
        'search folders: tìm được thư mục rỗng bằng tên không dấu',
        len(folders) == 1 and folders[0]['type'] == 'dir',
    )
    check(
        'search folders: các nơi chỉ tìm file không bị đổi kết quả',
        asyncio.run(search('thu muc trong', 'name'))['items'] == [],
    )
    by_name = asyncio.run(search('ke hoach vuong', 'name'))['items']
    check(
        'search name: gõ không dấu vẫn tìm đúng tên có dấu',
        len(by_name) == 1
        and (by_name[0]['name'], by_name[0]['match']) == ('Kế Hoạch Vương.md', 'name'),
    )
    by_content = asyncio.run(search('500 triệu', 'content'))['items']
    check(
        'search content: tìm đúng nội dung + số dòng',
        len(by_content) == 1
        and (by_content[0]['match'], by_content[0]['line']) == ('content', 2)
        and '500 triệu' in by_content[0]['snippet'],
    )
    check(
        'search content: không lấy kết quả chỉ khớp tên',
        asyncio.run(search('ke hoach vuong', 'content'))['items'] == [],
    )
    check(
        'search name: không quét nội dung',
        asyncio.run(search('500 triệu', 'name'))['items'] == [],
    )

    # Hợp đồng giao diện: trang Tệp tin có ô tìm và nút chọn giống Vault Explorer, gửi đúng mode.
    console_js = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
    check(
        'UI Tệp tin có ô tìm + nút xoá + hai chế độ',
        all(
            marker in console_js
            for marker in (
                'id="fmSearch"',
                'id="fmSearchClear"',
                'id="fmSearchName"',
                'id="fmSearchContent"',
            )
        ),
    )
    check(
        'UI gửi mode thật xuống /files/search',
        '/files/search?brain=${encodeURIComponent(fbrain())}' in console_js
        and '&mode=${findMode}' in console_js,
    )
    # Chữ trên nút đã nằm trong từ điển i18n: console.js gọi khoá, còn câu tiếng Việt ở vi.json.
    # Kiểm cả hai phía (giao diện gọi đúng khoá, khoá mang đúng câu), nên gỡ nút khỏi giao diện
    # hay đổi chữ trong khoá đều làm test đỏ.
    vi = json.loads((ROOT / 'dashboard' / 'i18n' / 'vi.json').read_text(encoding='utf-8'))
    check(
        'UI Tệp tin có nút Tải về ở danh sách thường và kết quả tìm kiếm',
        console_js.count('data-act="dl"') >= 2
        and console_js.count('title="${window.t(\'cs.fm_dl_title\')}"') >= 2
        and vi.get('cs.fm_dl_title') == 'Tải file về máy',
    )
    # From 2026-11-11 a tree row has ONE "..." button. Download is a line in the menu it opens
    # (_vtRowMenu): "Download" for a file, "Download folder" for a folder.
    row_menu_download = re.search(
        r"\{\s*icon: 'download',\s*label: window\.t\(folder \? 'cs\.fm_zip_btn' : 'common\.download'\),\s*"
        r'run: \(\) => \{\s*if \(folder\) _dlFolder\(relPath, entry\.name\);\s*else _dlFile\(relPath\);\s*\},?\s*\}',
        console_js,
    )
    check(
        'UI cây file Naota có nút tải cạnh file và trong editor',
        row_menu_download
        and (vi.get('common.download'), vi.get('cs.fm_zip_btn')) == ('Tải về', 'Tải thư mục')
        and "'cs.fm_dl_title'" in console_js
        and "mk('⤓ ' + esc(window.t('cs.fm_dl')), window.t('cs.fm_dl_title')" in console_js
        and (vi.get('cs.fm_dl'), vi.get('cs.fm_dl_title')) == ('Tải', 'Tải file về máy'),
    )
    check(
        'UI có nút tải CẢ thư mục (nén .zip): danh sách, thanh công cụ, cây file',
        'data-act="zip"' in console_js
        and 'id="fmZipCur"' in console_js
        and console_js.count('_dlFolder(relPath, entry.name)') >= 2,
    )
    check(
        'UI tải bằng thẻ <a download> (không dính chặn popup)',
        'function _dlGo(' in console_js
        and re.search(r'window\.open\(rawUrl\(\w+, 1\)', console_js) is None,
    )

    # 6. Tải CẢ một thư mục về dưới dạng .zip (/files/zip).
    (BRAIN / '01 - Daily' / '2026-07-30.md').write_text('nhật ký hôm nay', encoding='utf-8')
    (BRAIN / 'attachments').mkdir(exist_ok=True)
    PNG = BRAIN / 'attachments' / 'anh.png'
    PNG.write_bytes(b'\x89PNG\r\n\x1a\n' + b'0' * 64)
    BRAIN_REL = rel(BRAIN)
    TOKEN = 'abc12345'

    probe = zip_folder(probe=1)
    check(
        'zip probe: đếm đủ file (kể cả trong thư mục con)',
        isinstance(probe, dict)
        and probe.get('files') == 4
        and probe.get('bytes', 0) > 0
        and probe.get('name') == 'My Vault.zip',
    )
    archive = zip_folder(probe=0)
    check(
        'zip: trả file .zip đặt theo tên thư mục',
        getattr(archive, 'filename', '') == 'My Vault.zip',
    )
    with zipfile.ZipFile(archive.path) as packed:
        names, corrupt = packed.namelist(), packed.testzip()
    check(
        'zip: gói MỌI loại file, không riêng .md',
        corrupt is None
        and {
            'My Vault/note.md',
            'My Vault/attachments/anh.png',
            'My Vault/01 - Daily/2026-07-30.md',
        }
        <= set(names),
    )
    check('zip: giữ nguyên cây thư mục', 'My Vault/attachments/' in names)

    # The dashboard shows a "zipping" note until the download begins. A page cannot see that
    # moment, so it sends a short token and the .zip replies with a cookie named after it
    # (dashboard/folder-download.js).
    check('zip: không có token thì không đặt cookie nào', cookies(archive) == [])
    marker = cookies(zip_folder(probe=0, t=TOKEN))
    check(
        'zip: có token thì trả cookie đánh dấu mang đúng tên token, trang đọc được, tự hết hạn',
        len(marker) == 1
        and marker[0].startswith('jvdl_abc12345=1;')
        and all(part in marker[0] for part in ('Max-Age=60', 'Path=/'))
        and 'httponly' not in marker[0].lower(),
    )
    for odd_token in ('ab', 'ABC12345', 'abc;x=1', 'a' * 17, 'abc 123', '../../etc'):
        check(
            f'zip: token lạ ({odd_token[:10]!r}) thì không đặt cookie',
            cookies(zip_folder(probe=0, t=odd_token)) == [],
        )
    measured = zip_folder(probe=1, t=TOKEN)
    check(
        'zip probe: lần đo không đặt cookie (chưa có gì để tải)',
        isinstance(measured, dict) and measured.get('ok') is True,
    )

    # The note shows a real percentage. While the .zip is being built the server counts the raw
    # bytes added under the download's token, and the page reads that count (/files/zip?progress=1).
    def progress():
        return zip_folder(progress=1, t=TOKEN)

    check(
        'zip progress: không có lượt nén nào mang token đó thì done là null',
        progress() == {'done': None},
    )
    real_add, seen = main._zip_add, []

    def add_and_peek(zf, p, arcname, tick=None):
        real_add(zf, p, arcname, tick)
        seen.append(progress()['done'])

    with patched(main, '_zip_add', add_and_peek):
        counted = zip_folder(probe=0, t=TOKEN)
        with_token = len(seen)
        untracked = zip_folder(probe=0)
    tracked = seen[:with_token]
    check(
        'zip progress: đang nén thì số byte tăng dần theo từng file và kết thúc đúng bằng tổng đã đo',
        with_token == probe['files']
        and tracked == sorted(tracked)
        and tracked[0] > 0
        and tracked[-1] == probe['bytes'],
    )
    check(
        'zip progress: lượt nén không có token thì không đếm gì',
        seen[with_token:] == [None] * probe['files'],
    )
    check('zip progress: nén xong thì xoá số đếm, không để rác trong bộ nhớ', main._ZIP_DONE == {})
    with zipfile.ZipFile(counted.path) as packed:
        check(
            'zip: gói có đếm tiến độ vẫn đủ file, đúng nội dung',
            packed.testzip() is None
            and packed.namelist() == names
            and packed.read('My Vault/attachments/anh.png') == PNG.read_bytes()
            and packed.read('My Vault/01 - Daily/2026-07-30.md').decode('utf-8')
            == 'nhật ký hôm nay',
        )

    def disk_vanishes(zf, p, arcname, tick=None):
        tick(1)
        # An OSError only skips that one file; this one stops the whole zip.
        raise RuntimeError('disk gone')

    with patched(main, '_zip_add', disk_vanishes):
        broken = zip_folder(probe=0, t=TOKEN)
    check(
        'zip progress: nén hỏng giữa chừng thì báo lỗi và cũng xoá số đếm',
        getattr(broken, 'status_code', 0) == 500 and main._ZIP_DONE == {},
    )
    check(
        'zip progress: hỏi bằng token lạ chỉ nhận null, không đụng tới thư mục nào',
        zip_folder(path='../../etc', progress=1, t='../../etc') == {'done': None},
    )

    # A big file is read in 1 MB pieces, so the percentage also moves inside it. The entry has to
    # be the same one zf.write would make.
    with tempfile.TemporaryDirectory() as scratch:
        scratch = Path(scratch)
        big = scratch / 'big.bin'
        big.write_bytes(os.urandom(1024) * 2560)  # 2.5 MB

        def deflated(name):
            return zipfile.ZipFile(scratch / name, 'w', zipfile.ZIP_DEFLATED, compresslevel=6)

        ticks = []
        with deflated('a.zip') as chunked:
            main._zip_add(chunked, big, 'd/big.bin', ticks.append)
        with deflated('b.zip') as plain_write:
            plain_write.write(big, 'd/big.bin')
        MB = 1048576
        check(
            'zip: file lớn được đọc từng khúc 1 MB, cộng lại đúng kích thước file',
            ticks == [MB, MB, 2560 * 1024 - 2 * MB],
        )

        def entry_fields(info):
            return (
                info.date_time,
                info.external_attr,
                info.compress_type,
                info.file_size,
                info.CRC,
                info.compress_size,
            )

        with (
            zipfile.ZipFile(scratch / 'a.zip') as chunked,
            zipfile.ZipFile(scratch / 'b.zip') as plain_write,
        ):
            check(
                'zip: mục ghi theo khúc giống hệt mục zf.write tạo ra (nội dung, giờ, quyền, kiểu nén, cỡ nén)',
                chunked.read('d/big.bin') == big.read_bytes()
                and entry_fields(chunked.getinfo('d/big.bin'))
                == entry_fields(plain_write.getinfo('d/big.bin')),
            )
        with deflated('c.zip') as silent:
            main._zip_add(silent, big, 'big.bin')
            check(
                'zip: không có ai nghe tiến độ thì vẫn ghi bình thường',
                silent.namelist() == ['big.bin'],
            )

    folder_download = asyncio.run(main.files_download(brain='brain', path=BRAIN_REL))
    check(
        'download trỏ vào thư mục → tự nén .zip (không 404 nữa)',
        getattr(folder_download, 'filename', '') == 'My Vault.zip',
    )
    with patched(main, '_ZIP_MAX_FILES', 1):  # vượt trần có chủ ý, để đi đúng đường dừng sớm
        check(
            'zip: vượt trần an toàn → 413 chứ không nén nửa vời',
            has_status(zip_folder(probe=1), 413),
        )
    check(
        "zip: trỏ vào file lẻ → 404 'Không phải thư mục'",
        has_status(zip_folder(path=BRAIN_REL + '/note.md', probe=0), 404),
    )

    # 7. Link export kiểu cũ /brains/<tên>/<path> vẫn mở được.
    (BRAIN / 'exports').mkdir(exist_ok=True)
    (BRAIN / 'exports' / 'bao-cao.html').write_text('<h1>OK</h1>', encoding='utf-8')

    def old_link(brain_name):
        return asyncio.run(
            main.brain_file_compat(brain_name=brain_name, path='exports/bao-cao.html', dl=0)
        )

    check(
        'link export cũ /brains/<brain>/... ánh xạ đúng file',
        Path(getattr(old_link('My Vault'), 'path', '')).resolve()
        == BRAIN / 'exports' / 'bao-cao.html',
    )
    check(
        'link /brains không được rơi nhầm sang brain mặc định',
        has_status(old_link('Brain Không Có'), 404),
    )

    for leftover in (archive, folder_download, counted, untracked):
        with contextlib.suppress(OSError):
            os.unlink(leftover.path)

    # 8. Xoá: không cho xoá gốc brain, cũng không cho xoá trần.
    check(
        'không xoá được brain root',
        has_status(asyncio.run(main.files_delete(brain='brain', path=rel(BRAIN))), 400),
    )

if failures:
    print(f'\nFAIL - {len(failures)} test: {failures}')
    raise SystemExit(1)
print('\nOK - test_files_root: tất cả pass')
