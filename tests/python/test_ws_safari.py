"""Safari dropped the live socket for minutes at a time while Chrome stayed connected.

    python tests/run.py ws_safari

- WebSocket compression (permessage-deflate) is never agreed, however uvicorn is launched:
  checked against a real uvicorn CLI process on default settings, with a client that offers it.
- NAOTA_WS_DEFLATE=1 brings compression back for anyone who wants it.
- A page that reconnects reports how it lost the socket; /health/loop shows the latest reports,
  with a size limit.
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

failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


# ---- A real uvicorn CLI process (the way Docker, systemd and update.sh launch it) ----
ECHO_APP_SOURCE = """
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


def unused_port():
    probe = socket.socket()
    probe.bind(('127.0.0.1', 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def wait_until_listening(port, attempts=100):
    for _ in range(attempts):
        try:
            socket.create_connection(('127.0.0.1', port), timeout=0.2).close()
            return
        except OSError:
            time.sleep(0.1)


async def fetch_with_compression_offer(port):
    from websockets.asyncio.client import connect

    async with connect(f'ws://127.0.0.1:{port}/ws', compression='deflate') as ws:
        extensions = ws.response.headers.get('Sec-WebSocket-Extensions') or ''
        payload = await ws.recv()
        return extensions, len(payload)


def handshake_with_uvicorn(extra_env):
    """Serve the echo app from a fresh uvicorn CLI process; return (extensions header, payload size)."""
    app_dir = Path(tempfile.mkdtemp(prefix='naota-ws-compat-'))
    (app_dir / 'wsapp.py').write_text(ECHO_APP_SOURCE, encoding='utf-8')
    port = unused_port()
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(SERVER), str(app_dir)]), **extra_env)
    env.pop('UVICORN_WS_PER_MESSAGE_DEFLATE', None)
    server = subprocess.Popen(
        [sys.executable, '-m', 'uvicorn', 'wsapp:app', '--host', '127.0.0.1', '--port', str(port)],
        cwd=str(app_dir),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_until_listening(port)
        return asyncio.run(fetch_with_compression_offer(port))
    finally:
        server.terminate()
        server.wait(timeout=10)


extensions, payload_size = handshake_with_uvicorn({})
check(
    'uvicorn launched from the CLI on its defaults does not agree to compression',
    'permessage-deflate' not in extensions,
    extensions,
)
check('a large message still arrives in one piece', payload_size == 50000, payload_size)
extensions, _ = handshake_with_uvicorn({'NAOTA_WS_DEFLATE': '1'})
check('NAOTA_WS_DEFLATE=1 keeps compression', 'permessage-deflate' in extensions, extensions)

# ws_compat no longer imports uvicorn itself. When main is imported first (`python main.py`)
# the patch takes effect the moment uvicorn.config loads.
LATE_IMPORT_PROBE = (
    "import sys, ws_compat; ws_compat.disable_deflate(); print('uvicorn' in sys.modules); "
    "import uvicorn.config as u; print(u.Config('x:y').ws_per_message_deflate)"
)
env_without_override = {k: v for k, v in os.environ.items() if k != 'NAOTA_WS_DEFLATE'}
probe = subprocess.run(
    [sys.executable, '-c', LATE_IMPORT_PROBE],
    cwd=str(SERVER),
    capture_output=True,
    text=True,
    env=env_without_override,
)
check(
    'disable_deflate does not import uvicorn, and a uvicorn imported later still has compression off',
    probe.stdout.split() == ['False', 'False'],
    (probe.stdout, probe.stderr[-300:]),
)

main_source = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
compat_at = main_source.find('ws_compat.disable_deflate()')
app_at = main_source.find('app = FastAPI(')
check(
    'main.py switches compression off at import time, before the app accepts connections',
    0 < compat_at < app_at,
    (compat_at, app_at),
)
check(
    'python main.py also launches uvicorn without compression',
    'ws_per_message_deflate=ws_compat.wanted()' in main_source,
)

# ---- Drop reports sent by the page ----
os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ws-drops-')
import main  # noqa: E402
import loop_watch  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app, base_url='http://127.0.0.1:8080')
SAME_ORIGIN = {'origin': 'http://127.0.0.1:8080'}
safari_report = {
    'ua': 'Mozilla/5.0 (Macintosh) Version/18.0 Safari/605.1.15',
    'down_s': 612.4,
    'drops': [
        {'code': 1006, 'clean': False, 'open_s': 3.2, 'at': 1760670000},
        {'code': 'connect_timeout'},
    ],
}
posted = client.post('/diag/ws-drops', headers=SAME_ORIGIN, json=safari_report)


def latest_drop_reports():
    return client.get('/health/loop').json().get('client_drops')


newest = (latest_drop_reports() or [{}])[0]
check(
    'a page reports how it lost its socket',
    posted.status_code == 200
    and 'Safari' in newest.get('ua', '')
    and newest.get('down_s') == 612.4
    and [d['code'] for d in newest.get('drops', [])] == ['1006', 'connect_timeout'],
    (posted.text, newest),
)

oversized_report = {'ua': 'x' * 999, 'drops': [{'code': 'y' * 99}] * 50, 'down_s': 'bad'}
for _ in range(40):
    loop_watch.note_client_drops(oversized_report)
reports = latest_drop_reports()
check(
    'reports are bounded: last 30, at most 10 drops each, short strings',
    len(reports) == loop_watch.CLIENT_DROPS
    and len(reports[0]['drops']) == 10
    and len(reports[0]['ua']) == 200
    and len(reports[0]['drops'][0]['code']) == 20
    and reports[0]['down_s'] == 0.0,
)
check(
    'a junk body is ignored rather than rejected',
    client.post('/diag/ws-drops', headers=SAME_ORIGIN, json={'drops': 'nope'}).status_code == 200,
)

app_js = (ROOT / 'dashboard' / 'app.js').read_text(encoding='utf-8')
DROP_RECORDERS = (
    'logDisconnect(ev && ev.code',
    "logDisconnect(cause || 'ping'",
    "logDisconnect('connect_timeout'",
    # Since 17/11/2026 a socket lost on wake from sleep (mid-turn, as far as the page knew) is
    # recorded separately.
    "discardDeadSocket('resume')",
)
check(
    'the page records every kind of drop (close code, silent socket, stuck handshake)',
    all(marker in app_js for marker in DROP_RECORDERS),
)
check(
    'the page reports once it is back (on hello)',
    'reportDropToServer();' in app_js and "'/diag/ws-drops'" in app_js,
)
for relative_path in ('server/ws_compat.py', 'server/loop_watch.py'):
    module_text = (ROOT / relative_path).read_text(encoding='utf-8')
    check(
        f'{relative_path} has no long dash',
        '\u2014' not in module_text and '\u2013' not in module_text,
    )

print()
print(('FAIL - ' + str(len(failures)) + ' check(s)') if failures else 'PASS - test_ws_safari')
raise SystemExit(1 if failures else 0)
