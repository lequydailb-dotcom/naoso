"""Domain setup tells which step is broken: routes/domain.py _probe_https / _classify_answer.

Run with: python tests/run.py domain_probe      (offline: httpx gets a fake transport)

The bug, seen on Hostinger: the domain was saved and DNS showed green, yet the domain did not
open, and Settings only said "SSL: qua Hostinger" with a hint that DNS might be wrong. Pinned here:

1. what each answer from https://<domain>/tls-check means: this Naota (certificate valid or not
   valid yet), Traefik's "no route" 404, a 502, another Naota, another site, no answer at all;
2. for "no route" the reason names the Hostinger fix (DOMAIN_NAME / Host line + Redeploy);
3. a domain that already answers over HTTPS is never reported as "needs Redeploy", even while
   DOMAIN_NAME in the container env still reads "localhost" (owners with no Environment box edit
   the Host line straight in the YAML).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-domain-probe-test-')
os.environ['NAOTA_REQUIRE_LOGIN'] = '0'
os.environ.pop('NAOTA_ADMIN_PASSWORD', None)

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import config  # noqa: E402
import main  # noqa: E402
import routes.domain as domain_routes  # noqa: E402

failed_checks = []


def check(label, passed, detail=''):
    note = f'  ({detail})' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failed_checks.append(label)


client = TestClient(main.app, client=('127.0.0.1', 50000), base_url='http://localhost:7777')
DOMAIN = 'naota.mien-mau.com'
config.update_settings({'domain': {'custom': DOMAIN}})

# Real answers, produced by the app itself rather than typed in by hand.
own_answer = client.get(f'/tls-check?domain={DOMAIN}')
foreign_answer = client.get('/tls-check?domain=khac.example.com')
check('this Naota answers 200 for its own domain', own_answer.status_code == 200, own_answer.text)
check(
    'and 403 for a domain it does not hold', foreign_answer.status_code == 403, foreign_answer.text
)
TRAEFIK_NOT_FOUND = '404 page not found\n'  # what Traefik returns when no router matches the Host

# Part 1: the classifier.
CLASSIFIER_CASES = [
    ('this Naota with a valid certificate -> ok', (200, own_answer.text, True), 'ok'),
    (
        'this Naota behind a bad certificate -> cert_pending',
        (200, own_answer.text, False),
        'cert_pending',
    ),
    ('Traefik 404 -> no_route (verified)', (404, TRAEFIK_NOT_FOUND, True), 'no_route'),
    (
        'Traefik 404 behind its default certificate -> no_route',
        (404, TRAEFIK_NOT_FOUND, False),
        'no_route',
    ),
    ('another Naota (403 JSON) -> other_naota', (403, foreign_answer.text, True), 'other_naota'),
    ('a 502 from the proxy -> bad_gateway', (502, 'Bad Gateway', True), 'bad_gateway'),
    (
        'some other web page -> other_site',
        (200, '<html>Welcome to nginx</html>', True),
        'other_site',
    ),
    (
        'another page behind a bad certificate -> cert_invalid',
        (200, '<html>parked</html>', False),
        'cert_invalid',
    ),
    (
        "an app's own 404 page is not Traefik's -> other_site",
        (404, '<html>Not found</html>', True),
        'other_site',
    ),
]
for label, answer, expected in CLASSIFIER_CASES:
    verdict = domain_routes._classify_answer(*answer)
    check(label, verdict == expected, verdict)
check(
    'every code comes with a reason',
    all(
        domain_routes._probe_reason(code, True) and domain_routes._probe_reason(code, False)
        for code in domain_routes.PROBE_CODES
    ),
)
no_route_reason = domain_routes._probe_reason('no_route', True)
check(
    'no_route on Hostinger names DOMAIN_NAME, the Host line and Redeploy',
    'DOMAIN_NAME' in no_route_reason
    and 'Host' in no_route_reason
    and 'Redeploy' in no_route_reason,
    no_route_reason,
)

# Part 2: the probe itself, over a fake network.
RealAsyncClient = httpx.AsyncClient


def serve(verified, unverified=None, urls=None):
    """Swap httpx.AsyncClient: verified requests get `verified`, verify=False ones `unverified`.
    Each answer is (status, body) or an exception to raise."""

    def make_client(*args, **kwargs):
        answer = unverified if kwargs.get('verify', True) is False else verified

        def respond(request):
            if urls is not None:
                urls.append(str(request.url))
            if isinstance(answer, Exception):
                raise answer
            status, body = answer
            return httpx.Response(status, text=body)

        kwargs.pop('verify', None)
        return RealAsyncClient(*args, transport=httpx.MockTransport(respond), **kwargs)

    httpx.AsyncClient = make_client


def run_probe(hostinger=True):
    try:
        return asyncio.run(domain_routes._probe_https(DOMAIN, hostinger=hostinger))
    finally:
        httpx.AsyncClient = RealAsyncClient


certificate_error = httpx.ConnectError(
    '[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed certificate'
)
requested = []
serve((200, own_answer.text), urls=requested)
active, reason, code = run_probe()
check('a working domain -> active, ok', active and code == 'ok', (active, code))
check(
    'the probe asks /tls-check about this domain',
    requested and requested[0] == f'https://{DOMAIN}/tls-check?domain={DOMAIN}',
    requested,
)

serve(certificate_error, (404, TRAEFIK_NOT_FOUND))
active, reason, code = run_probe()
check(
    "Traefik's default certificate with a 404 behind it -> no_route (the customer's case)",
    not active and code == 'no_route',
    code,
)

serve(certificate_error, (200, own_answer.text))
active, reason, code = run_probe()
check(
    'bad certificate with Naota behind it -> cert_pending',
    not active and code == 'cert_pending',
    code,
)

serve(certificate_error, certificate_error)
active, reason, code = run_probe()
check(
    'certificate refused even unverified -> cert_invalid',
    not active and code == 'cert_invalid',
    code,
)

serve(httpx.ConnectError('[Errno 111] Connection refused'))
active, reason, code = run_probe(hostinger=False)
check(
    'nothing on port 443 -> unreachable, worded for Caddy off Hostinger',
    code == 'unreachable' and 'Caddy' in reason,
    reason,
)

# Part 3: /domain/status on Hostinger.
os.environ['NAOTA_DEPLOY_TARGET'] = 'hostinger'
os.environ['DOMAIN_NAME'] = 'localhost'
real_probe = domain_routes._probe_https


def probe_reports(code):
    async def fixed_probe(domain, hostinger=False):
        return code == 'ok', domain_routes._probe_reason(code, True), code

    domain_routes._probe_https = fixed_probe


def domain_status():
    return client.get('/domain/status').json()


probe_reports('ok')
status = domain_status()
check(
    "Host line edited in the YAML, DOMAIN_NAME still localhost, HTTPS works -> no 'needs Redeploy'",
    status['ssl_active'] is True
    and status['requires_redeploy'] is False
    and status['ssl_code'] == 'ok',
    status,
)

probe_reports('no_route')
status = domain_status()
check(
    'no route and a different DOMAIN_NAME -> needs Redeploy, code no_route',
    status['requires_redeploy'] is True
    and status['ssl_code'] == 'no_route'
    and status['ssl_active'] is False,
    status,
)

os.environ['DOMAIN_NAME'] = DOMAIN
status = domain_status()
check(
    'DOMAIN_NAME already right but Traefik still has no route -> the reason explains the Host line',
    status['requires_redeploy'] is False
    and status['ssl_code'] == 'no_route'
    and 'Host' in status['ssl_reason'],
    status,
)

domain_routes._probe_https = real_probe

if failed_checks:
    print(f'\n{len(failed_checks)} FAIL')
    sys.exit(1)
print('\nOK - test_domain_probe: all pass')
