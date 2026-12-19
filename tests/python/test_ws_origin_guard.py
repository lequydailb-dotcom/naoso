"""WebSocket handshakes obey the same Origin and Host rules as ordinary HTTP requests.

    python tests/run.py ws_origin_guard      (offline)

Starlette never passes a WebSocket scope to HTTP middleware, and the socket routes only demanded
a session once a password was set. A default install (127.0.0.1, no password) therefore let any
site open in the owner's browser connect to /ws/terminal or /ws. web_security.WebSocketGuard now
closes a cross-origin handshake before a route is reached.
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

failed_labels = []


def expect(label, passed, shown=''):
    suffix = f'  [{shown}]' if shown and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed_labels.append(label)


HOST = '127.0.0.1:7777'
OWN_ORIGIN = 'http://127.0.0.1:7777'
HOSTILE_ORIGIN = 'https://evil.example'
ALLOW, REFUSE = True, False

# Part 1: ws_decision on its own. Columns: label, Host, Origin, password set, expected outcome.
cases = (
    ('the same origin gets through', HOST, OWN_ORIGIN, False, ALLOW),
    (
        'a localhost page talking to the 127.0.0.1 socket gets through (both are loopback)',
        HOST,
        'http://localhost:7777',
        False,
        ALLOW,
    ),
    ('a client sending no Origin (not a browser) gets through', HOST, None, False, ALLOW),
    (
        'CANARY: a foreign site is refused while no password is set',
        HOST,
        HOSTILE_ORIGIN,
        False,
        REFUSE,
    ),
    ('a foreign site is refused with a password set as well', HOST, HOSTILE_ORIGIN, True, REFUSE),
    ('Origin "null" (sandboxed iframe, file://) is refused', HOST, 'null', False, REFUSE),
    (
        'a rebinding Host is refused while no password is set',
        'evil.example:7777',
        'http://evil.example:7777',
        False,
        REFUSE,
    ),
    (
        'a LAN address reaching itself gets through',
        '192.168.1.10:7777',
        'http://192.168.1.10:7777',
        False,
        ALLOW,
    ),
    ('a Host that does not parse is refused', 'a/b', None, False, REFUSE),
)
for label, host, origin, password_set, expected in cases:
    refusal = ws.ws_decision(host, origin, password_set)
    expect(label, (refusal is None) == expected)


# Part 2: the guard in front of a one-route app.
async def greet(websocket):
    await websocket.accept()
    await websocket.send_text('hi')
    await websocket.close()


tiny_app = Starlette(routes=[WebSocketRoute('/ws/terminal', greet)])
client = TestClient(
    ws.WebSocketGuard(tiny_app, gate_active=lambda: False), base_url='http://127.0.0.1:7777'
)


def open_terminal(origin):
    return client.websocket_connect('/ws/terminal', headers={'host': HOST, 'origin': origin})


with open_terminal(OWN_ORIGIN) as connection:
    expect('the dashboard can still open its own socket', connection.receive_text() == 'hi')


def hostile_handshake_is_closed():
    try:
        with open_terminal(HOSTILE_ORIGIN) as connection:
            connection.receive_text()
    except WebSocketDisconnect as closed:
        return closed.code == 1008
    except Exception:  # noqa: BLE001 - older Starlette refuses with a different exception
        return True
    return False


expect('CANARY: a foreign site cannot open the terminal socket', hostile_handshake_is_closed())

# Part 3: the real application has the guard installed.
import main  # noqa: E402

middleware_classes = [getattr(entry, 'cls', None) for entry in main.app.user_middleware]
expect('WebSocketGuard is part of main.app', ws.WebSocketGuard in middleware_classes)

print()
if failed_labels:
    print(f'{len(failed_labels)} FAIL')
    sys.exit(1)
print('ALL PASS')
