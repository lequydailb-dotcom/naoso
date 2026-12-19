"""Syncing IMAGES to GitHub too (backup.sync_images, OFF by default), and the two traps it must
close:

1. A machine with other settings deleting across machines. Two-way sync between several machines
   keeps the switch in each machine's own settings. An OFF machine that pruned images "it did not
   hand over" from the mirror would delete what an ON machine just pushed. So for an OFF machine
   images are OUT OF SCOPE: it neither copies, deletes nor accepts them.
2. The media cleaner wrecking the backup on its own. media_gc cleans attachments by age; once an
   image is cleaned, the next sync records it as "deleted" and spreads that to every machine. So
   with image sync on, media_gc leaves attachments alone.

Run: python tests/run.py backup_sync_anh (pytest style; the force-add group needs git)."""

import _paths  # noqa: F401  (adds server/ to sys.path)
import os
import subprocess
from pathlib import Path

import config as cfgmod
import git_brain
import media_gc

MB = 1024 * 1024


def put(path, payload=b'x'):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload if isinstance(payload, bytes) else payload.encode('utf-8'))


def default_cap():
    return git_brain.ANH_MAX_MB_DEFAULT * MB


# ---- recognising images, and the filter ----
def test_raster_images_are_recognised_and_text_is_not():
    assert all(git_brain.la_anh(name) for name in ('a.jpg', 'x/y/B.PNG', 'c.webp'))
    assert not any(git_brain.la_anh(name) for name in ('video.mp4', 'doc.pdf', 'note.md'))
    # svg is TEXT (it was synced before this feature), so it is not part of the raster group.
    assert git_brain.la_file_chu('logo.svg') and not git_brain.la_anh('logo.svg')


def test_size_cap_has_a_default_and_reads_the_env(monkeypatch):
    monkeypatch.delenv('NAOTA_SYNC_ANH_MAX_MB', raising=False)
    assert git_brain.anh_max_bytes() == default_cap()
    monkeypatch.setenv('NAOTA_SYNC_ANH_MAX_MB', '2')
    assert git_brain.anh_max_bytes() == 2 * MB
    monkeypatch.setenv('NAOTA_SYNC_ANH_MAX_MB', 'rac')
    assert git_brain.anh_max_bytes() == default_cap()


def test_backup_filter_follows_the_switch():
    skipped = git_brain._backup_skip
    assert skipped('brain/attachments/a.jpg') is True, 'mặc định TẮT: ảnh vẫn bị loại như cũ'
    assert skipped('brain/attachments/a.jpg', sync_images=True) is False
    assert (
        skipped('brain/attachments/clip.mp4', sync_images=True) is True
    ), 'video không bao giờ lên'
    assert (
        skipped('brain/inbox/a.jpg', sync_images=True) is True
    ), 'inbox là chỗ trung chuyển, vẫn loại'
    assert (
        skipped('brain/Memory/conversations/x.jpg', sync_images=True) is True
    ), 'vùng chặn cứng (log/hội thoại) thắng cả cờ ảnh'
    assert skipped('brain/note.md') is False, 'chữ đi qua như cũ'


# ---- _sync_mirror, copying and pruning ----
# Trap 1: a machine with image sync OFF copies no image and must NEVER delete images that another
# machine has already put in the mirror.
def test_off_copies_nothing_and_deletes_nothing_of_other_machines(tmp_path):
    brains, mirror = tmp_path / 'brains', tmp_path / 'mirror'
    put(brains / 'b' / 'attachments' / 'moi.jpg', b'j' * 10)
    put(brains / 'b' / 'note.md', 'chu')
    put(mirror / 'b' / 'attachments' / 'cua-may-khac.jpg', b'k' * 10)
    report = git_brain._sync_mirror(str(brains), str(mirror), sync_images=False)
    assert not (mirror / 'b' / 'attachments' / 'moi.jpg').exists(), 'tắt thì không chép ảnh'
    assert (
        mirror / 'b' / 'attachments' / 'cua-may-khac.jpg'
    ).exists(), 'máy tắt xoá ảnh máy bật khỏi mirror = mất dữ liệu lan sang mọi máy'
    assert (mirror / 'b' / 'note.md').exists()
    assert report['media_bo_qua'] == 1


def test_on_copies_images_and_lists_them(tmp_path):
    brains, mirror = tmp_path / 'brains', tmp_path / 'mirror'
    put(brains / 'b' / 'attachments' / 'sp.jpg', b'j' * 10)
    put(brains / 'b' / 'inbox' / 'tam.jpg', b'j' * 10)
    put(brains / 'b' / 'attachments' / 'clip.mp4', b'v' * 10)
    report = git_brain._sync_mirror(str(brains), str(mirror), sync_images=True)
    assert (mirror / 'b' / 'attachments' / 'sp.jpg').exists()
    assert report['image_rels'] == ['b/attachments/sp.jpg']
    assert not (mirror / 'b' / 'inbox' / 'tam.jpg').exists(), 'inbox không lên dù bật'
    assert not (mirror / 'b' / 'attachments' / 'clip.mp4').exists(), 'video không lên'
    assert report['media_bo_qua'] == 2


def test_on_an_oversize_image_is_skipped_but_not_pruned(tmp_path, monkeypatch):
    monkeypatch.setenv('NAOTA_SYNC_ANH_MAX_MB', '1')
    brains, mirror = tmp_path / 'brains', tmp_path / 'mirror'
    put(brains / 'b' / 'attachments' / 'to.jpg', b'j' * (MB + 1))
    put(mirror / 'b' / 'attachments' / 'to.jpg', b'cu')
    report = git_brain._sync_mirror(str(brains), str(mirror), sync_images=True)
    assert report['image_rels'] == []
    assert report['media_bo_qua'] == 1
    assert (
        mirror / 'b' / 'attachments' / 'to.jpg'
    ).exists(), (
        'ảnh còn trên đĩa mà vắng khỏi keep (quá trần) thì để yên - đổi trần không phải lệnh xoá'
    )


# An ON machine that deletes an image from disk prunes it from the mirror too, so the deletion
# reaches the other machines, as intended.
def test_on_a_real_deletion_spreads(tmp_path):
    brains, mirror = tmp_path / 'brains', tmp_path / 'mirror'
    put(brains / 'b' / 'note.md', 'chu')
    put(mirror / 'b' / 'attachments' / 'da-xoa.jpg', b'j')
    git_brain._sync_mirror(str(brains), str(mirror), sync_images=True)
    assert not (mirror / 'b' / 'attachments' / 'da-xoa.jpg').exists()


# ---- _apply_back, the receiving side ----
def receive_from_mirror(tmp_path, sync_images):
    mirror, brains = tmp_path / 'mirror', tmp_path / 'brains'
    put(mirror / 'b' / 'attachments' / 'tu-may-khac.jpg', b'j')
    put(mirror / 'b' / 'note.md', 'chu')
    (brains / 'b').mkdir(parents=True, exist_ok=True)
    changed = {'b/attachments/tu-may-khac.jpg', 'b/note.md'}
    report = git_brain._apply_back(str(mirror), str(brains), changed, 0.0, sync_images=sync_images)
    return brains, report


def test_receiving_with_the_switch_off_takes_no_image(tmp_path):
    brains, report = receive_from_mirror(tmp_path, sync_images=False)
    assert not (brains / 'b' / 'attachments' / 'tu-may-khac.jpg').exists(), 'tắt: không nhận ảnh'
    assert (brains / 'b' / 'note.md').exists()
    assert report['applied'] == 1


def test_receiving_with_the_switch_on_takes_the_image(tmp_path):
    brains, report = receive_from_mirror(tmp_path, sync_images=True)
    assert (brains / 'b' / 'attachments' / 'tu-may-khac.jpg').exists()
    assert report['applied'] == 2


# ---- force-add ----
# The brain's .gitignore (copied into the mirror) blocks images, so they are added by name. Raw
# logs the ignore file still blocks must NOT come along (force by name, never -f on the tree).
def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True)


def staged(repo):
    return git(repo, 'diff', '--cached', '--name-only').stdout or ''


def test_force_add_gets_past_the_brain_gitignore(tmp_path):
    mirror = tmp_path / 'mirror'
    mirror.mkdir()
    git(mirror, 'init')
    git(mirror, 'config', 'user.email', 't@t')
    git(mirror, 'config', 'user.name', 't')
    (mirror / 'b').mkdir()
    git_brain._ensure_gitignore_lines(str(mirror / 'b'))
    put(mirror / 'b' / 'attachments' / 'sp.jpg', b'j')
    put(mirror / 'b' / 'note.md', 'chu')
    git(mirror, 'add', '-A')
    first = staged(mirror)
    assert (
        'b/note.md' in first and 'sp.jpg' not in first
    ), 'tiền đề: add -A bị .gitignore của brain chặn ảnh (không thì force-add là thừa)'
    git_brain._force_add_anh(str(mirror), ['b/attachments/sp.jpg'])
    assert 'b/attachments/sp.jpg' in staged(mirror)

    put(mirror / 'b' / 'Naota' / 'learn-log' / '2026.md', 'log')
    git(mirror, 'add', '-A')
    assert 'learn-log' not in staged(mirror)


# ---- trap 2: with image sync on, media_gc skips attachments yet still cleans the inbox ----
LONG_AGO = 1.0


def put_old(path):
    put(path, b'j')
    os.utime(path, (LONG_AGO, LONG_AGO))


def test_media_gc_leaves_attachments_while_images_are_backed_up(tmp_path):
    put_old(tmp_path / 'attachments' / 'cu.jpg')
    put_old(tmp_path / 'inbox' / 'cu.jpg')
    result = media_gc.sweep(str(tmp_path), max_age_days=30, max_mb=300, attachments=False)
    assert (
        tmp_path / 'attachments' / 'cu.jpg'
    ).exists(), (
        'đang backup ảnh mà máy dọn xoá thì lệnh xoá lan đi mọi máy - ảnh backup tự biến mất'
    )
    assert not (tmp_path / 'inbox' / 'cu.jpg').exists(), 'inbox vẫn dọn (không bao giờ sync)'
    assert result['files'] == 1


def test_media_gc_default_behaves_as_before(tmp_path):
    put_old(tmp_path / 'attachments' / 'cu.jpg')
    media_gc.sweep(str(tmp_path), max_age_days=30, max_mb=300)
    assert not (tmp_path / 'attachments' / 'cu.jpg').exists()


# ---- settings: image sync starts OFF ----
def test_image_sync_is_off_by_default():
    assert cfgmod._DEFAULT['backup']['sync_images'] is False


# CI runs every file as a script rather than through pytest; without this block the file would
# only define functions and exit 0 having run no assertion at all.
if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
