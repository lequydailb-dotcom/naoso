"""Local-only login exemptions refuse requests that arrive through
a tunnel or proxy (security).

    python tests/python/test_local_exempt_tunnel.py

/reminders, /reminders/cancel, /reminders/update and
/telegram/send-file skip the login so the engines and the
naota_schedule plugin can call them from this machine. The check
used to look at the client address only, but the built-in
Cloudflare Tunnel, Tailscale serve and a reverse proxy on a VPS
all connect from 127.0.0.1: anyone with the tunnel URL could
create a task or script reminder at the full permission level
without logging in. Found in review. No network."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-tunnel-')

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

_fails = []


def verify(label, predicate, additional=''):
    print(
        ('ok   ' if predicate else 'FAIL ')
        + label
        + ('' if predicate or not additional else '  ' + str(additional))
    )
    if not predicate:
        _fails.append(label)


main.cfgmod.gate_active = lambda: True  # a password is set (the tunnel only runs with one)
main.cfgmod.auth_enabled = lambda: True

local = TestClient(main.app, base_url='http://127.0.0.1:7777', client=('127.0.0.1', 50000))
remote = TestClient(main.app, base_url='http://127.0.0.1:7777', client=('203.0.113.9', 50000))
HOPS = {
    'cf-connecting-ip': '198.51.100.7',
    'x-forwarded-for': '198.51.100.7',
    'x-real-ip': '198.51.100.7',
    'forwarded': 'for=198.51.100.7',
}
BODY = {'text': 'x', 'delay_min': 5, 'mode': 'task', 'muc_quyen': 'full', 'brain': 'brain'}

for location in main._AUTH_LOCAL_EXACT:
    r = local.post(location, json=BODY if location == '/reminders' else {})
    verify(
        f'{location}: a direct call from this machine still skips the login',
        r.status_code != 401,
        r.status_code,
    )
    for h, v in HOPS.items():
        r = local.post(location, json=BODY, headers={h: v})
        verify(
            f'{location}: 127.0.0.1 with {h} (tunnel / proxy) needs the login',
            r.status_code == 401,
            r.status_code,
        )
    r = remote.post(location, json=BODY)
    verify(f'{location}: another address needs the login', r.status_code == 401, r.status_code)

src = open(os.path.join(SERVER, 'main.py'), encoding='utf-8').read()
# 2026-11-05 audit: _auth_guard now asks _local_tool_call (adds
# the loopback Host and no-browser-metadata checks against DNS
# rebinding, see test_va_bao_mat_2026_11_05.py), which must
# still start from _direct_local_request.
_tool_call_src = (
    src.split('def _local_tool_call', 1)[1].split('\ndef ', 1)[0]
    if 'def _local_tool_call' in src
    else ''
)
verify(
    '_auth_guard asks _local_tool_call, built on _direct_local_request, not the bare client address',
    'if path in _AUTH_LOCAL_EXACT and _local_tool_call(request):' in src
    and 'if not (_direct_local_request(request) and _loopback_host_header(request)):' in _tool_call_src
    and 'path in _AUTH_LOCAL_EXACT and client_host in ("127.0.0.1", "::1")' not in src,
)
verify(
    'the forwarding headers include the Cloudflare one', 'cf-connecting-ip' in main._FORWARD_HEADERS
)

print()
if _fails:
    print(f'FAIL {len(_fails)} test')
    sys.exit(1)
print('TẤT CẢ PASS')
