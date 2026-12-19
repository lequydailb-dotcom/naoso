"""When an update is rolled back, the owner is told WHY the new version failed to start.

    python tests/run.py update_startup_error

No pytest, no network, no real git, pip or server: every command is faked, the same way
test_update_lui_hong does it.

The case behind it: a new version crashed at startup on Python 3.15 (a TypeError in accept_guard).
The updater rolled back, the old version's start then rotated naota.log (Windows) or appended to
it (nohup, launchd), and the screen only said "the new version failed", so the owner had to run
the new version by hand in another folder to see the error. Now the updater reads what the failed
start printed before rolling back, keeps the tail of it in update.log and shows the error line.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-startup-error-')

import update_state  # noqa: E402
import updater  # noqa: E402

failed_labels = []


def expect(label, passed, detail=''):
    trailer = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + trailer)
    if not passed:
        failed_labels.append(label)


PY315_CRASH = """INFO:     Started server process [4242]
Traceback (most recent call last):
  File "C:\\\\Naota\\\\server\\\\main.py", line 30101, in <module>
    uvicorn.run(app, host=host, port=port)
  File "C:\\\\Python315\\\\Lib\\\\asyncio\\\\base_events.py", line 321, in _start_serving
    self._loop._start_serving(
    ~~~~~~~~~~~~~~~~~~~~~~~~~^
TypeError: _start_serving() got an unexpected keyword argument 'context'
"""
CRASH_CAUSE = "TypeError: _start_serving() got an unexpected keyword argument 'context'"
OLD_VERSION_RUNNING = 'INFO:     Uvicorn running on http://127.0.0.1:7777\n'
STALE_LOG = ''.join(f'INFO:     old line {i}\n' for i in range(200))
STALE_LOG += 'Traceback (most recent call last):\n  File "x.py", line 1\n'
STALE_LOG += 'ValueError: an old error from last week\n'
UPDATER_ARGS = [
    'updater.py',
    '--old-sha',
    'old1234567890abcdef',
    '--old-version',
    '0.645.4',
    '--target',
    '9.9.9',
    '--port',
    '7777',
    '--systemd-worker',
]
PATCHED_NAMES = (
    'run',
    'poll_health',
    'start_server',
    'stop_server',
    'service_mode',
    'read_current_version',
    'git_dirty',
    'pip_install',
    '_server_log_files',
    '_read_journal',
)


class CommandResult:
    def __init__(self, rc=0, out='', err=''):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


def replay_failed_update(log_file, on_start, *, mode='nohup', journal=''):
    """Run updater.main() for an update whose new version never answers /health.

    `on_start(number)` runs at each server start (1 is the new version, 2 is the old one after
    the rollback) and does to `log_file` whatever that platform's start does. Returns the exit
    code, the saved update state and the text of update.log.
    """
    start_count = 0
    health_count = 0

    def run_command(cmd):
        if cmd[:2] == ['git', 'rev-parse'] and cmd[-1] == 'HEAD':
            return CommandResult(0, 'old1234567890')
        return CommandResult(0, '')

    def start_server(*_args, **_kwargs):
        nonlocal start_count
        start_count += 1
        on_start(start_count)

    def poll_health(*_args, **_kwargs):
        nonlocal health_count
        health_count += 1
        return health_count > 1  # only the old version, started second, ever answers

    fakes = {
        'run': run_command,
        'poll_health': poll_health,
        'start_server': start_server,
        'stop_server': lambda *args, **kwargs: None,
        'service_mode': lambda *args, **kwargs: mode,
        'read_current_version': lambda: '9.9.9',
        'git_dirty': lambda: False,
        'pip_install': lambda: CommandResult(0),
        '_server_log_files': lambda: [log_file],
        '_read_journal': lambda since: journal,
    }
    update_log = update_state.STATE_DIR / 'update.log'
    update_log.write_text('', encoding='utf-8')
    originals = {name: getattr(updater, name) for name in PATCHED_NAMES}
    original_argv = sys.argv
    try:
        for name in PATCHED_NAMES:
            setattr(updater, name, fakes[name])
        sys.argv = list(UPDATER_ARGS)
        exit_code = updater.main()
    finally:
        for name, value in originals.items():
            setattr(updater, name, value)
        sys.argv = original_argv
    return exit_code, update_state.read_state(), update_log.read_text(encoding='utf-8')


def log_holding(text):
    log_file = Path(tempfile.mkdtemp(prefix='naota-log-')) / 'naota.log'
    log_file.write_text(text, encoding='utf-8')
    return log_file


def append_to(log_file, text):
    with open(log_file, 'a', encoding='utf-8') as handle:
        handle.write(text)


# Case 1, Windows: start-naota.vbs moves naota.log aside and opens a fresh one on every start.
windows_log = log_holding(STALE_LOG)


def windows_start(number):
    windows_log.replace(windows_log.with_name(f'naota-{number}.log'))
    windows_log.write_text(PY315_CRASH if number == 1 else OLD_VERSION_RUNNING, encoding='utf-8')


exit_code, saved, update_log_text = replay_failed_update(windows_log, windows_start, mode='windows')
expect(
    'the rollback still succeeds',
    exit_code == 0 and saved.get('result') == 'rolled_back',
    (exit_code, saved.get('result')),
)
expect(
    'the error line of the failed start is kept',
    saved.get('cause') == CRASH_CAUSE,
    saved.get('cause'),
)
expect('and shown in the result', CRASH_CAUSE in (saved.get('error') or ''), saved.get('error'))
expect(
    "update.log keeps the failed start's traceback",
    'Traceback (most recent call last)' in update_log_text and CRASH_CAUSE in update_log_text,
)
expect(
    "not last week's error from the rotated log",
    'an old error from last week' not in update_log_text,
)

# Case 2, nohup or launchd: both starts append to one naota.log.
shared_log = log_holding(STALE_LOG)
exit_code, saved, update_log_text = replay_failed_update(
    shared_log,
    lambda number: append_to(shared_log, PY315_CRASH if number == 1 else OLD_VERSION_RUNNING),
)
expect(
    "an appended log yields the new start's error, not an older one",
    saved.get('cause') == CRASH_CAUSE,
    saved.get('cause'),
)

# Case 3, no traceback at all: uvicorn's own error line is the cause.
busy_port_log = log_holding('')
PORT_IN_USE = (
    'INFO:     Started server process [7]\n'
    'ERROR:    [Errno 98] error while attempting to bind on address '
    "('127.0.0.1', 7777): address already in use\n"
    'INFO:     Waiting for application shutdown.\n'
)


def port_already_taken(number):
    if number == 1:
        append_to(busy_port_log, PORT_IN_USE)


exit_code, saved, update_log_text = replay_failed_update(busy_port_log, port_already_taken)
expect(
    'without a traceback the last error line is used',
    '[Errno 98]' in (saved.get('cause') or ''),
    saved.get('cause'),
)

# Case 4, systemd: the server writes to the journal instead of a file.
exit_code, saved, update_log_text = replay_failed_update(
    log_holding(''), lambda number: None, mode='systemd', journal=PY315_CRASH
)
expect(
    "a systemd service's error comes from the journal",
    saved.get('cause') == CRASH_CAUSE,
    saved.get('cause'),
)

# Case 5, the failed start wrote nothing: keep the old message and invent no cause.
exit_code, saved, update_log_text = replay_failed_update(
    log_holding(STALE_LOG), lambda number: None
)
expect('nothing new in the log means no cause', not saved.get('cause'), saved.get('cause'))
PLAIN_ROLLBACK = (
    'Bản mới lỗi, đã tự quay về bản cũ.',
    'The new version failed, so Naota rolled back to the old one.',
)
expect(
    'and the plain rolled-back message',
    (saved.get('error') or '') in PLAIN_ROLLBACK,
    saved.get('error'),
)
expect(
    'update.log says the new version wrote nothing',
    'wrote nothing' in update_log_text or 'không ghi gì' in update_log_text,
)

# Case 6, the error-line picker by itself.
colored = '\x1b[31mERROR\x1b[0m:    Traceback (most recent call last):\n  File "a", line 1\nKeyError: \'x\'\n'
expect('ANSI colours are stripped', updater.startup_error(colored) == "KeyError: 'x'")
chained = (
    'Traceback (most recent call last):\n  x\nOSError: first\n\n'
    'During handling of the above exception, another exception occurred:\n\n'
    'Traceback (most recent call last):\n  y\nRuntimeError: second\n'
)
expect(
    'a chained traceback reports the last exception',
    updater.startup_error(chained) == 'RuntimeError: second',
)
expect(
    'plain INFO lines are not an error',
    updater.startup_error('INFO:     Started\nINFO:     Waiting\n') == '',
)

# Case 7, the update screen shows the cause.
console_js = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
expect(
    'both update screens append the cause to the rolled-back line',
    console_js.count('_updCause(status.state)') == 2,
)
for lang in ('vi', 'en'):
    dictionary = (ROOT / 'dashboard' / 'i18n' / f'{lang}.json').read_text(encoding='utf-8')
    expect(f'{lang}.json has cs.upd_rb_cause', '"cs.upd_rb_cause"' in dictionary)

print()
print(
    f'RED {len(failed_labels)}: ' + '; '.join(failed_labels)
    if failed_labels
    else 'GREEN: all passed'
)
sys.exit(1 if failed_labels else 0)
