"""The Open button in hPanel, and the free Hostinger hostname Naota can offer.

    python tests/run.py hostinger_nut_open      (offline: reverse DNS and the public IP are faked)

The bug: right after a Hostinger install, Open went to localhost rather than the VPS link or IP.
hPanel builds that button from the concrete Host(...) rule in the Traefik labels, and the compose
file wrote Host(`localhost`) there whenever DOMAIN_NAME was blank.

What is covered:
  1. a blank DOMAIN_NAME leaves no Host rule and an empty traefik.enable, so Open falls back to the
     published port (http://<ip>:7777); a filled DOMAIN_NAME renders the labels as before;
  2. Settings suggests the free srv<id>.hstgr.cloud name found by reverse DNS, and only for names
     under .hstgr.cloud;
  3. the names the gateway serves and how its status file is read;
  4. /domain/auto hands out a link only when it answers as this very Naota;
  5. the page script that performs the move.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-open-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import yaml  # noqa: E402

failed_names = []


def check(label, passed, detail=''):
    shown = ''
    if detail and not passed:
        shown = '  [' + str(detail) + ']'
    print(('ok   ' if passed else 'FAIL ') + label + shown)
    if not passed:
        failed_names.append(label)


def read_repo(rel_path):
    return (ROOT / rel_path).read_text(encoding='utf-8')


# Part 1: render the labels the way compose expands the ${VAR}, ${VAR:-x} and ${VAR:+x} forms.
COMPOSE_VAR = re.compile(r'\$\{([A-Z_]+)(?:(:[+-])([^}]*))?\}')


def expand(text, env):
    def substitute(match):
        value = env.get(match.group(1), '')
        operator = match.group(2)
        fallback = match.group(3) or ''
        if operator == ':+':
            return fallback if value else ''
        if operator == ':-':
            return value or fallback
        return value

    return COMPOSE_VAR.sub(substitute, text)


compose = yaml.safe_load(read_repo('docker-compose.hostinger.yml'))
naota_labels = compose['services']['naota']['labels']


def render_labels(env):
    rendered = {}
    for raw in naota_labels:
        key, _, value = expand(raw, env).partition('=')
        rendered[key] = value
    return rendered


blank = render_labels({})
check(
    'blank DOMAIN_NAME: the labels never mention localhost',
    not any('localhost' in value for value in blank.values()),
    blank,
)
check(
    'blank DOMAIN_NAME: the router rule is empty, so Open has no Host to follow',
    blank.get('traefik.http.routers.naota.rule') == '',
    blank,
)
check(
    'blank DOMAIN_NAME: traefik.enable is empty and Traefik leaves the container alone',
    blank.get('traefik.enable') == '',
    blank,
)
named = render_labels({'DOMAIN_NAME': 'naota.srv1.hstgr.cloud'})
check(
    'DOMAIN_NAME filled: the Host rule names exactly that domain',
    named.get('traefik.http.routers.naota.rule') == 'Host(`naota.srv1.hstgr.cloud`)'
    and named.get('traefik.enable') == 'true',
    named,
)
second = render_labels({'DOMAIN_NAME': 'b.srv1.hstgr.cloud', 'NAOTA_NAME': 'naota-b'})
check(
    'a second instance gets a router of its own',
    second.get('traefik.http.routers.naota-b.rule') == 'Host(`b.srv1.hstgr.cloud`)',
    second,
)
check(
    'the other Traefik labels did not change',
    named.get('traefik.http.routers.naota.entrypoints') == 'websecure'
    and named.get('traefik.http.services.naota.loadbalancer.server.port') == '7777',
)

# Part 2: the free hostname offered in Settings.
from routes import domain as dom  # noqa: E402

suggest = dom.hostinger_suggestion
check(
    'a .hstgr.cloud reverse name turns into naota.<name>',
    suggest('1.2.3.4', lambda ip: 'srv1234567.hstgr.cloud.') == 'naota.srv1234567.hstgr.cloud',
)
check(
    'a reverse name from any other provider yields nothing',
    suggest('1.2.3.4', lambda ip: 'static.vnpt.vn') == '',
)
check(
    'a missing IP or a lookup that raises yields nothing',
    suggest('', lambda ip: 'x') == '' and suggest('1.2.3.4', lambda ip: 1 / 0) == '',
)
os.environ['NAOTA_NAME'] = 'naota-shop'
check(
    'a second instance is offered its own sub-name',
    suggest('1.2.3.4', lambda ip: 'srv1.hstgr.cloud') == 'naota-shop.srv1.hstgr.cloud',
)
os.environ.pop('NAOTA_NAME')

domain_src = read_repo('server/routes/domain.py')
check(
    '/domain/status includes suggested_domain only until a domain is saved',
    "'suggested_domain': suggested" in domain_src
    and "if not custom and route_domain in ('', 'localhost'):" in domain_src,
)
branding_js = read_repo('dashboard/branding.js')
check(
    'Settings queries the server even when no domain is saved',
    "if (!savedDomain) renderDomainStatus({ domain: '' });\n\t\t\trefreshDomain();" in branding_js,
)
check(
    'Settings prints a DOMAIN_NAME line that can be copied',
    'info.suggested_domain' in branding_js and "'DOMAIN_NAME=' + suggested" in branding_js,
)
check(
    'Settings shows the live VPS link, or says the certificate is on its way',
    'info.auto_url' in branding_js
    and "gateway.state === 'serving'" in branding_js
    and 'brand.gw_wait_desc' in branding_js,
)
check(
    '/domain/status includes gateway and auto_url',
    "'gateway': gateway," in domain_src and "'auto_url': auto_url," in domain_src,
)

# Part 3: which names the gateway serves, and reading the status file it writes.
VPS_NAMES = ['naota.srv1.hstgr.cloud', 'srv1.hstgr.cloud']
names_for = dom.hostinger_names
check(
    'the default instance serves naota.<vps> and then <vps>',
    names_for('srv1.hstgr.cloud', 'naota') == VPS_NAMES,
)
check(
    'a second instance serves its sub-name alone',
    names_for('srv1.hstgr.cloud', 'naota-b') == ['naota-b.srv1.hstgr.cloud'],
)
check('without a VPS name there is nothing to serve', names_for('', 'naota') == [])

status_file = Path(tempfile.mkdtemp()) / 'gateway.txt'
status_path = str(status_file)
read_status = dom.read_gateway_status
status_file.write_text('state=serving\nnames=naota.srv1.hstgr.cloud srv1.hstgr.cloud\n')
check(
    'a serving status file is parsed',
    read_status(status_path) == {'state': 'serving', 'names': VPS_NAMES},
    read_status(status_path),
)
status_file.write_text('state=weird\n')
check('a state it does not know is dropped', read_status(status_path) == {})
check(
    'no status file, as with an older compose, gives an empty result',
    read_status(status_path + '.none') == {},
)
status_file.write_text('state=serving\nnames=ok.srv1.hstgr.cloud bad;name\n')
check(
    'malformed names are filtered out',
    read_status(status_path)['names'] == ['ok.srv1.hstgr.cloud'],
)

candidates = dom.auto_candidates
check(
    'a serving gateway: its names exactly, in their order',
    candidates('1.2.3.4', {'state': 'serving', 'names': VPS_NAMES}) == VPS_NAMES,
)
check(
    'Traefik holds the ports and DOMAIN_NAME is blank: nothing to probe',
    candidates('1.2.3.4', {'state': 'busy', 'names': []}) == [],
)
real_hostinger_base = dom._hostinger_base
dom._hostinger_base = lambda ip, *a: 'srv1.hstgr.cloud' if ip == '1.2.3.4' else ''
check(
    'without a gateway status the reverse-DNS names are used',
    candidates('1.2.3.4', {}) == VPS_NAMES,
)
os.environ['DOMAIN_NAME'] = 'shop.example.com'
check(
    'a filled DOMAIN_NAME is the only candidate',
    candidates('1.2.3.4', {'state': 'serving', 'names': ['x.srv1.hstgr.cloud']})
    == ['shop.example.com'],
)
os.environ.pop('DOMAIN_NAME')
dom._hostinger_base = real_hostinger_base

# Part 4: /domain/auto offers a link only when it answers as THIS Naota, and only on Hostinger.
import asyncio  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

client = TestClient(main.app, base_url='http://127.0.0.1:7777')


def fresh_auto():
    """Forget the cached answer, then ask /domain/auto again."""
    dom._AUTO.update(url='', ts=0.0)
    return client.get('/domain/auto').json()


whoami = client.get('/domain/whoami')
check(
    '/domain/whoami needs no login and returns the id of this process',
    whoami.status_code == 200 and whoami.json().get('id') == dom._WHOAMI,
)
check(
    'the auth middleware treats both paths as public',
    '"/domain/auto", "/domain/whoami"' in read_repo('server/main.py'),
)
os.environ.pop('NAOTA_DEPLOY_TARGET', None)
check('outside a Hostinger stack there is no link', fresh_auto() == {'url': ''})

os.environ['NAOTA_DEPLOY_TARGET'] = 'hostinger'
probed = []
# What the fake probe says: False or True for every URL, or the one URL that answers.
probe_answer = {'v': False}
dom._detect_public_ip = lambda: '1.2.3.4'
dom.read_gateway_status = lambda *a: {'state': 'serving', 'names': list(VPS_NAMES)}


async def fake_answers_as_me(url):
    probed.append(url)
    answer = probe_answer['v']
    if isinstance(answer, bool):
        return answer
    return url == answer


dom._answers_as_me = fake_answers_as_me
check(
    'no link answers as this Naota: stay put, after trying both names',
    fresh_auto() == {'url': ''}
    and probed == ['https://naota.srv1.hstgr.cloud', 'https://srv1.hstgr.cloud'],
    probed,
)
probe_answer['v'] = True
check(
    'a miss stays cached for a while, so not every page load probes',
    client.get('/domain/auto').json() == {'url': ''} and len(probed) == 2,
)
check(
    'a verified link tells the page to move there',
    fresh_auto() == {'url': 'https://naota.srv1.hstgr.cloud'},
)
probe_answer['v'] = 'https://srv1.hstgr.cloud'
check(
    'when only the bare VPS name has a certificate (no wildcard DNS), that name is used',
    fresh_auto() == {'url': 'https://srv1.hstgr.cloud'},
)
probe_answer['v'] = True
os.environ['DOMAIN_NAME'] = 'shop.example.com'
check(
    'a filled DOMAIN_NAME is the link that gets probed',
    fresh_auto() == {'url': 'https://shop.example.com'}
    and probed[-1] == 'https://shop.example.com',
)
os.environ.pop('DOMAIN_NAME')
os.environ.pop('NAOTA_DEPLOY_TARGET')

# Part 5: the browser side.
auto_js = read_repo('dashboard/auto-domain.js')
index_html = read_repo('dashboard/index.html')
check(
    'index.html pulls in auto-domain.js ahead of app.js',
    0 < index_html.find('/static/auto-domain.js') < index_html.find('/static/app.js'),
)
check(
    'auto-domain.js leaves only a bare http IP, only for https, and ?stay=1 turns it off',
    "location.protocol === 'http:'" in auto_js
    and '^https:\\/\\/[a-z0-9.-]+$' in auto_js
    and 'stay=1' in auto_js
    and 'location.replace(' in auto_js,
)

DASH_FREE_FILES = (
    'docker-compose.hostinger.yml',
    'tests/python/test_hostinger_nut_open.py',
    'dashboard/auto-domain.js',
    'server/routes/domain.py',
)
for rel_path in DASH_FREE_FILES:
    body = read_repo(rel_path)
    check('no em or en dash in ' + rel_path, chr(0x2014) not in body and chr(0x2013) not in body)

if failed_names:
    print(f'\n{len(failed_names)} FAIL')
    sys.exit(1)
print('\nPASS')
