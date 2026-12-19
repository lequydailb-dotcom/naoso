"""Routes that skip the login for local callers must refuse anything relayed by a tunnel or proxy.

    python tests/python/test_local_exempt_tunnel.py

/reminders, /reminders/cancel, /reminders/update and /telegram/send-file need no login so the
engines and the naota_schedule plugin on this machine can reach them. The guard used to trust
the client address alone, but the built-in Cloudflare Tunnel, Tailscale serve and a reverse
proxy on a VPS all connect from 127.0.0.1. Anyone holding the tunnel URL could therefore queue
a task or script reminder at full permission without signing in. Caught in review; no network.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-tunnel-')

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failures = []


def check(label, passed, extra=''):
    """Print a result line; on failure show the status code that came back."""
    note = '  ' + str(extra) if extra and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


# Behave like a server with a password set, which is the only way the tunnel ever runs.
main.cfgmod.gate_active = lambda: True
main.cfgmod.auth_enabled = lambda: True

SERVER_URL = 'http://127.0.0.1:7777'
same_machine = TestClient(main.app, base_url=SERVER_URL, client=('127.0.0.1', 50000))
other_machine = TestClient(main.app, base_url=SERVER_URL, client=('203.0.113.9', 50000))

RELAY_ADDRESS = '198.51.100.7'
RELAY_HEADERS = {
    'cf-connecting-ip': RELAY_ADDRESS,
    'x-forwarded-for': RELAY_ADDRESS,
    'x-real-ip': RELAY_ADDRESS,
    'forwarded': f'for={RELAY_ADDRESS}',
}
REMINDER_PAYLOAD = {
    'brain': 'brain',
    'delay_min': 5,
    'mode': 'task',
    'muc_quyen': 'full',
    'text': 'x',
}

for route in main._AUTH_LOCAL_EXACT:
    direct_body = REMINDER_PAYLOAD if route == '/reminders' else {}
    status = same_machine.post(route, json=direct_body).status_code
    check(f'{route}: a direct call from this machine still skips the login', status != 401, status)

    for header, value in RELAY_HEADERS.items():
        status = same_machine.post(
            route, json=REMINDER_PAYLOAD, headers={header: value}
        ).status_code
        check(
            f'{route}: 127.0.0.1 with {header} (tunnel / proxy) needs the login',
            status == 401,
            status,
        )

    status = other_machine.post(route, json=REMINDER_PAYLOAD).status_code
    check(f'{route}: another address needs the login', status == 401, status)


def function_body(source, name):
    """Text of a top-level function in `source`, or '' when it is not defined."""
    marker = f'def {name}'
    if marker not in source:
        return ''
    return source.split(marker, 1)[1].split('\ndef ', 1)[0]


main_source = open(os.path.join(SERVER, 'main.py'), encoding='utf-8').read()
# Since the 2026-11-05 audit _auth_guard goes through _local_tool_call, which adds the loopback
# Host and no-browser-metadata checks against DNS rebinding (test_va_bao_mat_2026_11_05.py).
# That helper still has to start from _direct_local_request.
local_call_body = function_body(main_source, '_local_tool_call')
check(
    '_auth_guard asks _local_tool_call, built on _direct_local_request, not the bare client address',
    'if path in _AUTH_LOCAL_EXACT and _local_tool_call(request):' in main_source
    and 'if not (_direct_local_request(request) and _loopback_host_header(request)):' in local_call_body
    and 'path in _AUTH_LOCAL_EXACT and client_host in ("127.0.0.1", "::1")' not in main_source,
)
check(
    'the forwarding headers include the Cloudflare one',
    'cf-connecting-ip' in main._FORWARD_HEADERS,
)

print()
if failures:
    print(f'FAIL {len(failures)} test')
    sys.exit(1)
print('TẤT CẢ PASS')
