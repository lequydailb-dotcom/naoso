"""Syncing IMAGES to GitHub as well (backup.sync_images, OFF by default), and the two traps to block:

1. A machine with a different config deletes across machines: with a multi-machine two-way sync,
   the switch lives in each machine's own settings. A machine that is OFF and prunes images "it
   did not hand over" from the mirror would delete the images an ON machine just pushed. So an OFF
   machine treats images as OUT OF SCOPE: it does not copy, delete or accept them.
2. The media cleaner breaks the backup by itself: media_gc cleans attachments by age; once an image
   is cleaned, the next sync records it as "deleted" and spreads that to every machine. So with image
   sync on, media_gc skips attachments.

Run: python tests/run.py backup_sync_anh (pytest style, needs git for the force-add group)."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import subprocess

import git_brain
import media_gc


def _write_bytes(path, payload=b'x'):
    from pathlib import Path

    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_bytes(payload if isinstance(payload, bytes) else payload.encode('utf-8'))


# Recognition and the filter gate.
def test_la_anh_va_khong_lan_sang_chu():
    assert (
        git_brain.la_anh('a.jpg') and git_brain.la_anh('x/y/B.PNG') and git_brain.la_anh('c.webp')
    )
    assert not git_brain.la_anh('video.mp4') and not git_brain.la_anh('doc.pdf')
    assert not git_brain.la_anh('note.md')

    # svg is TEXT (already synced before this feature), so it is not in the raster image group.
    assert git_brain.la_file_chu('logo.svg') and not git_brain.la_anh('logo.svg')


def test_tran_anh_mac_dinh_va_env(monkeypatch):
    monkeypatch.delenv('NAOTA_SYNC_ANH_MAX_MB', raising=False)
    assert git_brain.anh_max_bytes() == git_brain.ANH_MAX_MB_DEFAULT * 1024 * 1024
    monkeypatch.setenv('NAOTA_SYNC_ANH_MAX_MB', '2')
    assert git_brain.anh_max_bytes() == 2 * 1024 * 1024
    monkeypatch.setenv('NAOTA_SYNC_ANH_MAX_MB', 'rac')
    assert git_brain.anh_max_bytes() == git_brain.ANH_MAX_MB_DEFAULT * 1024 * 1024


def test_backup_skip_theo_co():
    skip_rule = git_brain._backup_skip
    assert skip_rule('brain/attachments/a.jpg') is True, 'mặc định TẮT: ảnh vẫn bị loại như cũ'
    assert skip_rule('brain/attachments/a.jpg', sync_images=True) is False
    assert (
        skip_rule('brain/attachments/clip.mp4', sync_images=True) is True
    ), 'video không bao giờ lên'
    assert (
        skip_rule('brain/inbox/a.jpg', sync_images=True) is True
    ), 'inbox là chỗ trung chuyển, vẫn loại'
    assert (
        skip_rule('brain/Memory/conversations/x.jpg', sync_images=True) is True
    ), 'vùng chặn cứng (log/hội thoại) thắng cả cờ ảnh'
    assert skip_rule('brain/note.md') is False, 'chữ đi qua như cũ'


# _sync_mirror: copying and pruning. Trap 1: a machine with image sync OFF does not copy images, and
# must NEVER delete images another machine already put in the mirror.
def test_tat_khong_chep_va_khong_xoa_cheo(tmp_path):
    src_dir, mirror_dir = tmp_path / 'brains', tmp_path / 'mirror'
    _write_bytes(src_dir / 'b' / 'attachments' / 'moi.jpg', b'j' * 10)
    _write_bytes(src_dir / 'b' / 'note.md', 'chu')
    _write_bytes(mirror_dir / 'b' / 'attachments' / 'cua-may-khac.jpg', b'k' * 10)
    report = git_brain._sync_mirror(str(src_dir), str(mirror_dir), sync_images=False)
    assert not (mirror_dir / 'b' / 'attachments' / 'moi.jpg').exists(), 'tắt thì không chép ảnh'
    assert (
        mirror_dir / 'b' / 'attachments' / 'cua-may-khac.jpg'
    ).exists(), 'máy tắt xoá ảnh máy bật khỏi mirror = mất dữ liệu lan sang mọi máy'
    assert (mirror_dir / 'b' / 'note.md').exists() and report['media_bo_qua'] == 1


def test_bat_chep_anh_va_tra_danh_sach(tmp_path):
    src_dir, mirror_dir = tmp_path / 'brains', tmp_path / 'mirror'
    _write_bytes(src_dir / 'b' / 'attachments' / 'sp.jpg', b'j' * 10)
    _write_bytes(src_dir / 'b' / 'inbox' / 'tam.jpg', b'j' * 10)
    _write_bytes(src_dir / 'b' / 'attachments' / 'clip.mp4', b'v' * 10)
    report = git_brain._sync_mirror(str(src_dir), str(mirror_dir), sync_images=True)
    assert (mirror_dir / 'b' / 'attachments' / 'sp.jpg').exists()
    assert report['image_rels'] == ['b/attachments/sp.jpg']
    assert not (mirror_dir / 'b' / 'inbox' / 'tam.jpg').exists(), 'inbox không lên dù bật'
    assert not (mirror_dir / 'b' / 'attachments' / 'clip.mp4').exists(), 'video không lên'
    assert report['media_bo_qua'] == 2


def test_bat_anh_qua_tran_bi_bo_va_khong_bi_prune(tmp_path, monkeypatch):
    monkeypatch.setenv('NAOTA_SYNC_ANH_MAX_MB', '1')
    src_dir, mirror_dir = tmp_path / 'brains', tmp_path / 'mirror'
    _write_bytes(src_dir / 'b' / 'attachments' / 'to.jpg', b'j' * (1024 * 1024 + 1))
    _write_bytes(mirror_dir / 'b' / 'attachments' / 'to.jpg', b'cu')
    report = git_brain._sync_mirror(str(src_dir), str(mirror_dir), sync_images=True)
    assert report['image_rels'] == [] and report['media_bo_qua'] == 1
    assert (
        mirror_dir / 'b' / 'attachments' / 'to.jpg'
    ).exists(), (
        'ảnh còn trên đĩa mà vắng khỏi keep (quá trần) thì để yên - đổi trần không phải lệnh xoá'
    )


# A machine with it ON that deletes an image on disk prunes it from the mirror, so the deletion
# reaches other machines (as intended).
def test_bat_xoa_that_thi_lan_di(tmp_path):
    src_dir, mirror_dir = tmp_path / 'brains', tmp_path / 'mirror'
    _write_bytes(src_dir / 'b' / 'note.md', 'chu')
    _write_bytes(mirror_dir / 'b' / 'attachments' / 'da-xoa.jpg', b'j')
    git_brain._sync_mirror(str(src_dir), str(mirror_dir), sync_images=True)
    assert not (mirror_dir / 'b' / 'attachments' / 'da-xoa.jpg').exists()


# _apply_back: the receiving direction.
def _run_apply(tmp_path, sync_images):
    mirror_dir, brains_dir = tmp_path / 'mirror', tmp_path / 'brains'
    _write_bytes(mirror_dir / 'b' / 'attachments' / 'tu-may-khac.jpg', b'j')
    _write_bytes(mirror_dir / 'b' / 'note.md', 'chu')
    (brains_dir / 'b').mkdir(parents=True, exist_ok=True)
    report = git_brain._apply_back(
        str(mirror_dir),
        str(brains_dir),
        {'b/attachments/tu-may-khac.jpg', 'b/note.md'},
        0.0,
        sync_images=sync_images,
    )
    return brains_dir, report


def test_apply_back_theo_co(tmp_path):
    brains_dir, report = _run_apply(tmp_path, sync_images=False)
    assert not (
        brains_dir / 'b' / 'attachments' / 'tu-may-khac.jpg'
    ).exists(), 'tắt: không nhận ảnh'
    assert (brains_dir / 'b' / 'note.md').exists() and report['applied'] == 1


def test_apply_back_bat_nhan_anh(tmp_path):
    brains_dir, report = _run_apply(tmp_path, sync_images=True)
    assert (brains_dir / 'b' / 'attachments' / 'tu-may-khac.jpg').exists()
    assert report['applied'] == 2


# Force-add: the brain's .gitignore (copied into the mirror) blocks images, so they have to be added
# by name. Raw logs that the ignore file still blocks must NOT be swept in (by-name force, not -f on
# the whole tree).
def _run_git(cwd, *args):
    return subprocess.run(['git', '-C', str(cwd), *args], capture_output=True, text=True)


def test_force_add_vuot_gitignore_cua_brain(tmp_path):
    mirror_dir = tmp_path / 'mirror'
    mirror_dir.mkdir()
    _run_git(mirror_dir, 'init')
    _run_git(mirror_dir, 'config', 'user.email', 't@t')
    _run_git(mirror_dir, 'config', 'user.name', 't')
    (mirror_dir / 'b').mkdir()
    git_brain._ensure_gitignore_lines(str(mirror_dir / 'b'))
    _write_bytes(mirror_dir / 'b' / 'attachments' / 'sp.jpg', b'j')
    _write_bytes(mirror_dir / 'b' / 'note.md', 'chu')
    _run_git(mirror_dir, 'add', '-A')
    staged_names = _run_git(mirror_dir, 'diff', '--cached', '--name-only').stdout or ''
    assert (
        'b/note.md' in staged_names and 'sp.jpg' not in staged_names
    ), 'tiền đề: add -A bị .gitignore của brain chặn ảnh (không thì force-add là thừa)'
    git_brain._force_add_anh(str(mirror_dir), ['b/attachments/sp.jpg'])
    staged_names = _run_git(mirror_dir, 'diff', '--cached', '--name-only').stdout or ''
    assert 'b/attachments/sp.jpg' in staged_names

    _write_bytes(mirror_dir / 'b' / 'Naota' / 'learn-log' / '2026.md', 'log')
    _run_git(mirror_dir, 'add', '-A')
    assert 'learn-log' not in (_run_git(mirror_dir, 'diff', '--cached', '--name-only').stdout or '')


# Trap 2: with image sync on, media_gc skips attachments but still cleans the inbox.
def test_media_gc_bo_qua_attachments_khi_giu_anh(tmp_path):
    _write_bytes(tmp_path / 'attachments' / 'cu.jpg', b'j')
    _write_bytes(tmp_path / 'inbox' / 'cu.jpg', b'j')
    STALE_AGE = 1.0
    os.utime(tmp_path / 'attachments' / 'cu.jpg', (STALE_AGE, STALE_AGE))
    os.utime(tmp_path / 'inbox' / 'cu.jpg', (STALE_AGE, STALE_AGE))
    sweep_res = media_gc.sweep(str(tmp_path), max_age_days=30, max_mb=300, attachments=False)
    assert (
        tmp_path / 'attachments' / 'cu.jpg'
    ).exists(), (
        'đang backup ảnh mà máy dọn xoá thì lệnh xoá lan đi mọi máy - ảnh backup tự biến mất'
    )
    assert not (tmp_path / 'inbox' / 'cu.jpg').exists(), 'inbox vẫn dọn (không bao giờ sync)'
    assert sweep_res['files'] == 1


def test_media_gc_mac_dinh_van_nhu_cu(tmp_path):
    _write_bytes(tmp_path / 'attachments' / 'cu.jpg', b'j')
    os.utime(tmp_path / 'attachments' / 'cu.jpg', (1.0, 1.0))
    media_gc.sweep(str(tmp_path), max_age_days=30, max_mb=300)
    assert not (tmp_path / 'attachments' / 'cu.jpg').exists()


# Config: image sync is OFF by default.
def test_mac_dinh_tat():
    import config as cfgmod

    assert cfgmod._DEFAULT['backup']['sync_images'] is False


# CI runs each file as a script, not through pytest; without this block the file would define
# functions and exit 0 without running a single assertion.
if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
