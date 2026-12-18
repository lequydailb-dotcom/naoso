"""WebSocket handshakes go through the same Origin/Host rules as plain HTTP.

    python tests/run.py ws_origin_guard      (no network)

Starlette's HTTP middleware is never handed a WebSocket scope, and the WS routes only asked
for a session when a password existed. So on a stock install (127.0.0.1, no password) any web
page open in the owner's browser could reach /ws/terminal or /ws. web_security.WebSocketGuard
now drops a cross-origin handshake before any route runs.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-wsguard-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from starlette.applications import Starlette  # noqa: E402
from starlette.routing import WebSocketRoute  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

import web_security as ws  # noqa: E402

failures = []


def check(name, cond, detail=''):
    suffix = f'  [{detail}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        failures.append(name)


LOCAL_HOST = '127.0.0.1:7777'
LOCAL_ORIGIN = 'http://127.0.0.1:7777'
EVIL_ORIGIN = 'https://evil.example'

# ---- Part 1: the decision function alone ---------------------------------------------------
# Each row: label, Host header, Origin header, password set?, should the handshake pass?
DECISIONS = [
    ('same origin is allowed', LOCAL_HOST, LOCAL_ORIGIN, False, True),
    (
        'a localhost page reaching the 127.0.0.1 socket is allowed (both loopback)',
        LOCAL_HOST,
        'http://localhost:7777',
        False,
        True,
    ),
    ('no Origin at all (not a browser) is allowed', LOCAL_HOST, None, False, True),
    (
        'CANARY: a foreign page is refused when there is no password',
        LOCAL_HOST,
        EVIL_ORIGIN,
        False,
        False,
    ),
    ('a foreign page is refused when a password exists too', LOCAL_HOST, EVIL_ORIGIN, True, False),
    ('Origin null (sandboxed iframe, file://) is refused', LOCAL_HOST, 'null', False, False),
    (
        'a DNS-rebinding Host is refused without a password',
        'evil.example:7777',
        'http://evil.example:7777',
        False,
        False,
    ),
    (
        'a LAN IP talking to itself is allowed',
        '192.168.1.10:7777',
        'http://192.168.1.10:7777',
        False,
        True,
    ),
    ('a malformed Host is refused', 'a/b', None, False, False),
]
for label, host, origin, has_password, allowed in DECISIONS:
    verdict = ws.ws_decision(host, origin, has_password)
    check(label, (verdict is None) if allowed else (verdict is not None))


# ---- Part 2: the guard wrapped around a tiny app ---------------------------------------------
async def say_hi(websocket):
    await websocket.accept()
    await websocket.send_text('hi')
    await websocket.close()


guarded_app = ws.WebSocketGuard(
    Starlette(routes=[WebSocketRoute('/ws/terminal', say_hi)]),
    gate_active=lambda: False,
)
client = TestClient(guarded_app, base_url='http://127.0.0.1:7777')


def terminal_headers(origin):
    return {'host': LOCAL_HOST, 'origin': origin}


with client.websocket_connect('/ws/terminal', headers=terminal_headers(LOCAL_ORIGIN)) as sock:
    check("the dashboard's own socket still connects", sock.receive_text() == 'hi')


def foreign_handshake_refused():
    try:
        with client.websocket_connect(
            '/ws/terminal', headers=terminal_headers(EVIL_ORIGIN)
        ) as sock:
            sock.receive_text()
        return False
    except WebSocketDisconnect as exc:
        return exc.code == 1008
    except Exception:  # noqa: BLE001 - some Starlette versions refuse with another error type
        return True


check('CANARY: a foreign page cannot open the terminal socket', foreign_handshake_refused())

# ---- Part 3: the real app installs the guard -------------------------------------------------
import main  # noqa: E402

check(
    'main.app has WebSocketGuard',
    any(getattr(m, 'cls', None) is ws.WebSocketGuard for m in main.app.user_middleware),
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('ALL PASS')
