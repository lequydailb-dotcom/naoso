"""Only one Naota may own a port, and the updater never launches a copy launchd cannot see.

Background (2026-11-19): a uvicorn the updater had started under nohup sat on port 7777 for eight
days. Meanwhile launchd's KeepAlive copy tried to bind every 10 seconds and failed, after running
its full startup each time.

    python tests/python/test_port_guard.py
"""

import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'server'))
import _paths  # noqa: E402,F401

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-port-guard-')
import port_guard as pg  # noqa: E402
import updater  # noqa: E402

failed_count = 0


def check(label, passed, detail=''):
    global failed_count
    suffix = f'  {detail}' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed_count += 1


SERVER_FOLDER = str(pg.SERVER_DIR)
ORPHAN_PID = 68134
ORPHAN_CMD = '/v/bin/python -m uvicorn main:app --port 7777'
LAUNCHD_ENV = {'XPC_SERVICE_NAME': 'com.naota.os'}


def finished(code, stdout='', stderr=''):
    return subprocess.CompletedProcess([], code, stdout, stderr)


def unused_port():
    probe = socket.socket()
    probe.bind(('127.0.0.1', 0))
    number = probe.getsockname()[1]
    probe.close()
    return number


def uvicorn_on(port):
    return ['uvicorn', 'main:app', '--port', str(port)]


def guard_line_precedes_imports():
    """main.py must call the guard right before importing anything else of its own."""
    source = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
    head = source.split('import brain_seed_i18n')[0]
    return head.rstrip().endswith('port_guard.claim_port()')


# Which command lines count as starting the server.
check(
    'a uvicorn launch counts as the server',
    pg.server_launch(
        ['/x/uvicorn/__main__.py', 'main:app', '--host', '127.0.0.1', '--port', '7788']
    )
    == ('127.0.0.1', 7788),
)
check(
    'the --port=N spelling is read',
    pg.server_launch(['uvicorn', 'main:app', '--port=7790'])[1] == 7790,
)
check(
    'running main.py with python counts as the server',
    pg.server_launch([str(pg.SERVER_DIR / 'main.py')]) is not None,
)
check(
    'a test whose name ends in _main.py does not (it only imports main)',
    pg.server_launch(['tests/python/test_tien_trinh_nen_main.py']) is None,
)
check('pytest importing main does not', pg.server_launch(['/x/pytest', 'tests/python']) is None)
check('an ordinary test script does not', pg.server_launch(['tests/python/test_x.py']) is None)

# Telling an orphaned Naota apart from anything else on the port.
check(
    "uvicorn started from this checkout's server folder is Naota",
    pg.is_naota_server('/v/bin/python -m uvicorn main:app --port 7777', SERVER_FOLDER),
)
check(
    'uvicorn from some other checkout is not',
    not pg.is_naota_server('python -m uvicorn main:app', '/elsewhere'),
)
check(
    'an unrelated program is not', not pg.is_naota_server('cloudflared tunnel run', SERVER_FOLDER)
)
check('the launchd copy is recognised', pg.managed_by_launchd(LAUNCHD_ENV))
check(
    'a custom launchd label is recognised too',
    pg.managed_by_launchd({'XPC_SERVICE_NAME': 'x.j', 'NAOTA_LAUNCHD_LABEL': 'x.j'}),
)
check('a copy started from a terminal is not managed', not pg.managed_by_launchd({}))

orphan = [(ORPHAN_PID, ORPHAN_CMD, SERVER_FOLDER)]
check('the managed copy stops an orphaned Naota', pg.decide(orphan, True) == 'stop')
check('an unmanaged copy never stops anything', pg.decide(orphan, False) == 'exit')
check(
    'the managed copy leaves programs that are not Naota alone',
    pg.decide(orphan + [(9, 'node other.js', '/tmp')], True) == 'exit',
)
check('nobody found on the port (lsof empty) means exit', pg.decide([], True) == 'exit')

# claim_port against a real listening socket.
holder = socket.socket()
holder.bind(('127.0.0.1', 0))
# The probes connect without being accepted; with a backlog of 1 the queue fills and looks free.
holder.listen(64)
busy_port = holder.getsockname()[1]
busy_argv = ['uvicorn', 'main:app', '--host', '127.0.0.1', '--port', str(busy_port)]
log_lines = []
try:
    pg.claim_port(busy_argv, {}, log_lines.append)
    check('busy port without launchd: the process exits', False)
except SystemExit as stop_signal:
    check('busy port without launchd: it exits before startup', stop_signal.code == 3)
check(
    'exactly one readable log line',
    len(log_lines) == 1 and '[port-guard]' in log_lines[0],
    log_lines,
)

with (
    patch.object(pg, 'listener_pids', return_value=[ORPHAN_PID]),
    patch.object(pg, 'process_command', return_value='python -m uvicorn main:app'),
    patch.object(pg, 'process_cwd', return_value=SERVER_FOLDER),
    patch.object(pg, '_stop', side_effect=lambda pid: holder.close()) as stopper,
):
    outcome = pg.claim_port(busy_argv, LAUNCHD_ENV, log_lines.append)
check(
    'the managed copy takes the port from the orphan',
    outcome == 'took-over' and stopper.call_args[0][0] == ORPHAN_PID,
    outcome,
)

open_port = unused_port()
check('a free port needs nothing done', pg.claim_port(uvicorn_on(open_port), {}) == 'free')
shared_env = {}
pg.claim_port(uvicorn_on(open_port), shared_env)
check(
    'a second import inside the same process is skipped',
    pg.claim_port(uvicorn_on(busy_port), shared_env) == 'skipped',
)
check(
    'NAOTA_PORT_GUARD=0 switches the guard off',
    pg.claim_port(busy_argv, {'NAOTA_PORT_GUARD': '0'}) == 'skipped',
)
check('main.py runs the guard ahead of its other imports', guard_line_precedes_imports())

# The updater treats our plist on disk as launchd mode.
fake_home = Path(tempfile.mkdtemp(prefix='naota-home-'))
launch_agents = fake_home / 'Library' / 'LaunchAgents'
launch_agents.mkdir(parents=True)
plist = launch_agents / f'{updater.LAUNCHD_LABEL}.plist'
check('no plist: nothing found', updater.launchd_plist_path(fake_home) is None)
plist.write_text('<string>/other/checkout/server</string>', encoding='utf-8')
check('a plist for another checkout: nothing found', updater.launchd_plist_path(fake_home) is None)
plist.write_text(
    f"<key>WorkingDirectory</key><string>{updater.ROOT / 'server'}</string>", encoding='utf-8'
)
check('our own plist is found', updater.launchd_plist_path(fake_home) == plist)

with (
    patch.object(updater.sys, 'platform', 'darwin'),
    patch.object(
        updater.subprocess, 'run', return_value=finished(113, stderr='Could not find service')
    ),
    patch.object(updater, 'launchd_plist_path', return_value=plist),
):
    check(
        'launchctl print fails yet our plist exists: launchd mode, not nohup',
        updater.has_launchd_job(),
    )
    check('service_mode chooses launchd', updater.service_mode('posix', systemd=False) == 'launchd')

launchctl_calls = []


def kickstart_fails_once(cmd):
    """The first kickstart fails, bootstrap succeeds, and the retried kickstart goes through."""
    launchctl_calls.append(cmd)
    succeeded = cmd[1] == 'bootstrap' or len(launchctl_calls) > 2
    return subprocess.CompletedProcess(cmd, 0 if succeeded else 5, '', '')


with (
    patch.object(updater, 'run', side_effect=kickstart_fails_once),
    patch.object(updater, 'launchd_plist_path', return_value=plist),
    patch.object(updater.subprocess, 'Popen') as popen,
    patch.object(updater, '_kill_pid') as kill,
):
    updater.start_server('launchd', '7777')
check(
    'kickstart failing leads to bootstrap of our plist, then another kickstart',
    [call[1] for call in launchctl_calls] == ['kickstart', 'bootstrap', 'kickstart'],
    launchctl_calls,
)
check('launchd mode never spawns a uvicorn of its own', not popen.called and not kill.called)

with (
    patch.object(updater, 'run', return_value=finished(5)),
    patch.object(updater, 'launchd_plist_path', return_value=plist),
    patch.object(updater, '_pids_on_port', return_value=[4242]),
    patch.object(updater.subprocess, 'Popen') as popen,
    patch.object(updater, '_kill_pid') as kill,
):
    updater.start_server('launchd', '7777')
check(
    'launchctl unusable: the running copy is stopped for KeepAlive to restart',
    kill.call_args[0][0] == 4242 and not popen.called,
)

# If nothing returns once the copy is stopped (a stale plist, the agent switched off), Naota is
# started directly instead of staying down until someone notices.
port_readings = iter([[4242], [], []])
with (
    patch.object(updater, 'run', return_value=finished(5)),
    patch.object(updater, 'launchd_plist_path', return_value=plist),
    patch.object(updater, '_pids_on_port', side_effect=lambda _p: next(port_readings, [])),
    patch.object(updater, 'LAUNCHD_RESPAWN_WAIT_S', 0),
    patch.object(updater, '_start_nohup') as nohup,
    patch.object(updater, '_kill_pid') as kill,
):
    updater.start_server('launchd', '7777')
check(
    'launchd never brings it back: Naota is started directly as the last resort',
    kill.call_args[0][0] == 4242 and nohup.called,
)

with patch.object(updater.subprocess, 'run', return_value=finished(0, '123\n')) as lsof:
    updater._pids_on_port('7777')
check(
    'the port lookup asks for the listener only (not cloudflared or the browser)',
    '-sTCP:LISTEN' in lsof.call_args[0][0],
    lsof.call_args,
)

print('\nFAIL' if failed_count else '\nALL OK')
sys.exit(1 if failed_count else 0)
