"""The updater's ROLLBACK path: whichever step breaks, the message has to name that step.

    python tests/run.py update_lui_hong

No pytest, no network, no real git or pip: every command is replaced by a fake.

Background: the update button often failed to update, the fallback to the old version failed
too, and the whole install ended up dead. Reading the code showed two decisive rollback steps
whose exit codes NOBODY checked: `git reset --hard` and `pip install`.

The damage went beyond silence. If `git reset` slips, the source is STILL THE BROKEN NEW
RELEASE, so every restart fails the same way, while the old message ("Bản mới lỗi và lùi bản
cũng chưa lên. Xem update.log.") led people to believe the code was back on the old version.
Those two situations need completely different repairs, so a wrong message is worse than none.

This test RUNS the real `updater.main()` with fake git/pip/server and then reads the state it
wrote.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from unittest.mock import patch

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-lui-test-')

import update_state as us  # noqa: E402
import updater  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


OLD_HEAD = 'old1234567890'
NEW_HEAD = 'moi9999999999'
UPDATER_ARGV = [
    'updater.py',
    '--old-sha',
    'old1234567890abcdef',
    '--old-version',
    '0.55.28',
    '--target',
    '9.9.9',
    '--port',
    '7777',
]


class FakeProcess:
    def __init__(self, returncode=0, stdout='', stderr=''):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def failed_update(*, reset_rc=0, head=OLD_HEAD, pip_rc=0, old_comes_back=False, new_pip_rc=0):
    """Replay one update that goes wrong and return (exit code, final state).

    Health checks fail on EVERY call by default: the new release does not come up (so the
    updater must roll back) and the old one does not either (so it must report an error),
    which is exactly what the owner saw. `old_comes_back=True` keeps the new release broken
    but lets the old one start again.

    `new_pip_rc` is the result of the first pip run (the new release), `pip_rc` that of every
    later run (reinstalling for the old release).
    """
    pip_runs = 0
    health_calls = 0

    def fake_run(cmd):
        if cmd[:2] == ['git', 'reset']:
            return FakeProcess(reset_rc)
        if cmd[:2] == ['git', 'rev-parse'] and cmd[-1] == 'HEAD':
            return FakeProcess(0, head)
        if cmd[:2] == ['git', 'pull']:
            return FakeProcess(0, 'Updating abc..def')
        return FakeProcess(0, '')

    def fake_pip():
        nonlocal pip_runs
        pip_runs += 1
        return FakeProcess(new_pip_rc if pip_runs == 1 else pip_rc)

    def fake_health(*args, **kwargs):
        # The first probe is for the new release, which always fails (otherwise there would be
        # no rollback to test); later probes check the old release after the rollback.
        nonlocal health_calls
        health_calls += 1
        return old_comes_back and health_calls > 1

    fakes = dict(
        run=fake_run,
        poll_health=fake_health,
        start_server=lambda *a, **k: None,
        stop_server=lambda *a, **k: None,
        service_mode=lambda *a, **k: 'nohup',
        read_current_version=lambda: '9.9.9',  # differs from the old one, so no version_mismatch
        git_dirty=lambda: False,
        pip_install=fake_pip,
    )
    with patch.multiple(updater, **fakes), patch.object(sys, 'argv', UPDATER_ARGV):
        exit_code = updater.main()
    return exit_code, us.read_state()


def error_of(state):
    return state.get('error') or ''


# 1. git reset FAILS: the worst case, and it has to be said plainly.
exit_code, state = failed_update(reset_rc=1, head=NEW_HEAD)
message = error_of(state)
check('lùi hỏng thì trả mã lỗi', exit_code == 1)
check('kết quả ghi đúng là rollback_failed', state.get('result') == 'rollback_failed')
check('nói rõ là LÙI MÃ NGUỒN không thành', 'lùi mã nguồn KHÔNG thành' in message)
# The most important line in this file: the owner must know WHICH code the machine runs.
check('nói rõ mã nguồn vẫn là bản mới đang lỗi', 'vẫn là bản mới đang lỗi' in message)
check('đưa luôn lệnh chữa, không bắt đi đọc log', 'git reset --hard old12345678' in message)

# 2. reset exits 0 but HEAD did not move. This really happens on Windows when another
# process holds a file and the reset only half works; trusting the exit code misses it.
exit_code, state = failed_update(reset_rc=0, head=NEW_HEAD)
check(
    'reset báo OK mà HEAD sai thì VẪN coi là hỏng',
    'lùi mã nguồn KHÔNG thành' in error_of(state),
)

# 3. pip fails for the old release.
exit_code, state = failed_update(pip_rc=1)
message = error_of(state)
check('pip của bản cũ hỏng thì nêu ra', 'cài lại thư viện cho bản cũ thất bại' in message)
check('kèm lệnh chạy lại', 'pip install -r requirements.txt' in message)
check('và KHÔNG đổ oan cho git khi git đã lùi đúng', 'lùi mã nguồn KHÔNG thành' not in message)

# 4. Every step worked and the server still does not start. With nothing to blame, say that
# instead of inventing a cause.
exit_code, state = failed_update(pip_rc=0)
message = error_of(state)
check(
    'lùi đúng, pip xong mà vẫn không lên thì nêu nghi vấn cổng bị giữ',
    'cổng đang bị tiến trình khác giữ' in message,
)
check(
    'và không bịa ra lỗi git hay pip',
    'lùi mã nguồn KHÔNG thành' not in message and 'cài lại thư viện' not in message,
)

# 5. The new release could not install its libraries either.
exit_code, state = failed_update(pip_rc=0, new_pip_rc=1)
check(
    'chỉ ra rằng lỗi nhiều khả năng ở môi trường, không ở mã nguồn',
    'lỗi nằm ở môi' in error_of(state),
)

# 6. A rollback that WORKS must not complain about anything.
exit_code, state = failed_update(old_comes_back=True)
check('bản cũ lên lại được thì báo rolled_back', state.get('result') == 'rolled_back')
check('và trả mã 0', exit_code == 0)

print()
if failures:
    print(f'FAIL - test_update_lui_hong: {len(failures)} lỗi: {failures}')
    sys.exit(1)
print('OK - test_update_lui_hong: tất cả pass')
