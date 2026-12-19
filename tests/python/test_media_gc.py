"""Checks for media_gc, which clears old media out of a brain's cache folders.

Run with `python tests/run.py media_gc` (by hand or in CI).

plan_deletions is a pure function, so most cases never touch the disk. The scan and delete
cases, the staging sweep and the git cases work in temporary folders.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  (puts server/ on sys.path)
import os
import subprocess
import sys
import tempfile
import time

import config  # noqa: E402
import git_brain  # noqa: E402
import media_gc  # noqa: E402

NOW = 1_800_000_000.0
DAY = 86400.0
MB = 1024 * 1024

failures = []


def check(name, cond):
    print(('ok  ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


def entry(path, size_mb, age_days):
    """A (path, size, mtime) row whose mtime lies `age_days` before NOW."""
    return (path, int(size_mb * MB), NOW - age_days * DAY)


def plan(entries, max_age_days=30, max_mb=300, **options):
    return media_gc.plan_deletions(entries, NOW, max_age_days, max_mb, **options)


def make_aged_file(path, size_bytes, age_days):
    """Write `size_bytes` zero bytes to `path` and backdate it by `age_days`."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as handle:
        handle.write(b'\0' * size_bytes)
    stamp = time.time() - age_days * DAY
    os.utime(path, (stamp, stamp))
    return path


def planning_rules():
    check(
        'moi + duoi tran -> khong xoa gi', plan([entry('a.png', 1, 1), entry('b.png', 2, 5)]) == []
    )
    check(
        'qua han tuoi -> chi xoa file cu',
        plan([entry('cu.png', 1, 40), entry('moi.png', 1, 5)]) == ['cu.png'],
    )
    # Everything is young but the total is over the cap: oldest go first, stopping in time.
    over_cap = plan([entry('x3.png', 200, 3), entry('x2.png', 200, 2), entry('x1.png', 200, 1)])
    check('vuot tran -> xoa cu truoc, dung khi du', over_cap == ['x3.png', 'x2.png'])
    # Too old and over the cap at once: the two reasons add up and nothing is listed twice.
    both = plan([entry('cu.png', 10, 40), entry('y2.png', 200, 3), entry('y1.png', 200, 1)])
    check(
        'qua han + vuot tran -> cong don, khong trung',
        both == ['cu.png', 'y2.png'] and len(both) == len(set(both)),
    )

    # Notes are never media.
    check(
        'chua file .md',
        plan([entry('ghi-chu.md', 400, 99), entry('anh.png', 1, 40)]) == ['anh.png'],
    )
    # Plain .txt is the default format for written text, so a .txt article that ended up in
    # attachments/ must not be swept like an old picture and vanish without a word.
    check(
        'CANARY: chua ca file .txt (van ban, khong phai media)',
        plan([entry('bai-viet.txt', 400, 99), entry('anh.png', 1, 40)]) == ['anh.png'],
    )
    check('duoi viet hoa cung duoc chua', plan([entry('BAI.TXT', 400, 99)]) == [])

    # Zero or a negative number turns a rule off.
    check('max_age_days=0 -> tat luat tuoi', plan([entry('cu.png', 1, 999)], max_age_days=0) == [])
    check('max_mb=0 -> tat luat tran', plan([entry('to.png', 999, 1)], max_mb=0) == [])
    check(
        'tat ca hai -> khong xoa gi',
        plan([entry('cu-va-to.png', 999, 999)], max_age_days=-1, max_mb=-1) == [],
    )
    check('danh sach rong', plan([]) == [])


def sweep_on_disk():
    brain = tempfile.mkdtemp(prefix='naota-mediagc-')
    tiny = int(0.001 * MB)

    def put(relative, age_days):
        return make_aged_file(os.path.join(brain, relative), tiny, age_days)

    stale = put('05 - attachments/cu.png', 40)  # the numbered folder name variant
    fresh = put('05 - attachments/moi.png', 1)
    note = put('05 - attachments/ghi-chu.md', 999)
    telegram_photo = put('inbox/telegram/photo_1.jpg', 40)
    wiki_page = put('Wiki/khai-niem.md', 999)  # outside the cache folders, must stay untouched

    folders = media_gc.media_dirs(brain)
    check(
        'media_dirs bat dung 2 thu muc',
        len(folders) == 2
        and any('attachments' in folder for folder in folders)
        and any(folder.endswith('inbox') for folder in folders),
    )
    check('media_dirs bo qua thu muc khac', not any('Wiki' in folder for folder in folders))
    check('scan duyet de quy', len(media_gc.scan(folders)) == 4)

    result = media_gc.sweep(brain, max_age_days=30, max_mb=300)
    check('sweep xoa dung so file', result['files'] == 2)
    check('sweep tra so byte da don', result['bytes'] > 0)
    check(
        'sweep xoa file qua han',
        not os.path.exists(stale) and not os.path.exists(telegram_photo),
    )
    check('sweep giu file moi', os.path.exists(fresh))
    check('sweep giu file .md trong vung cache', os.path.exists(note))
    check('sweep khong dung file ngoai vung cache', os.path.exists(wiki_page))
    check(
        'sweep chay lai khong xoa them',
        media_gc.sweep(brain, max_age_days=30, max_mb=300)['files'] == 0,
    )
    check(
        'sweep brain khong ton tai khong no',
        media_gc.sweep(os.path.join(brain, 'khong-co-that')) == {'files': 0, 'bytes': 0},
    )


def config_defaults():
    media_defaults = config._DEFAULT.get('media') or {}
    check('config mac dinh media.enabled', media_defaults.get('enabled') is True)
    check('config mac dinh 30 ngay', media_defaults.get('max_age_days') == 30)
    check('config mac dinh tran 300MB', media_defaults.get('max_mb') == 300)
    check('config mac dinh staging 3 ngay', media_defaults.get('staging_days') == 3)


def staging_sweep():
    # Staging keeps no .md exception and only has the age rule.
    check(
        'keep_md=False thi .md cung bi xoa',
        plan([entry('rac.md', 1, 40)], keep_md=False) == ['rac.md'],
    )
    check('keep_md mac dinh van chua .md', plan([entry('rac.md', 1, 40)]) == [])

    staging = tempfile.mkdtemp(prefix='naota-staging-')

    def put(name, age_days):
        return make_aged_file(os.path.join(staging, name), 1024, age_days)

    old_paste = put('paste-cu.png', 5)
    old_note = put('dan-vao.md', 5)
    new_paste = put('paste-moi.png', 1)

    result = media_gc.sweep_staging(staging, max_age_days=3)
    check('staging xoa file qua 3 ngay', not os.path.exists(old_paste))
    check('staging xoa ca .md qua han', not os.path.exists(old_note))
    check('staging giu file trong han', os.path.exists(new_paste))
    check('staging dem dung so file', result['files'] == 2)
    check('staging giu lai chinh thu muc', os.path.isdir(staging))
    check('staging chay lai khong xoa them', media_gc.sweep_staging(staging, 3)['files'] == 0)
    check(
        'staging khong ton tai khong no',
        media_gc.sweep_staging(os.path.join(staging, 'khong-co')) == {'files': 0, 'bytes': 0},
    )


def git_ignore_and_untrack():
    for line in ('attachments/', 'Attachments/', '*attachments/', '*Attachments/', 'inbox/'):
        check(f'gitignore co dong {line}', line + '\n' in git_brain._GITIGNORE)

    if not git_brain.has_git():
        print('BỎ QUA test git: máy không có git trong PATH')
        return

    repo = tempfile.mkdtemp(prefix='naota-mediagit-')

    def git(*args):
        return subprocess.run(
            ['git', '-C', repo, *args],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
        )

    def tracked():
        return git('ls-files').stdout or ''

    git('init')
    git('config', 'user.email', 't@t')
    git('config', 'user.name', 'T')
    for parts in (('attachments', 'a.png'), ('inbox', 'telegram', 'b.jpg'), ('Wiki', 'note.md')):
        target = os.path.join(repo, *parts)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, 'wb') as handle:
            handle.write(b'x')
    git('add', '-A')
    git('commit', '-m', 'seed')
    check('seed co theo doi media', 'attachments/a.png' in tracked())

    removed_dirs = git_brain.untrack_media(repo)
    after = tracked()
    check('untrack_media go attachments', 'attachments/a.png' not in after)
    check('untrack_media go inbox', 'inbox/telegram/b.jpg' not in after)
    check('untrack_media khong dung file khac', 'Wiki/note.md' in after)
    check(
        'untrack_media giu file tren dia',
        os.path.exists(os.path.join(repo, 'attachments', 'a.png')),
    )
    check('untrack_media dem dung so thu muc', removed_dirs == 2)
    git('commit', '-m', 'untrack')
    check('untrack_media chay lai khong lam gi', git_brain.untrack_media(repo) == 0)

    # An older brain already has its own .gitignore: new lines are merged in and the owner's
    # own lines stay.
    ignore_file = os.path.join(repo, '.gitignore')
    with open(ignore_file, 'w', encoding='utf-8') as handle:
        handle.write('# luat rieng cua user\nrac-cua-toi/\n')
    git_brain._ensure_gitignore_lines(repo)
    with open(ignore_file, encoding='utf-8') as handle:
        merged = handle.read()
    check('merge gitignore giu dong cu', 'rac-cua-toi/' in merged)
    check('merge gitignore them dong media', 'attachments/' in merged and 'inbox/' in merged)


def project_files_are_kept():
    # "Anything here may disappear" only holds for files nobody points at. A file attached to
    # a project is pointed at; deleting it leaves a row in the Project panel leading nowhere.
    report = '/b/attachments/bao-cao.pdf'
    old_files = [
        (report, 1 * MB, NOW - 90 * DAY),
        ('/b/attachments/anh-cu.jpg', 1 * MB, NOW - 90 * DAY),
    ]
    check(
        'chưa giữ gì thì cả hai file quá hạn đều bị dọn',
        set(plan(old_files, max_mb=0)) == {report, '/b/attachments/anh-cu.jpg'},
    )
    check(
        'file đang gắn vào project thì KHÔNG bị dọn dù quá hạn 90 ngày',
        plan(old_files, max_mb=0, giu_path={report}) == ['/b/attachments/anh-cu.jpg'],
    )
    # The size cap is a second, separate way to delete. Guarding only the age rule would still
    # lose the file, just later, when the brain fills up, which is harder to notice.
    young_files = [
        (report, 10 * MB, NOW - 1 * DAY),
        ('/b/attachments/anh-moi.jpg', 10 * MB, NOW - 2 * DAY),
    ]
    check(
        'CANARY: trần dung lượng cũng phải chừa file của project',
        plan(young_files, max_age_days=0, max_mb=1, giu_path={report})
        == ['/b/attachments/anh-moi.jpg'],
    )
    check(
        'giu_path rỗng thì hành vi y như cũ',
        plan(old_files, max_mb=0, giu_path=set()) == plan(old_files, max_mb=0),
    )


planning_rules()
sweep_on_disk()
config_defaults()
staging_sweep()
git_ignore_and_untrack()
project_files_are_kept()

print()
if failures:
    print(f'{len(failures)} test ĐỎ: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả test media_gc xanh.')
