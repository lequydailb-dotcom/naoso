"""Domain setup names the step that is broken (routes/domain.py _probe_https / _classify_answer).

    python tests/run.py domain_probe      (no network: httpx gets a fake transport)

The bug (Hostinger): the domain was saved and DNS showed green, yet the domain did not open, and
Settings only said "SSL: qua Hostinger" with a hint that DNS might be wrong. Pinned here:

1. what each answer from https://<domain>/tls-check means: this Naota (with a valid or a not yet
   valid certificate), Traefik's "no route" 404, a 502, another Naota, some other site, nothing;
2. for "no route" the reason names the Hostinger fix (DOMAIN_NAME / Host line + Redeploy);
3. a domain that already answers over HTTPS is never reported as "needs Redeploy", even while
   DOMAIN_NAME in the container env still says "localhost" (owners with no Environment box edit
   the Host line in the YAML instead).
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
import config as c  # noqa: E402
import main  # noqa: E402
import routes.domain as dom  # noqa: E402

_failures = []


def expect(name, cond, detail=''):
    suffix = f'  ({detail})' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        _failures.append(name)


caller = TestClient(main.app, client=('127.0.0.1', 50000), base_url='http://localhost:7777')
DOMAIN = 'naota.mien-mau.com'
c.update_settings({'domain': {'custom': DOMAIN}})

# Real answers produced by the app itself, not bodies typed out by hand.
own_answer = caller.get(f'/tls-check?domain={DOMAIN}')
foreign_answer = caller.get('/tls-check?domain=khac.example.com')
expect('this Naota answers 200 for its own domain', own_answer.status_code == 200, own_answer.text)
expect(
    'and 403 for a domain it does not hold',
    foreign_answer.status_code == 403,
    foreign_answer.text,
)
TRAEFIK_404 = '404 page not found\n'  # what Traefik sends when no router matches the Host

# -- 1. The classifier: (label, (status, body, certificate verified), expected code) --
CLASSIFIER_CASES = [
    ('this Naota, valid certificate -> ok', (200, own_answer.text, True), 'ok'),
    (
        'this Naota behind a bad certificate -> cert_pending',
        (200, own_answer.text, False),
        'cert_pending',
    ),
    ('Traefik 404 -> no_route (verified)', (404, TRAEFIK_404, True), 'no_route'),
    (
        'Traefik 404 behind its default certificate -> no_route',
        (404, TRAEFIK_404, False),
        'no_route',
    ),
    ('another Naota (403 JSON) -> other_naota', (403, foreign_answer.text, True), 'other_naota'),
    ('502 from the proxy -> bad_gateway', (502, 'Bad Gateway', True), 'bad_gateway'),
    (
        'some other web page -> other_site',
        (200, '<html>Welcome to nginx</html>', True),
        'other_site',
    ),
    (
        'other page behind a bad certificate -> cert_invalid',
        (200, '<html>parked</html>', False),
        'cert_invalid',
    ),
    (
        "an app 404 page is not Traefik's -> other_site",
        (404, '<html>Not found</html>', True),
        'other_site',
    ),
]
for label, answer, wanted in CLASSIFIER_CASES:
    classified = dom._classify_answer(*answer)
    expect(label, classified == wanted, classified)
expect(
    'every code has a reason',
    all(
        dom._probe_reason(code, True) and dom._probe_reason(code, False) for code in dom.PROBE_CODES
    ),
)
no_route_reason = dom._probe_reason('no_route', True)
expect(
    'no_route on Hostinger names DOMAIN_NAME, the Host line and Redeploy',
    'DOMAIN_NAME' in no_route_reason
    and 'Host' in no_route_reason
    and 'Redeploy' in no_route_reason,
    no_route_reason,
)

# -- 2. The probe itself over a fake network --
real_async_client = httpx.AsyncClient


def fake_network(verified_answer, unverified_answer=None, requested=None):
    """Swap httpx.AsyncClient for one with a mock transport.

    Clients created with certificate checks get `verified_answer`, verify=False ones get
    `unverified_answer`. An answer is (status, body) or an exception to raise.
    """

    def make_client(*args, **kw):
        answer = unverified_answer if kw.get('verify', True) is False else verified_answer

        def respond(request):
            if requested is not None:
                requested.append(str(request.url))
            if isinstance(answer, Exception):
                raise answer
            status, body = answer
            return httpx.Response(status, text=body)

        kw.pop('verify', None)
        return real_async_client(*args, transport=httpx.MockTransport(respond), **kw)

    httpx.AsyncClient = make_client


def probe(hostinger=True):
    """Run _probe_https once, then put the real client back."""
    try:
        return asyncio.run(dom._probe_https(DOMAIN, hostinger=hostinger))
    finally:
        httpx.AsyncClient = real_async_client


bad_certificate = httpx.ConnectError(
    '[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed certificate'
)
requested_urls = []
fake_network((200, own_answer.text), requested=requested_urls)
active, reason, code = probe()
expect('working domain -> active, ok', active and code == 'ok', (active, code))
expect(
    'the probe asks /tls-check for this domain',
    requested_urls and requested_urls[0] == f'https://{DOMAIN}/tls-check?domain={DOMAIN}',
    requested_urls,
)

# (label, verified answer, unverified answer, expected code); none of these is active.
INACTIVE_CASES = (
    (
        "Traefik default cert + 404 behind it -> no_route (the customer's case)",
        bad_certificate,
        (404, TRAEFIK_404),
        'no_route',
    ),
    (
        'bad certificate but Naota behind it -> cert_pending',
        bad_certificate,
        (200, own_answer.text),
        'cert_pending',
    ),
    (
        'certificate refused even unverified -> cert_invalid',
        bad_certificate,
        bad_certificate,
        'cert_invalid',
    ),
)
for label, verified, unverified, wanted in INACTIVE_CASES:
    fake_network(verified, unverified)
    active, reason, code = probe()
    expect(label, not active and code == wanted, code)

fake_network(httpx.ConnectError('[Errno 111] Connection refused'))
active, reason, code = probe(hostinger=False)
expect(
    'nothing on 443 -> unreachable, Caddy wording off Hostinger',
    code == 'unreachable' and 'Caddy' in reason,
    reason,
)

# -- 3. /domain/status on Hostinger --
os.environ['NAOTA_DEPLOY_TARGET'] = 'hostinger'
os.environ['DOMAIN_NAME'] = 'localhost'
real_probe = dom._probe_https


async def probe_result(code):
    return code == 'ok', dom._probe_reason(code, True), code


def probe_answers(code):
    dom._probe_https = lambda d, hostinger=False: probe_result(code)


def domain_status():
    return caller.get('/domain/status').json()


probe_answers('ok')
status = domain_status()
expect(
    "Host line edited in YAML, DOMAIN_NAME still localhost, HTTPS works -> no 'needs Redeploy'",
    status['ssl_active'] is True
    and status['requires_redeploy'] is False
    and status['ssl_code'] == 'ok',
    status,
)

probe_answers('no_route')
status = domain_status()
expect(
    'no route and DOMAIN_NAME differs -> needs Redeploy, code no_route',
    status['requires_redeploy'] is True
    and status['ssl_code'] == 'no_route'
    and status['ssl_active'] is False,
    status,
)

os.environ['DOMAIN_NAME'] = DOMAIN
status = domain_status()
expect(
    'DOMAIN_NAME already right but Traefik still has no route -> reason explains the Host line',
    status['requires_redeploy'] is False
    and status['ssl_code'] == 'no_route'
    and 'Host' in status['ssl_reason'],
    status,
)

dom._probe_https = real_probe

if _failures:
    print(f'\n{len(_failures)} FAIL')
    sys.exit(1)
print('\nOK - test_domain_probe: all pass')
