"""Zalo QR sign-in when the CLI's JSON lines never reach Naota.

    python tests/run.py zalo_qr_login      (offline; drives a tiny fake CLI that this test writes)

Reported from Docker on a VPS: the dialog sat on "starting" for ten minutes although
`.zalo-agent-cli/qr.png` was already complete in the session folder. Each reopen launched another
CLI in another folder, and closing the dialog left the CLI alive until its 3 minute timeout.
What this file pins down:
  1. with a silent stdout the QR comes from the saved picture, and never from a half written one;
  2. a second start while a scan is pending returns the pending sign-in (one CLI, one folder);
  3. an account saved by the CLI completes the sign-in exactly once, under the saved name;
  4. cancelling stops the CLI and deletes its folder;
  5. when no QR ever appears the error says so and quotes the last stderr line, not "expired";
  6. a JSON line preceded by terminal noise is still understood;
  7. a CLI that both prints success and saves the account yields one connection, not two;
  8. closing the dialog cancels the Zalo sign-in, as it already did for the other QR flows.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import base64
import os
import re
import struct
import sys
import tempfile
import time
import zlib

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zaloqr-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import localefmt  # noqa: E402
import mcp_hub  # noqa: E402
import mcp_store  # noqa: E402
import zalo_login  # noqa: E402
from config import STATE_DIR  # noqa: E402

failures = []


def check(label, passed, detail=''):
    suffix = ''
    if detail and not passed:
        suffix = '  [' + str(detail)[:300] + ']'
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


def png_chunk(kind, payload):
    crc = zlib.crc32(kind + payload) & 0xFFFFFFFF
    return struct.pack('>I', len(payload)) + kind + payload + struct.pack('>I', crc)


def one_pixel_png():
    header = struct.pack('>IIBBBBB', 1, 1, 8, 0, 0, 0, 0)
    pixels = zlib.compress(b'\x00\x00')
    return (
        b'\x89PNG\r\n\x1a\n'
        + png_chunk(b'IHDR', header)
        + png_chunk(b'IDAT', pixels)
        + png_chunk(b'IEND', b'')
    )


# The fake CLI. FAKE_MODE picks a script; HOME is the session folder Naota hands it.
FAKE_CLI_SOURCE = r"""
import json
import os
import sys
import time

cli_dir = os.path.join(os.environ['HOME'], '.zalo-agent-cli')
os.makedirs(cli_dir, exist_ok=True)
with open(os.environ['FAKE_PNG'], 'rb') as source:
    picture = source.read()


def write_qr_slowly():
    # Two writes with a pause between them, so Naota can catch the file half written.
    with open(os.path.join(cli_dir, 'qr.png'), 'wb') as target:
        target.write(picture[:20])
        target.flush()
        time.sleep(1.5)
        target.write(picture[20:])


def wait_until_scanned():
    marker = os.path.join(os.environ['HOME'], 'scan')
    while not os.path.exists(marker):
        time.sleep(0.1)


def store_account(own_id, display_name):
    cred_dir = os.path.join(cli_dir, 'credentials')
    os.makedirs(cred_dir, exist_ok=True)
    with open(os.path.join(cred_dir, 'cred_%s.json' % own_id), 'w') as cred:
        cred.write('{}')
    accounts = [{'ownId': own_id, 'name': display_name, 'active': True}]
    with open(os.path.join(cli_dir, 'accounts.json'), 'w') as listing:
        listing.write(json.dumps(accounts))


mode = os.environ['FAKE_MODE']
if mode == 'silent':
    # Saves the QR and the account but never prints a line and never exits.
    write_qr_slowly()
    wait_until_scanned()
    store_account('333', 'Shop C')
elif mode == 'noqr':
    print('Login failed: getaddrinfo ENOTFOUND id.zalo.me', file=sys.stderr, flush=True)
elif mode == 'noise':
    event = {'event': 'qr', 'dataUrl': 'data:image/png;base64,QUFB'}
    print('\x1b[2K' + json.dumps(event), flush=True)
elif mode == 'both':
    write_qr_slowly()
    wait_until_scanned()
    store_account('444', 'Shop D')
    print(json.dumps({'event': 'login_success', 'ownId': '444', 'name': 'Shop D'}), flush=True)
    sys.exit(0)
time.sleep(120)
"""

PNG = one_pixel_png()
fixture_dir = tempfile.mkdtemp(prefix='fake-cli-')
png_path = os.path.join(fixture_dir, 'qr.png')
fake_cli_path = os.path.join(fixture_dir, 'fake_cli.py')
with open(png_path, 'wb') as handle:
    handle.write(PNG)
with open(fake_cli_path, 'w', encoding='utf-8') as handle:
    handle.write(FAKE_CLI_SOURCE)
os.environ['FAKE_PNG'] = png_path

# Point the login module at the fake CLI, shorten its timers and capture saved connections.
added_connections = []


def record_connection(connector_id, data):
    added_connections.append(data)
    return 'conn-%d' % len(added_connections), None


for module, attribute, replacement in (
    (zalo_login, '_npx_argv', lambda: [sys.executable, fake_cli_path]),
    (zalo_login, '_POLL_S', 0.2),
    (zalo_login, '_SAVED_GRACE_S', 0.5),
    (localefmt, 'ngon_ngu_giao_dien', lambda: 'en'),
    (mcp_hub, 'invalidate_cache', lambda: None),
    (mcp_store, 'resolved', lambda enabled_only=True: []),
    (mcp_store, 'add_connection', record_connection),
):
    setattr(module, attribute, replacement)


def eventually(condition, seconds=8.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.1)
    return condition()


def session_folders():
    parent = STATE_DIR / 'connector-home'
    if not parent.is_dir():
        return []
    return sorted(entry.name for entry in parent.iterdir())


def begin(mode, timeout=180):
    os.environ['FAKE_MODE'] = mode
    zalo_login._TIMEOUT = timeout
    reply = zalo_login.start(label='Shop')
    assert reply.get('ok'), reply
    return reply['sid']


def status_of(sid):
    return zalo_login.status(sid)


def phase(sid):
    return status_of(sid)['state']


def session_home(sid):
    return zalo_login._sessions[sid]['home']


def mark_scanned(home):
    open(os.path.join(home, 'scan'), 'w').close()


try:
    # 1 to 3: a CLI that never prints anything
    sid = begin('silent')
    home = session_home(sid)
    time.sleep(1.0)
    check('a half written qr.png is not shown', phase(sid) == 'starting', phase(sid))
    expected_qr = 'data:image/png;base64,' + base64.b64encode(PNG).decode()
    check(
        'the QR comes from the saved picture even though the CLI printed nothing',
        eventually(lambda: phase(sid) == 'qr') and status_of(sid)['qr'] == expected_qr,
        phase(sid),
    )
    second = zalo_login.start(label='Shop 2')
    check(
        'a second start while the QR waits returns the same sign-in',
        second.get('sid') == sid,
        second,
    )
    check('one session folder, not one per attempt', len(session_folders()) == 1, session_folders())
    mark_scanned(home)
    check(
        'an account saved by the CLI completes the sign-in',
        eventually(lambda: phase(sid) == 'done'),
        status_of(sid),
    )
    check(
        'one connection, under the saved name, pointing at that folder',
        len(added_connections) == 1
        and added_connections[0]['label'] == 'Shop C'
        and added_connections[0]['config']['home_dir'] == home,
        added_connections,
    )
    process = zalo_login._sessions[sid]['proc']
    zalo_login.cancel(sid, keep=True)
    check(
        'a completed sign-in keeps its folder',
        eventually(lambda: process.poll() is not None) and os.path.isdir(home),
    )

    # 4: cancelling
    sid = begin('silent')
    home = session_home(sid)
    check(
        'a fresh sign-in can start once the previous one finished',
        len(session_folders()) == 2 and eventually(lambda: phase(sid) == 'qr'),
        session_folders(),
    )
    process = zalo_login._sessions[sid]['proc']
    zalo_login.cancel(sid)
    check(
        'cancel stops the CLI and deletes its folder',
        eventually(lambda: process.poll() is not None and not os.path.exists(home)),
        (process.poll(), os.path.exists(home)),
    )
    check(
        'a cancelled sign-in reports Cancelled',
        phase(sid) == 'error' and status_of(sid)['error'] == 'Cancelled',
        status_of(sid),
    )

    # 5: the QR never appears
    sid = begin('noqr', timeout=2)
    home = session_home(sid)

    def explains_missing_qr():
        if phase(sid) != 'error':
            return False
        message = status_of(sid)['error']
        return 'no QR code' in message and 'ENOTFOUND' in message and 'expired' not in message

    check(
        "no QR in time: the error says no QR came and quotes the CLI's reason",
        eventually(lambda: phase(sid) == 'error') and explains_missing_qr(),
        status_of(sid),
    )
    check('no QR in time: the folder is deleted', eventually(lambda: not os.path.exists(home)))

    # 6: terminal noise ahead of the JSON
    sid = begin('noise')
    check(
        'a JSON line behind a terminal escape code still shows the QR',
        eventually(lambda: phase(sid) == 'qr') and status_of(sid)['qr'].endswith('QUFB'),
        status_of(sid),
    )
    zalo_login.cancel(sid)

    # 7: success reported on stdout AND through the saved account
    added_connections.clear()
    sid = begin('both')
    home = session_home(sid)
    eventually(lambda: phase(sid) == 'qr')
    mark_scanned(home)
    check(
        'success line plus saved account: done',
        eventually(lambda: phase(sid) == 'done'),
        status_of(sid),
    )
    time.sleep(1.5)
    check(
        'success line plus saved account: a single connection',
        len(added_connections) == 1,
        added_connections,
    )

    # 8: closing the dialog cancels the Zalo sign-in like the other QR flows
    console_js = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
    cancel_on_close = re.search(
        r"const (\w+) = await postJson\(\s*(\w+) \+ '/start'[\s\S]{0,600}?"
        r"\n\t{3}_qrCancel = \(\) => postJson\(\2 \+ '/cancel', \{ sid: \1\.sid \}\);",
        console_js,
    )
    check('closing the QR dialog cancels the Zalo sign-in too', cancel_on_close is not None)
finally:
    for pending_sid in list(zalo_login._sessions):
        zalo_login.cancel(pending_sid, keep=True)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('all ok')
