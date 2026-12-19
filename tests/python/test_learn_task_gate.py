"""Gate on jobs that learn creates by itself: drop the ones a background worker CANNOT do.

What prompted it: the main brain's Kanban board held 28 jobs, every one of them
created by learn. Jobs such as "refresh the Facebook cookie", "post the Drive
link to the Zalo group" or "watch for the Substack post to be approved" all
ended archived or cancelled. The background worker is headless: it can only
work with files inside the brain, has no user at the keyboard, no logged-in
browser, and may not send anything out. Queuing such a job guarantees failure:
one wasted worker run, wasted quota, then a "blocked" notice that only annoys
the owner.

Stopping them at the door costs far less than blocking at run time (the kernel
already blocks external-write unless mode is full).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
from pathlib import Path

from learn import LearnDeps
from learn import LearnFeature
from learn import task_infeasible


def refusal_reason(title, intent=''):
    """Why the gate turns the job away, or something falsy when it may go on the board."""
    return task_infeasible(title, intent)


# Jobs that MUST be refused (real cases taken from the board) ----------------


def test_refuses_jobs_that_need_the_owners_hands():
    """Cookies, logins and OTPs: only the owner can do these; the worker has no logged-in
    browser."""
    assert refusal_reason('Cập nhật cookie Facebook cá nhân (đã hết hạn)')
    assert refusal_reason('Xác thực Google Workspace OAuth tài khoản hi@vuong.ai')
    assert refusal_reason('Đăng nhập lại Zalo', 'phiên hết hạn cần quét mã QR')


def test_refuses_jobs_that_send_or_post_outside():
    """Sending messages or posting: learn always creates jobs in auto mode, so the kernel
    would block them when they run. Better to stop them at the door than spend a worker run
    first and report an error afterwards."""
    assert refusal_reason('Tìm đúng link Drive record coaching chị Nga và gửi vào Zalo nhóm')
    assert refusal_reason('Đăng bài tổng hợp lên Facebook Page')
    assert refusal_reason('Trả lời bình luận khách trên bài quảng cáo')


def test_refuses_jobs_that_only_wait_on_someone_else():
    """Watching or waiting for approval gives the worker nothing to do; it is a reminder in
    disguise."""
    assert refusal_reason("Theo dõi duyệt & publish bài Substack 'AI automation'")
    assert refusal_reason('Chờ đối tác phản hồi báo giá')


def test_refuses_jobs_on_code_outside_the_brain():
    """The WarriorPlus case: changing code of a DIFFERENT project that is not in the brain.
    The worker went hunting for a shell, then for the GitHub API, and got blocked. The brain
    does not contain that repository."""
    assert refusal_reason(
        'Thiết kế credit bonus cho subscription WarriorPlus',
        'Sửa luồng IPN trong repo ShortMason để bonus chỉ cộng ở giao dịch đầu',
    )


# Jobs that MUST get through (the gate must not overreach) -------------------


def test_keeps_jobs_that_work_on_brain_files():
    assert not refusal_reason('Ghi chú 3 lỗi giọng nói cần sửa')
    assert not refusal_reason(
        'Đối chiếu danh mục web vs POS Quán Cơm Mẫu',
        'Đọc 2 file trong brain rồi lập bảng chênh lệch vào một note mới',
    )
    assert not refusal_reason(
        'Tổng hợp bảng giá Submagic vào note',
        'Đọc trang pricing rồi ghi lại thành note trong brain',
    )


def test_keeps_jobs_that_read_live_data():
    """Reading through MCP is something the worker CAN do; do not block it by mistake."""
    assert not refusal_reason('Kiểm tra kết nối POS Cửa Hàng Mẫu bị mất')
    assert not refusal_reason('Lấy doanh thu tuần này từ POS và ghi vào Data Cache')


def test_reason_is_one_short_sentence():
    """The reason ends up in report['blocked'] for the owner to read, so it must be a short
    human sentence rather than a code."""
    owner_sees = refusal_reason('Cập nhật cookie Facebook cá nhân')
    assert isinstance(owner_sees, str) and 0 < len(owner_sees) <= 120
    assert owner_sees == owner_sees.strip()


# Creating jobs on its own is OFF by default ---------------------------------
# Settled: all 28 jobs on that board were machine-made and the owner needed none
# of them. Naota now creates a job only when TOLD to ("give this to Naota" ->
# POST /kanban/task) and no longer infers jobs from chat. The switch stays in
# Settings for anyone who wants it back.


def save_text(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


def build_learner(tmp_path):
    """A LearnFeature whose brain, memory and state all live in `tmp_path`."""
    deps = LearnDeps(
        build_system_prompt=lambda name: '',
        brain_root=lambda name: str(tmp_path),
        brain_memory_dir=lambda name: tmp_path / 'Memory',
        resolve_subfolder=lambda root, key, default: str(tmp_path),
        aux_model=lambda: None,
        atomic_write_text=save_text,
        sessions_store=None,
        state_dir=tmp_path,
        readonly_tools=['Read'],
    )
    return LearnFeature(deps)


def task_switch(settings):
    """The 'create jobs on its own' switch inside a learn config."""
    return settings['capabilities']['task']


def test_creating_jobs_is_off_by_default(tmp_path):
    fresh = build_learner(tmp_path)
    assert task_switch(fresh.DEFAULT) is False
    assert task_switch(fresh.read_config()) is False


def test_old_config_with_jobs_on_is_turned_off_once(tmp_path):
    """Machines already running have a learn_config.json saying task:true. Changing DEFAULT
    is not enough because the saved value wins, so a migration must turn it off exactly ONCE."""
    settings_file = tmp_path / 'learn_config.json'
    old_settings = {'capabilities': {'memory': True, 'wiki': True, 'skill': True, 'task': True}}
    settings_file.write_text(json.dumps(old_settings), encoding='utf-8')

    migrated = build_learner(tmp_path).read_config()
    assert task_switch(migrated) is False
    on_disk = json.loads(settings_file.read_text(encoding='utf-8'))
    assert task_switch(on_disk) is False


def test_owner_turning_it_back_on_is_respected(tmp_path):
    """The migration runs ONCE. If the owner then switches it back on in Settings, that must
    stick rather than being forced off on every read, which would make the switch useless."""
    learner = build_learner(tmp_path)
    settings = learner.read_config()  # first read: migrates and records that it did
    settings['capabilities']['task'] = True  # the owner turns it back on
    learner.write_config(settings)
    assert task_switch(learner.read_config()) is True


if __name__ == '__main__':
    # CI starts every file as a plain script instead of through pytest. Without this block
    # the file would just define functions and exit 0: green, with no assertion run. Seven
    # files were once like that, and four of their assertions were failing unseen.
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
