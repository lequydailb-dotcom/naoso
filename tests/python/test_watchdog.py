"""The /health watchdog for a Mac running under launchd: the frozen-server case.

    python tests/run.py watchdog

The nastiest hang: the process is ALIVE, the port still LISTENs, yet the event loop is frozen, so
/health never answers and SIGTERM is ignored. launchd's KeepAlive only revives a dead process,
hence watchdog.sh: after N consecutive /health failures it runs `launchctl kickstart -k`. This file
drives the REAL `watchdog.sh check` and only swaps the kick command for `echo` (nobody wants a test
kicking a live server on a dev machine). Counting, threshold, reset and staying out of the way
during an update all run through the real script.
"""

from _paths import ROOT  # noqa: E402,F401
import http.server
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

_fails = []

KICK_MARKER = 'DA_KICK'
# Port 1 is certainly closed: binding below 1024 needs root, and nothing listens there on CI/dev.
DEAD_PORT = 1


def check(name, cond, detail=''):
    note = '  [' + str(detail) + ']' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        _fails.append(name)


SCRIPT = ROOT / 'watchdog.sh'
check('watchdog.sh sits at the repo root (next to install.sh, update.sh)', SCRIPT.exists())
syntax = subprocess.run(['bash', '-n', str(SCRIPT)], capture_output=True, text=True)
check('bash accepts the syntax', syntax.returncode == 0, syntax.stderr)

script_text = SCRIPT.read_text(encoding='utf-8')
check(
    'kicks with launchctl kickstart -k (launchd sends SIGKILL if SIGTERM is ignored)',
    'kickstart -k' in script_text,
)
check(
    'own LaunchAgent com.naota.watchdog, separate from the main com.naota.os job',
    'com.naota.watchdog' in script_text and 'StartInterval' in script_text,
)
check(
    'main job label can be overridden via NAOTA_LAUNCHD_LABEL (kept in step with updater.py)',
    'NAOTA_LAUNCHD_LABEL' in script_text,
)


def run_check(state_dir: str, port: int):
    """One `watchdog.sh check` pass with a fake kick and its own state dir; returns all output."""
    env = {
        **os.environ,
        'NAOTA_PORT': str(port),
        'NAOTA_STATE_DIR': state_dir,
        'NAOTA_WATCHDOG_FAILS': '3',
        'NAOTA_WATCHDOG_KICK_CMD': 'echo ' + KICK_MARKER,
    }
    result = subprocess.run(
        ['bash', str(SCRIPT), 'check'],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env=env,
        timeout=30,
    )
    return (result.stdout or '') + (result.stderr or '')


def fail_count(state_dir: str) -> str:
    counter = Path(state_dir) / 'watchdog-fails'
    return counter.read_text(encoding='utf-8').strip() if counter.exists() else '(chưa có)'


def check_dead_port():
    """Failures add up, the kick comes exactly at 3, then the count starts over."""
    with tempfile.TemporaryDirectory() as state_dir:
        first_two = run_check(state_dir, DEAD_PORT) + run_check(state_dir, DEAD_PORT)
        check(
            'first 2 /health failures: counted, NOT kicked yet',
            KICK_MARKER not in first_two,
            first_two,
        )
        check(
            'the count reads 2 after two failures',
            fail_count(state_dir) == '2',
            fail_count(state_dir),
        )
        third = run_check(state_dir, DEAD_PORT)
        check('3rd failure in a row → kick', KICK_MARKER in third, third)
        check(
            'count goes back to 0 after a kick (no kick storm every minute)',
            fail_count(state_dir) == '0',
            fail_count(state_dir),
        )

        # An update in progress (update_state.json is hot) means stand aside and count nothing.
        (Path(state_dir) / 'update_state.json').write_text(
            '{"phase": "restarting"}', encoding='utf-8'
        )
        during_update = run_check(state_dir, DEAD_PORT)
        check(
            'updater running → watchdog stands aside (a red /health is expected then)',
            'cập nhật' in during_update and fail_count(state_dir) == '0',
            during_update,
        )


class HealthyHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == '/health' else 404)
        self.end_headers()

    def log_message(self, *args):
        pass


def check_healthy_server():
    """A 200 from /health clears the count and never kicks."""
    server = http.server.HTTPServer(('127.0.0.1', 0), HealthyHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory() as state_dir:
        # Pretend two failures just happened.
        (Path(state_dir) / 'watchdog-fails').write_text('2', encoding='utf-8')
        output = run_check(state_dir, server.server_address[1])
        check(
            'green /health → count reset, no kick',
            KICK_MARKER not in output and fail_count(state_dir) == '0',
            output,
        )
    server.shutdown()


check_dead_port()
check_healthy_server()

print()
if _fails:
    print(f'{len(_fails)} check(s) FAILED: ' + ', '.join(_fails))
    sys.exit(1)
print('All watchdog checks passed.')
