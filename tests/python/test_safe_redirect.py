"""A key sent through urllib never follows a redirect to another server.

    python tests/run.py safe_redirect

Plain `urllib.request.urlopen` copies `Authorization` onto the redirected request, wherever it
points. `safe_redirect.open_credentialed` keeps headers on the same origin (and a same-host
http -> https upgrade) and strips everything but Accept/User-Agent elsewhere. Two local HTTP
servers stand in for the gateway and a foreign host; no outside network is used.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import http.server
import sys
import threading
import urllib.request

import safe_redirect  # noqa: E402

_fails = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


SEEN = {}


def _server(name, redirect_to=None):
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            SEEN[name] = {k.lower(): v for k, v in self.headers.items()}
            if redirect_to and self.path == '/start':
                self.send_response(302)
                self.send_header('Location', redirect_to() + '/landed')
                self.end_headers()
                return
            body = b'{}'
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


foreign = _server('foreign')
foreign_url = f'http://localhost:{foreign.server_port}'  # another host name: another origin
gateway = _server('gateway', redirect_to=lambda: foreign_url)
gateway_url = f'http://127.0.0.1:{gateway.server_port}'
same = _server('same', redirect_to=lambda: f'http://127.0.0.1:{same.server_port}')
same_url = f'http://127.0.0.1:{same.server_port}'


def _req(url):
    return urllib.request.Request(
        url + '/start',
        headers={
            'Authorization': 'Bearer SECRET-KEY',
            'X-Api-Key': 'SECRET-2',
            'Accept': 'application/json',
            'User-Agent': 'naota',
        },
    )


# ---- the bug: stdlib urlopen re-sends the key to the other server ----
SEEN.clear()
with urllib.request.urlopen(_req(gateway_url), timeout=5) as r:
    r.read()
check(
    'plain urlopen leaks the key (shows why this module exists)',
    SEEN.get('foreign', {}).get('authorization') == 'Bearer SECRET-KEY',
)

# ---- the fix ----
SEEN.clear()
with safe_redirect.open_credentialed(_req(gateway_url), timeout=5) as r:
    check('cross-origin redirect still followed', r.status == 200)
check(
    'first hop carries the key', SEEN.get('gateway', {}).get('authorization') == 'Bearer SECRET-KEY'
)
hdrs = SEEN.get('foreign', {})
check('Authorization dropped on the other server', 'authorization' not in hdrs)
check('custom key header dropped too', 'x-api-key' not in hdrs)
check('Accept kept', hdrs.get('accept') == 'application/json')
check('User-Agent kept', hdrs.get('user-agent') == 'naota')

SEEN.clear()
with safe_redirect.open_credentialed(_req(same_url), timeout=5) as r:
    r.read()
check(
    'same-origin redirect keeps the key',
    SEEN.get('same', {}).get('authorization') == 'Bearer SECRET-KEY',
)

# ---- origin rules ----
o = safe_redirect.same_origin_or_upgrade
check('same origin', o('https://a.example/x', 'https://a.example:443/y'))
check('http -> https same host allowed', o('http://a.example/x', 'https://a.example/y'))
check('https -> http refused', not o('https://a.example/x', 'http://a.example/y'))
check('other host refused', not o('https://a.example/x', 'https://b.example/y'))
check('other port refused', not o('https://a.example/x', 'https://a.example:8443/y'))
check(
    'http upgrade on a custom port refused', not o('http://a.example:8080/x', 'https://a.example/y')
)
check('malformed port refused', not o('https://a.example/x', 'https://a.example:bad/y'))
check('host case and trailing dot ignored', o('https://A.Example./x', 'https://a.example/y'))

for s in (foreign, gateway, same):
    s.shutdown()

if _fails:
    print(f'\n{len(_fails)} FAIL')
    sys.exit(1)
print('\nall ok')
