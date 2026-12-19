"""The updater explains a release fetch or merge in words an owner can act on.

python tests/run.py update_diagnose      (no network)
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-upd-'))
import updater  # noqa: E402

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


def avoids_discarding_work(text):
    """The advice must never tell the owner to throw away their own branch or commits."""
    return 'checkout main' not in text and 'reset --hard' not in text


explanation = updater.chan_doan_pull('Already up to date.')
expect(
    'đã mới nhất: nêu đúng nguồn phát hành chính thức',
    'github.com/vuongtex/naota.git/main' in explanation,
)
expect('đã mới nhất: hướng dẫn Docker nếu cần', 'Docker' in explanation)
expect('không khuyên bỏ nhánh riêng', avoids_discarding_work(explanation))

explanation = updater.chan_doan_pull("Merge made by the 'ort' strategy.")
expect('merge rồi mà VERSION không tăng: nói rõ phiên bản', 'VERSION' in explanation)
for empty_output in ('', None, '   '):
    expect('đầu vào rỗng vẫn có chẩn đoán', bool(updater.chan_doan_pull(empty_output)))

MERGE_CONFLICT = '\n'.join(
    [
        'Auto-merging dashboard/app.js',
        'CONFLICT (content): Merge conflict in dashboard/app.js',
        'CONFLICT (content): Merge conflict in dashboard/style.css',
        'Automatic merge failed; fix conflicts and then commit the result.',
    ]
)
explanation = updater.chan_doan_pull_hong(
    MERGE_CONFLICT, nhanh='fix/local', theo_doi='fork/fix/local'
)
expect(
    'xung đột: gọi tên file',
    all(path in explanation for path in ('dashboard/app.js', 'dashboard/style.css')),
)
expect('xung đột: xác nhận đã hủy merge', 'đã hủy' in explanation)
expect('xung đột: không khuyên bỏ commit riêng', avoids_discarding_work(explanation))
still_merging = updater.chan_doan_pull_hong(MERGE_CONFLICT, merge_aborted=False)
expect('hủy merge thất bại: không khẳng định code giữ nguyên', 'Chưa hủy được' in still_merging)

# Known git failures each get their real cause; an unknown one gets no invented cause.
broken_pull = updater.chan_doan_pull_hong
expect(
    'mất mạng: báo đúng nguyên nhân',
    'mạng' in broken_pull('fatal: unable to access: Could not resolve host: github.com'),
)
expect(
    'GitHub từ chối quyền: báo đúng nguyên nhân',
    'quyền' in broken_pull('fatal: Authentication failed'),
)
expect(
    'file cục bộ chặn merge: hướng dẫn kiểm tra',
    'git status' in broken_pull('error: Your local changes would be overwritten by merge'),
)
expect('lỗi lạ không bịa nguyên nhân', broken_pull('fatal: một lỗi chưa từng gặp') == '')

# Overrides in the environment must not point the Update button somewhere other than /version.
overrides = {'NAOTA_UPDATE_REMOTE': 'some-fork', 'NAOTA_UPDATE_BRANCH': 'stable'}
os.environ.update(overrides)
expect(
    'nút cập nhật luôn dùng cùng nguồn với /version',
    updater.release_source() == ('https://github.com/vuongtex/naota.git', 'main'),
)
for name in overrides:
    os.environ.pop(name, None)

if failed_labels:
    print(f'THẤT BẠI {len(failed_labels)}: {failed_labels}')
    sys.exit(1)
print('OK - test_update_diagnose: tất cả pass')
