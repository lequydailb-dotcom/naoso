"""Safari lost the live socket for minutes on end while Chrome kept its connection.

    python tests/run.py ws_safari

- permessage-deflate is never negotiated, no matter how uvicorn is started: proven against a real
  uvicorn CLI process on default flags, with a client that asks for compression.
- Setting NAOTA_WS_DEFLATE=1 turns compression back on for those who want it.
- A page that reconnects tells the server how it lost the socket; /health/loop lists the most
  recent reports, within size limits.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

failed_labels = []


def expect(label, passed, shown=''):
    suffix = f'  {str(shown)[:400]}' if shown and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed_labels.append(label)


# Part 1: a real uvicorn CLI process, started the way Docker, systemd and update.sh start it.
ECHO_APP = """
import ws_compat
ws_compat.disable_deflate()
from starlette.applications import Starlette
from starlette.routing import WebSocketRoute

async def echo(ws):
    await ws.accept()
    await ws.send_text("x" * 50000)
    await ws.close()

app = Starlette(routes=[WebSocketRoute("/ws", echo)])
"""
BIG_MESSAGE = 50000


def free_port():
    with socket.socket() as finder:
        finder.bind(('127.0.0.1', 0))
        return finder.getsockname()[1]


def wait_for_listener(port, tries=100):
    for _ in range(tries):
        try:
            socket.create_connection(('127.0.0.1', port), timeout=0.2).close()
        except OSError:
            time.sleep(0.1)
        else:
            return


async def receive_offering_deflate(port):
    from websockets.asyncio.client import connect

    async with connect(f'ws://127.0.0.1:{port}/ws', compression='deflate') as connection:
        agreed = connection.response.headers.get('Sec-WebSocket-Extensions') or ''
        message = await connection.recv()
        return agreed, len(message)


def handshake_against_uvicorn(extra_env):
    """Start the echo app under a new uvicorn CLI process; return (agreed extensions, size)."""
    app_dir = Path(tempfile.mkdtemp(prefix='naota-ws-compat-'))
    (app_dir / 'wsapp.py').write_text(ECHO_APP, encoding='utf-8')
    port = free_port()
    child_env = dict(os.environ)
    child_env['PYTHONPATH'] = os.pathsep.join([str(SERVER), str(app_dir)])
    child_env.update(extra_env)
    child_env.pop('UVICORN_WS_PER_MESSAGE_DEFLATE', None)
    command = [
        sys.executable,
        '-m',
        'uvicorn',
        'wsapp:app',
        '--host',
        '127.0.0.1',
        '--port',
        str(port),
    ]
    process = subprocess.Popen(
        command,
        cwd=str(app_dir),
        env=child_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_for_listener(port)
        return asyncio.run(receive_offering_deflate(port))
    finally:
        process.terminate()
        process.wait(timeout=10)


agreed, received = handshake_against_uvicorn({})
expect(
    'uvicorn started from the CLI with default flags declines compression',
    'permessage-deflate' not in agreed,
    agreed,
)
expect('a big message still arrives whole', received == BIG_MESSAGE, received)
agreed, _size = handshake_against_uvicorn({'NAOTA_WS_DEFLATE': '1'})
expect('NAOTA_WS_DEFLATE=1 leaves compression on', 'permessage-deflate' in agreed, agreed)

# ws_compat no longer pulls in uvicorn by itself. When main is imported first (`python main.py`)
# the patch applies as soon as uvicorn.config is loaded.
late_import_script = '; '.join(
    (
        'import sys, ws_compat',
        'ws_compat.disable_deflate()',
        "print('uvicorn' in sys.modules)",
        'import uvicorn.config as u',
        "print(u.Config('x:y').ws_per_message_deflate)",
    )
)
clean_env = dict(os.environ)
clean_env.pop('NAOTA_WS_DEFLATE', None)
late = subprocess.run(
    [sys.executable, '-c', late_import_script],
    cwd=str(SERVER),
    capture_output=True,
    text=True,
    env=clean_env,
)
expect(
    'disable_deflate leaves uvicorn unimported, and a later uvicorn import still has deflate off',
    late.stdout.split() == ['False', 'False'],
    (late.stdout, late.stderr[-300:]),
)

server_main = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
disable_at = server_main.find('ws_compat.disable_deflate()')
app_created_at = server_main.find('app = FastAPI(')
expect(
    'main.py turns deflate off on import, before the app can take connections',
    0 < disable_at < app_created_at,
    (disable_at, app_created_at),
)
expect(
    'python main.py starts uvicorn without deflate too',
    'ws_per_message_deflate=ws_compat.wanted()' in server_main,
)

# Part 2: drop reports posted by the page.
os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ws-drops-')
import main  # noqa: E402
import loop_watch  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app, base_url='http://127.0.0.1:8080')
SAME_ORIGIN = {'origin': 'http://127.0.0.1:8080'}


def recent_reports():
    return client.get('/health/loop').json().get('client_drops')


report = {
    'ua': 'Mozilla/5.0 (Macintosh) Version/18.0 Safari/605.1.15',
    'down_s': 612.4,
    'drops': [
        {'code': 1006, 'clean': False, 'open_s': 3.2, 'at': 1760670000},
        {'code': 'connect_timeout'},
    ],
}
reply = client.post('/diag/ws-drops', headers=SAME_ORIGIN, json=report)
latest = (recent_reports() or [{}])[0]
expect(
    'a page can report how it lost its socket',
    reply.status_code == 200
    and 'Safari' in latest.get('ua', '')
    and latest.get('down_s') == 612.4
    and [drop['code'] for drop in latest.get('drops', [])] == ['1006', 'connect_timeout'],
    (reply.text, latest),
)

too_big = {'ua': 'x' * 999, 'drops': [{'code': 'y' * 99}] * 50, 'down_s': 'bad'}
for _ in range(40):
    loop_watch.note_client_drops(too_big)
kept = recent_reports()
expect(
    'reports are capped: the last 30, up to 10 drops each, short strings',
    len(kept) == loop_watch.CLIENT_DROPS
    and len(kept[0]['drops']) == 10
    and len(kept[0]['ua']) == 200
    and len(kept[0]['drops'][0]['code']) == 20
    and kept[0]['down_s'] == 0.0,
)
expect(
    'a malformed body is ignored, not refused',
    client.post('/diag/ws-drops', headers=SAME_ORIGIN, json={'drops': 'nope'}).status_code == 200,
)

dashboard_js = (ROOT / 'dashboard' / 'app.js').read_text(encoding='utf-8')
drop_hooks = (
    'logDisconnect(ev && ev.code',
    "logDisconnect(cause || 'ping'",
    "logDisconnect('connect_timeout'",
    # From 17/11/2026, a socket found dead on wake from sleep (mid-turn, from the page's point
    # of view) is logged as its own kind.
    "discardDeadSocket('resume')",
)
expect(
    'the page logs every kind of drop (close code, silent socket, hung handshake)',
    all(hook in dashboard_js for hook in drop_hooks),
)
expect(
    'the page sends its report once reconnected (on hello)',
    'reportDropToServer();' in dashboard_js and "'/diag/ws-drops'" in dashboard_js,
)
for relative in ('server/ws_compat.py', 'server/loop_watch.py'):
    source = (ROOT / relative).read_text(encoding='utf-8')
    expect(f'{relative} has no long dash', not any(dash in source for dash in ('\u2014', '\u2013')))

print()
print(
    ('FAIL - ' + str(len(failed_labels)) + ' check(s)')
    if failed_labels
    else 'PASS - test_ws_safari'
)
raise SystemExit(1 if failed_labels else 0)
