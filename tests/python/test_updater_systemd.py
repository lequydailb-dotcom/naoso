"""The updater must find its own systemd unit and step out of that unit's cgroup before stopping it.

The old updater had two faults on a native Linux install:
- it always ran `systemctl stop naota`. An install named through NAOTA_NAME (install.sh makes
  naota-shop.service) stopped some other instance or nothing, and "naota.service" was matched
  as a substring.
- it lived inside the service's cgroup, which start_new_session does not leave. Under
  KillMode=mixed, stopping the service killed the updater halfway and Naota stayed down.

    python tests/python/test_updater_systemd.py
"""

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'server'))
import _paths  # noqa: E402,F401  - private temp folder, removed on exit (see _paths.py)

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-upd-systemd-')
import updater  # noqa: E402
import update_state as us  # noqa: E402

fails = 0


def check(name, cond, extra=''):
    global fails
    if cond:
        print('ok   ' + name)
        return
    fails += 1
    print('FAIL ' + name + (f'  {extra}' if extra else ''))


def answer(code=0, out='', err=''):
    return SimpleNamespace(returncode=code, stdout=out, stderr=err)


def unit_files(listing):
    return lambda *a, **k: answer(out=listing)


def fresh_state():
    us.write_state({'phase': 'preparing', 'result': None, 'error': None})


V2_CGROUP = '0::/system.slice/naota-shop.service\n'
V1_CGROUP = '12:pids:/system.slice/naota.service\n1:name=systemd:/system.slice/naota.service\n'
TERMINAL_CGROUP = '0::/user.slice/user-1000.slice/user@1000.service/app.slice/vte-spawn-1.scope\n'
name_of = updater.systemd_service_name

check('unit name: NAOTA_NAME wins', name_of('naota-shop', V1_CGROUP) == 'naota-shop')
check(
    'unit name: a NAOTA_NAME with odd characters is ignored',
    name_of('bad name;rm', V2_CGROUP) == 'naota-shop',
)
check(
    'unit name: read from the cgroup (v2 and v1)',
    name_of('', V2_CGROUP) == 'naota-shop' and name_of('', V1_CGROUP) == 'naota',
)
check('unit name: a terminal session falls back to naota', name_of('', TERMINAL_CGROUP) == 'naota')

with patch.dict(os.environ, {'NAOTA_NAME': 'naota'}):
    listing = unit_files('naota-shop.service enabled enabled\n')
    with patch.object(updater.subprocess, 'run', listing):
        check(
            'has_systemd: naota.service is not found inside naota-shop.service',
            updater.has_systemd() is False,
        )
    listing = unit_files('naota.service enabled enabled\n')
    with patch.object(updater.subprocess, 'run', listing):
        check('has_systemd: the exact unit is found', updater.has_systemd() is True)


def launch_args(port):
    return SimpleNamespace(
        old_sha='abc123', old_version='0.1.0', target='0.2.0', port=port, server_pid=42
    )


def after(cmd, flag):
    return cmd[cmd.index(flag) + 1]


def systemd_mode(*a, **k):
    return 'systemd'


def fake_run(replies, seen):
    """Stand in for subprocess.run: a normal user may not create system units, only user ones."""

    def run(cmd, **kw):
        seen.append((cmd, kw.get('env')))
        if cmd[:2] == ['systemctl', 'show']:
            return answer(out=replies.get(cmd[3], '') + '\n')
        if cmd[:2] == ['systemd-run', '--user']:
            return replies['user']
        if cmd[0] == 'systemd-run':
            return answer(
                1,
                err='Failed to start transient service unit: Interactive authentication required.',
            )
        return answer()

    return run


def user_launches(seen):
    return [cmd for cmd, _ in seen if cmd[:2] == ['systemd-run', '--user']]


if hasattr(os, 'getuid'):
    worker = updater._systemd_worker_command(launch_args('7778'), 'naota-shop')
    check(
        "worker: started as its own transient unit, outside the service's cgroup",
        worker[0] == 'systemd-run' and any(x.startswith('--unit=naota-update-') for x in worker),
    )
    wanted = [
        '--setenv=NAOTA_NAME=naota-shop',
        '--setenv=NAOTA_PORT=7778',
        f'--setenv=NAOTA_STATE_DIR={us.STATE_DIR}',
        f'--property=User={os.getuid()}',
    ]
    check(
        'worker: keeps the unit name, port and state folder, runs as the same user',
        all(item in worker for item in wanted),
    )
    check(
        'worker: same arguments plus --systemd-worker, so it does not split again',
        worker[-1] == '--systemd-worker'
        and after(worker, '--old-sha') == 'abc123'
        and after(worker, '--target') == '0.2.0'
        and after(worker, '--server-pid') == '42',
    )

    first_argv = ['updater.py', '--old-sha', 'abc', '--port', '7777']
    ran = []

    def record_command(cmd, **kw):
        ran.append(cmd[0])
        return answer()

    with (
        patch.object(updater, 'service_mode', systemd_mode),
        patch.object(updater, 'stop_server', lambda *x, **k: ran.append('stop')),
        patch.object(updater.subprocess, 'run', record_command),
        patch.object(sys, 'argv', first_argv),
    ):
        code = updater.main()
    check(
        'systemd: the first updater only hands over to the worker, it never stops the service itself',
        code == 0 and ran == ['systemd-run'],
        ran,
    )

    fresh_state()
    with (
        patch.object(updater, 'service_mode', systemd_mode),
        patch.object(updater, 'stop_server', lambda *x, **k: ran.append('stop')),
        patch.object(updater.subprocess, 'run', lambda c, **k: answer(1, err='Access denied')),
        patch.object(sys, 'argv', first_argv),
    ):
        code = updater.main()
    saved = us.read_state()
    check(
        'systemd-run refused: Naota is left running and the screen says why',
        code == 1
        and 'stop' not in ran
        and saved.get('phase') == 'error'
        and 'Access denied' in (saved.get('error') or ''),
        saved,
    )

    # Service running as a plain user (User= in the unit). Seen in the field: every Update click
    # failed with "Interactive authentication required" because only root may create system
    # units. The worker now moves to the user's own systemd manager and restarts Naota with a
    # signal, which needs no extra rights.
    GOOD = answer()
    NO_BUS = answer(1, err='Failed to connect to bus: No medium found')
    args = launch_args('7777')
    as_user = patch.object(updater.os, 'geteuid', lambda: 1000)

    seen = []
    with (
        as_user,
        patch.object(
            updater.subprocess, 'run', fake_run({'Restart': 'always', 'user': GOOD}, seen)
        ),
    ):
        launched = updater._launch_systemd_worker(args)
    user_cmd = next(iter(user_launches(seen)), None)
    check(
        "normal user: the system unit is refused, the user's own manager takes the worker",
        launched and user_cmd,
        seen,
    )
    check(
        'normal user: the worker restarts Naota by signal and asks for no User=/Group=',
        user_cmd
        and user_cmd[-2:] == ['--systemd-worker', '--restart-by-signal']
        and not any(x.startswith('--property=User=') for x in user_cmd),
    )
    runtime_dir = Path(f'/run/user/{os.getuid()}')
    check(
        'normal user: the worker gets the user bus even from inside a system service',
        all(
            (env or {}).get('XDG_RUNTIME_DIR') is not None or not runtime_dir.is_dir()
            for cmd, env in seen
            if cmd[:2] == ['systemd-run', '--user']
        ),
    )

    fresh_state()
    seen = []
    with (
        as_user,
        patch.object(
            updater.subprocess, 'run', fake_run({'Restart': 'always', 'user': NO_BUS}, seen)
        ),
    ):
        launched = updater._launch_systemd_worker(args)
    message = us.read_state().get('error') or ''
    needed = [
        'Interactive authentication required',
        'git pull --ff-only',
        'systemctl restart',
        'enable-linger',
    ]
    check(
        'no user manager either: Naota is left running and the screen says how to update and how to fix the button',
        not launched and all(part in message for part in needed),
        message,
    )

    # Field case on a VPS with no linger: /run/user is readable by root only, so the mere check
    # raised PermissionError, the updater died and the page sat on "preparing" forever. It has to
    # reach the readable error instead.
    fresh_state()
    seen = []

    class _RunUserRefused(type(Path())):
        # Only the runtime folder probe fails; the state file and repo paths keep working.
        def is_dir(self):
            if 'user' in self.parts:
                raise PermissionError(13, 'Permission denied', str(self))
            return super().is_dir()

    with (
        as_user,
        patch.dict(updater.os.environ, {'XDG_RUNTIME_DIR': '/run/user/988'}),
        patch.object(updater, 'Path', _RunUserRefused),
        patch.object(
            updater.subprocess, 'run', fake_run({'Restart': 'always', 'user': NO_BUS}, seen)
        ),
    ):
        launched = updater._launch_systemd_worker(args)
    saved = us.read_state()
    check(
        'a root-only /run/user does not crash the updater: the page gets the error and the fix',
        not launched
        and saved.get('phase') == 'error'
        and 'enable-linger' in (saved.get('error') or ''),
        saved,
    )

    fresh_state()
    seen = []
    with (
        as_user,
        patch.object(
            updater.subprocess, 'run', fake_run({'Restart': 'on-failure', 'user': GOOD}, seen)
        ),
    ):
        launched = updater._launch_systemd_worker(args)
    check(
        'only Restart=always is restarted by signal (on-failure treats SIGTERM as clean and stays down)',
        not launched and not user_launches(seen),
        seen,
    )

    # Signal mode: the old server keeps serving while the release is merged, one signal swaps it.
    signalled, notes = [], []
    with (
        patch.object(updater, '_unit_main_pid', lambda name: 4242),
        patch.object(updater, '_kill_pid', lambda pid, timeout_s=15: signalled.append(pid)),
        patch.object(updater, 'log', notes.append),
    ):
        updater.stop_server('systemd-signal', 4242, '7777')
        check('signal mode: stopping does not touch the running server', signalled == [])
        updater.start_server('systemd-signal', '7777')
        check(
            "signal mode: starting signals the unit's main process so systemd brings up the new code",
            signalled == [4242],
        )

    modes = []

    def stop_and_bail(mode, *x, **k):
        modes.append(mode)
        raise SystemExit(7)

    worker_argv = first_argv + ['--systemd-worker', '--restart-by-signal']
    with (
        patch.object(updater, 'service_mode', systemd_mode),
        patch.object(updater, 'stop_server', stop_and_bail),
        patch.object(sys, 'argv', worker_argv),
    ):
        try:
            updater.main()
        except SystemExit:
            pass
    check('--restart-by-signal puts the worker in signal mode', modes == ['systemd-signal'], modes)

sys.exit(1 if fails else 0)
