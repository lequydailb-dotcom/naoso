"""Actions of the webhook platform (M3): HTTP forwarding, Apps Script with a receipt, plugin
handlers, independent branches with stable delivery ids, and retrying only the branch that failed.

Run it with `python tests/run.py webhook_actions_m3`. There is no network: every HTTP call goes to
an httpx.MockTransport, every plugin is a fake, and every model runner raises when called.

The checks establish:
  1. actions are validated on save (https only, the Apps Script address shape, no cookie, host or
     idempotency headers, no header injection, a single AI action at most), and header values
     never leave the server (the view masks them);
  2. HTTP outcomes are classified without guessing: 2xx completed, 202 accepted; 429, 503 and
     not-sent are retried with the SAME delivery id; a timeout or a 5xx after sending is unknown
     (re-sent only when the action says the receiver dedups); 4xx failed; redirects are not
     followed; private and metadata addresses are refused;
  3. Apps Script: one POST, then the 302 is read with a GET on Google's echo host and its JSON is
     the receipt; a sign-in page, a refusal or the receipt of another delivery is no success; the
     POST is never repeated;
  4. plugin handlers answer completed or accepted, get a stable delivery id, are only found for
     the hook's brain, are held to their min_mode against the hook's CURRENT level, and a hung
     plugin is unknown and not retried;
  5. branches are independent: one failing does not stop the rest; a retry (automatic or by the
     owner) runs only the branches that are not done; a crash in the middle of a branch leaves it
     unknown and nothing is re-run by itself;
  6. an action removed after the event arrived does not run; a lower level applies to waiting
     events;
  7. a hook with no AI action never calls a model, incident triage included.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

STATE = Path(tempfile.mkdtemp(prefix='naota-wh-m3-'))
os.environ['NAOTA_STATE_DIR'] = str(STATE)
os.environ['NAOTA_NO_REAL_JUDGE_ENGINE'] = '1'
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import httpx  # noqa: E402
import webhook_actions as wa  # noqa: E402
import webhook_store as ws  # noqa: E402
import webhook_triggers as wt  # noqa: E402

failures = []
JSON = 'application/json'
MASK = '••••'
API_KEY = 'sk-SECRET'
CRM_HOST = 'crm.example'
CRM_URL = 'https://crm.example/h'
SCRIPT_URL = 'https://script.google.com/macros/s/AKfycbx_TEST_DEPLOYMENT_123/exec'
ECHO_URL = 'https://script.googleusercontent.com/macros/echo?user_content_key=abc&lib=x'


def check(name, cond, them=''):
    if cond:
        print('ok   ' + name)
        return
    print('FAIL ' + name + (f'  [{them}]' if them else ''))
    failures.append(name)


def public_dns(host):
    """Fake DNS: every name is public."""
    return ['93.184.216.34']


def refused(actions):
    try:
        wa.validate(actions)
    except wa.ActionError as exc:
        return str(exc) or 'refused'
    return ''


def http_action(action_id='crm', url=CRM_URL, **extra):
    return {'id': action_id, 'kind': 'http', 'url': url, **extra}


def statuses(event):
    return {b['action_id']: b['status'] for b in event['branches']}


def branch(event, action_id):
    return [b for b in event['branches'] if b['action_id'] == action_id][0]


def validation():
    normalised = wa.validate([http_action('crm', 'https://x.vn/h')])[0]
    check(
        'a valid list comes back normalised',
        normalised
        == {
            'id': 'crm',
            'kind': 'http',
            'url': 'https://x.vn/h',
            'body': 'fields',
            'headers': {},
            'timeout_s': 15.0,
            'retry': 'never',
            'retry_safety': 'manual_on_ambiguous',
            'allow_private': False,
            'delivery_ref': 'header',
        },
    )
    spec_format = wa.validate(
        [
            {
                'id': 'to_apps_script',
                'type': 'http_forward',
                'url': SCRIPT_URL,
                'body_mode': 'raw',
                'redirect_profile': 'google_apps_script',
                'retry_safety': 'manual_on_ambiguous',
                'depends_on': [],
            },
            {
                'id': 'to_poscake_zalo',
                'type': 'plugin',
                'plugin': 'poscake-zalo',
                'handler': 'order_received',
                'depends_on': [],
            },
        ]
    )
    script, plugin = spec_format
    check(
        "the spec's own action format (§9) is understood: type, body_mode, redirect_profile,"
        ' retry_safety',
        script['kind'] == 'apps_script'
        and script['body'] == 'raw'
        and script['retry'] == 'never'
        and plugin['kind'] == 'plugin',
    )
    check('plain http is refused', 'https' in refused([http_action('a', 'http://x.vn')]))
    check(
        'credentials inside the address are refused',
        'bad address' in refused([http_action('a', 'https://u:p@x.vn')]),
    )
    evil_script = {'id': 'a', 'kind': 'apps_script', 'url': 'https://evil.com/macros/s/x/exec'}
    check(
        'Apps Script has to be a /exec web app',
        '/exec' in refused([evil_script])
        and not refused([{'id': 'a', 'kind': 'apps_script', 'url': SCRIPT_URL}]),
    )
    for header in ('Cookie', 'Host', 'Idempotency-Key', 'X-Naota-Delivery', 'Content-Length'):
        msg = refused([http_action('a', 'https://x.vn', headers={header: 'v'})])
        check(f'the owner may not set header {header}', 'not allowed' in msg)
    injected = http_action('a', 'https://x.vn', headers={'X-A': 'v\r\nCookie: s=1'})
    check('header injection is refused', 'one line' in refused([injected]))

    def many(count):
        return [http_action(f'a{i}', 'https://x.vn') for i in range(count)]

    check(
        'duplicate ids, an unknown kind, too many actions and two AI actions are refused',
        'twice' in refused([{'id': 'a', 'kind': 'ai'}, {'id': 'a', 'kind': 'ai'}])
        and 'kind' in refused([{'id': 'a', 'kind': 'shell'}])
        and 'at most' in refused(many(11))
        and not refused(many(10))
        and 'one ai' in refused([{'id': 'a', 'kind': 'ai'}, {'id': 'b', 'kind': 'ai'}]),
    )
    check(
        'a plugin action needs a slug and a handler',
        'needs' in refused([{'id': 'a', 'kind': 'plugin', 'plugin': 'x'}]),
    )

    view = wa.view([http_action('a', 'https://x.vn', headers={'X-Api-Key': API_KEY})])
    check(
        'the view masks header values',
        view[0]['headers'] == {'X-Api-Key': MASK} and API_KEY not in json.dumps(view),
    )
    incoming = [http_action('a', 'https://x.vn', headers={'X-Api-Key': MASK, 'X-New': 'n'})]
    stored = [
        {
            **http_action('a', 'https://x.vn'),
            'allow_private': False,
            'headers': {'X-Api-Key': API_KEY},
        }
    ]
    merged = wa.merge_secrets(wa.validate(incoming), stored)
    check(
        'saving the masked view keeps the stored secret',
        merged[0]['headers'] == {'X-Api-Key': API_KEY, 'X-New': 'n'},
    )
    crm_id = wa.delivery_id('ev_1', 'crm')
    check(
        'delivery id: stable for an (event, action) pair and different across actions',
        crm_id == wa.delivery_id('ev_1', 'crm') != wa.delivery_id('ev_1', 'sheet')
        and crm_id.startswith('dlv_'),
    )


def address_verdict(ip, allow=False):
    return asyncio.run(wa.check_address('https://h.example/x', allow, lambda h: [ip]))


def address_checks():
    blocked = (
        '127.0.0.1',
        '10.0.0.5',
        '192.168.1.2',
        '169.254.169.254',
        '::1',
        '::ffff:127.0.0.1',
        '100.64.1.1',
        '0.0.0.0',
        'fd00::1',
    )
    for ip in blocked:
        verdict = address_verdict(ip)
        check(
            f'address {ip} is refused',
            any(word in verdict for word in ('private', 'metadata')),
            verdict,
        )
    check(
        'a cloud metadata address is refused even when the action allows private addresses',
        'metadata' in address_verdict('169.254.169.254', True)
        and address_verdict('10.0.0.5', True) == '',
    )
    check(
        'a public address is allowed; a private one only when the action says so',
        address_verdict('93.184.216.34') == '' and address_verdict('10.0.0.5', True) == '',
    )
    mixed = asyncio.run(
        wa.check_address('https://h/x', False, lambda h: ['93.184.216.34', '10.0.0.1'])
    )
    check('a name that resolves to ANY private address is refused', 'private' in mixed)


CTX = {
    'event_id': 'ev_1',
    'hook_id': 'wh_1',
    'action_id': 'crm',
    'received_at': 1.0,
    'delivery_id': wa.delivery_id('ev_1', 'crm'),
    'fields': {'order_id': 'A1'},
    'payload': {'x': 1},
    'body': b'{"x":1}',
    'content_type': JSON,
    'brain': '/b',
}


def body_modes():
    body, content_type = wa.build_body({'body': 'fields'}, CTX)
    check(
        'body `fields`: the mapped fields plus _naota carrying the delivery id',
        json.loads(body)
        == {
            'order_id': 'A1',
            '_naota': {
                'delivery_id': CTX['delivery_id'],
                'event_id': 'ev_1',
                'hook_id': 'wh_1',
                'action_id': 'crm',
                'received_at': 1.0,
            },
        }
        and content_type == JSON,
    )
    check(
        'body `raw`: the original body, untouched',
        wa.build_body({'body': 'raw'}, CTX) == (b'{"x":1}', JSON),
    )


requests_seen = []


def recording(answer):
    def record(request):
        requests_seen.append(request)
        return answer(request)

    return httpx.MockTransport(record)


def run_http(answer, **extra):
    action = wa.validate([http_action(**extra)])[0]
    return asyncio.run(wa.run_http(action, CTX, recording(answer), public_dns))


def status_of(code, **extra):
    return run_http(lambda r: httpx.Response(code), **extra).status


def raising(exc):
    def answer(request):
        raise exc

    return answer


def http_outcomes():
    requests_seen.clear()
    outcome = run_http(lambda r: httpx.Response(200, text='ok'), headers={'X-Api-Key': 'k'})
    sent = requests_seen[-1]
    check(
        '200 -> completed, with the receipt kept',
        outcome.status == 'completed' and outcome.receipt['status'] == 200,
    )
    check(
        'the delivery id goes out as Idempotency-Key and X-Naota-Delivery; the owner header is sent;'
        ' no cookie or auth is forwarded',
        sent.headers['idempotency-key'] == CTX['delivery_id'] == sent.headers['x-naota-delivery']
        and sent.headers['x-api-key'] == 'k'
        and 'cookie' not in sent.headers
        and 'authorization' not in sent.headers,
    )
    check('202 -> accepted', status_of(202) == 'accepted')
    outcome = run_http(lambda r: httpx.Response(429, headers={'Retry-After': '40'}))
    check(
        '429 -> retry, honouring Retry-After',
        outcome.status == 'retry' and outcome.retry_after == 40,
    )
    check(
        '503 -> unknown: a 5xx after sending may have acted (spec §7), so no blind resend',
        status_of(503) == 'unknown',
    )
    check(
        '503 at a receiver declared idempotent -> retry_wait',
        status_of(503, retry_safety='idempotent') == 'retry',
    )
    check(
        '401 / 403 -> blocked (the credential needs fixing), never retried in a loop',
        status_of(401) == 'blocked' and status_of(403) == 'blocked',
    )
    requests_seen.clear()
    status_of(200)
    check(
        'the event id travels along as X-Naota-Event-Id',
        requests_seen[-1].headers['x-naota-event-id'] == 'ev_1',
    )
    check('500 -> unknown (it may have been done)', status_of(500) == 'unknown')
    check(
        '500 with retry=safe -> retry (the receiver dedups on the delivery id)',
        status_of(500, retry='safe') == 'retry',
    )
    check('400 -> failed', status_of(400) == 'failed')

    requests_seen.clear()
    outcome = run_http(
        lambda r: httpx.Response(302, headers={'Location': 'http://169.254.169.254/'})
    )
    check(
        '302 after a POST -> unknown (Post/Redirect/Get: it may have been done), redirect not'
        ' followed',
        outcome.status == 'unknown' and len(requests_seen) == 1,
    )
    outcome = run_http(lambda r: httpx.Response(307, headers={'Location': 'https://x/'}))
    check(
        '307 -> unknown (the receiver may have taken the body before redirecting; spec §7), not'
        ' followed',
        outcome.status == 'unknown',
    )
    check(
        'connect error -> retry (nothing was sent)',
        run_http(raising(httpx.ConnectError('refused'))).status == 'retry',
    )
    check(
        'read timeout -> unknown', run_http(raising(httpx.ReadTimeout('slow'))).status == 'unknown'
    )
    check(
        'dropped connection -> unknown',
        run_http(raising(httpx.RemoteProtocolError('eof'))).status == 'unknown',
    )

    requests_seen.clear()
    action = wa.validate([http_action()])[0]
    outcome = asyncio.run(
        wa.run_http(action, CTX, recording(lambda r: httpx.Response(200)), lambda h: ['10.1.2.3'])
    )
    check(
        'an address that resolves to a private IP is refused before any request',
        outcome.status == 'failed' and not requests_seen,
    )
    os.environ['NAOTA_WH_NO_NETWORK'] = '1'
    outcome = asyncio.run(wa.run_http(action, CTX, None, public_dns))
    check(
        'NAOTA_WH_NO_NETWORK: the default transport refuses (tests cannot reach the network)',
        outcome.status == 'retry' and 'not sent' in outcome.detail,
        outcome,
    )


SHEET_DELIVERY = wa.delivery_id('ev_1', 'sheet')


def run_script(receipt_text, echo_status=200, location=ECHO_URL, first_status=302):
    calls = []

    def answer(request):
        calls.append((request.method, str(request.url), request.content, dict(request.headers)))
        if request.url.host != 'script.google.com':
            return httpx.Response(echo_status, text=receipt_text)
        if first_status == 302:
            return httpx.Response(302, headers={'Location': location})
        return httpx.Response(first_status, text=receipt_text)

    script = {'id': 'sheet', 'kind': 'apps_script', 'url': SCRIPT_URL, 'headers': {'X-Secret': 's'}}
    action = wa.validate([script])[0]
    ctx = dict(CTX, action_id='sheet', delivery_id=SHEET_DELIVERY)
    outcome = asyncio.run(wa.run_apps_script(action, ctx, httpx.MockTransport(answer), public_dns))
    return outcome, calls


def receipt(**fields):
    return json.dumps(fields)


def apps_script():
    outcome, calls = run_script(receipt(ok=True, delivery_id=SHEET_DELIVERY, row=12))
    check(
        'Apps Script: one POST, then a GET of the echo page; an ok receipt -> completed',
        outcome.status == 'completed'
        and [c[0] for c in calls] == ['POST', 'GET']
        and calls[1][2] == b''
        and 'x-secret' not in {k.lower() for k in calls[1][3]}
        and outcome.receipt['receipt']['row'] == 12,
        (outcome, calls),
    )
    outcome, _ = run_script(receipt(ok=True, delivery_id=SHEET_DELIVERY, duplicate=True))
    check(
        'Apps Script: a receipt saying this delivery was already handled is completed',
        outcome.status == 'completed',
    )
    outcome, _ = run_script(receipt(ok=False, error='sheet locked'))
    check(
        'Apps Script: ok false -> failed, with its reason',
        outcome.status == 'failed' and 'sheet locked' in outcome.detail,
    )
    outcome, _ = run_script('<html>accounts.google.com sign in</html>', first_status=200)
    check(
        'Apps Script: a sign-in page is no receipt, and the detail says how to fix it',
        outcome.status == 'failed' and 'Anyone' in outcome.detail,
    )
    outcome, _ = run_script('<html>TypeError in doPost</html>')
    check(
        'Apps Script: something other than a receipt AFTER the echo hop is unknown (doPost already'
        ' ran), never a failure the owner would retry into a second row',
        outcome.status == 'unknown' and outcome.maybe_acted is True,
        outcome,
    )
    other = receipt(ok=True, delivery_id='dlv_other')
    outcome, _ = run_script(other, first_status=200)
    check('Apps Script: a receipt naming another delivery is not ours', outcome.status == 'failed')
    outcome, _ = run_script(other)
    check(
        'Apps Script: the same after the echo hop is unknown (the script ran, under an unclear id)',
        outcome.status == 'unknown',
    )
    outcome, calls = run_script('{}', location='https://evil.example/steal')
    check(
        'Apps Script: a redirect to another host -> unknown, not followed',
        outcome.status == 'unknown' and len(calls) == 1,
    )
    outcome, _ = run_script('{}', echo_status=500)
    check(
        'Apps Script: the receipt page failing -> unknown (the script ran)',
        outcome.status == 'unknown',
    )
    outcome, calls = run_script(receipt(ok=True), first_status=200)
    check(
        'Apps Script: a direct 200 carrying a receipt -> completed',
        outcome.status == 'completed' and len(calls) == 1,
    )
    outcome, _ = run_script('', first_status=429)
    check('Apps Script: 429 -> retry', outcome.status == 'retry')


def run_fake_plugin(handler, level='full', min_mode='safe'):
    action = {'id': 'ship', 'kind': 'plugin', 'plugin': 'giao-hang', 'handler': 'new_order'}
    found = {'handler': handler, 'ctx': None, 'min_mode': min_mode}
    return asyncio.run(wa.run_plugin(action, dict(CTX, action_id='ship'), found, level))


async def accepting_handler(data, ctx):
    return {'status': 'accepted', 'ref': 'job-1'}


async def sleeping_handler(data, ctx):
    await asyncio.sleep(5)


def plugin_handlers():
    received = []

    def completing(data, ctx):
        received.append(data)
        return {'status': 'completed', 'ref': 'VD-9'}

    outcome = run_fake_plugin(completing)
    check(
        'a plugin completes with its ref and receives the delivery id, the fields and the level',
        outcome.status == 'completed'
        and outcome.receipt['ref'] == 'VD-9'
        and received[0]['delivery_id'] == CTX['delivery_id']
        and received[0]['fields'] == {'order_id': 'A1'}
        and received[0]['level'] == 'full',
    )
    check(
        'a plugin may answer accepted (it keeps its own scheduling)',
        run_fake_plugin(accepting_handler).status == 'accepted',
    )
    check(
        'a plugin that raises -> unknown (it may have acted part way)',
        run_fake_plugin(lambda d, c: 1 / 0).status == 'unknown',
    )
    check(
        'a plugin answering anything else -> unknown (the contract is broken)',
        run_fake_plugin(lambda d, c: 'done').status == 'unknown',
    )
    spec_states = ('retryable_error', 'permanent_error', 'unknown', 'waiting_approval')
    mapped = [run_fake_plugin(lambda d, c, s=s: {'status': s}).status for s in spec_states]
    check(
        "plugin results map onto the spec's states",
        mapped == ['retry', 'failed', 'unknown', 'waiting'],
    )

    saved_timeout = wa.PLUGIN_TIMEOUT_S
    wa.PLUGIN_TIMEOUT_S = 0.2
    check(
        'a plugin that hangs -> unknown (it may have acted), not retried',
        run_fake_plugin(sleeping_handler).status == 'unknown',
    )
    check(
        'a slow plain-function plugin times out too, without blocking the loop',
        run_fake_plugin(lambda d, c: time.sleep(1)).status == 'unknown',
    )
    wa.PLUGIN_TIMEOUT_S = saved_timeout

    outcome = run_fake_plugin(accepting_handler, level='auto', min_mode='full')
    check(
        'a plugin with min_mode full on a hook at level auto -> blocked (permission)',
        outcome.status == 'blocked' and 'higher level' in outcome.detail,
    )
    missing = {'id': 's', 'kind': 'plugin', 'plugin': 'p', 'handler': 'h'}
    check(
        'a plugin that is not installed or is switched off -> blocked',
        asyncio.run(wa.run_plugin(missing, CTX, None, 'full')).status == 'blocked',
    )


def write_plugin(folder, manifest, code):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'plugin.yaml').write_text(manifest, encoding='utf-8')
    (folder / 'plugin.py').write_text(code, encoding='utf-8')


def real_plugin_host():
    # register_webhook_handler + find_webhook_handler of the real host, scoped by brain.
    import plugins_host

    write_plugin(
        Path(plugins_host.global_plugins_dir()) / 'wh-test',
        'name: WH test\nslug: wh-test\nenabled: true\nmin_mode: readonly\n',
        'def register(ctx):\n'
        "    ctx.register_webhook_handler('new_order', lambda d, c: {'status': 'completed',"
        " 'ref': d['delivery_id']}, min_mode='safe', description='test')\n",
    )
    brain_a = Path(tempfile.mkdtemp(prefix='brain-a-'))
    write_plugin(
        brain_a / 'plugins' / 'only-a',
        'name: Only A\nslug: only-a\nenabled: true\n',
        'def register(ctx):\n'
        "    ctx.register_webhook_handler('h', lambda d, c: {'status': 'completed'})\n",
    )
    brain_b = Path(tempfile.mkdtemp(prefix='brain-b-'))
    plugins_host.invalidate()

    found = plugins_host.find_webhook_handler(str(brain_a), 'wh-test', 'new_order')
    check(
        'plugin host: the webhook handler of a global plugin is found with its min_mode',
        found and found['min_mode'] == 'safe',
        found,
    )
    check(
        "plugin host: a brain's own plugin handler is found for that brain alone",
        plugins_host.find_webhook_handler(str(brain_a), 'only-a', 'h') is not None
        and plugins_host.find_webhook_handler(str(brain_b), 'only-a', 'h') is None,
    )
    check(
        'plugin host: handlers are listed for the dashboard',
        any(
            x['plugin'] == 'wh-test' and x['handler'] == 'new_order'
            for x in plugins_host.webhook_handlers(str(brain_a))
        ),
    )
    check(
        'plugin host: a bad handler name is refused when it registers',
        'register_webhook_handler' in (SERVER / 'plugins_host.py').read_text(encoding='utf-8')
        and plugins_host._TOOL_RE.match('Bad-Name') is None,
    )


FEATURE_DIR = Path(tempfile.mkdtemp(prefix='wh-m3-feat-'))
model_calls = []
messages = []
incidents = []
plugin_deliveries = []
http_calls = []
# What the fake CRM answers in turn (the last code repeats).
crm_codes = {'codes': [200]}
ACTIONS = [
    http_action(headers={'X-Api-Key': API_KEY}),
    {'id': 'sheet', 'kind': 'apps_script', 'url': SCRIPT_URL},
    {'id': 'ship', 'kind': 'plugin', 'plugin': 'giao-hang', 'handler': 'new_order'},
    {'id': 'ai', 'kind': 'ai'},
]


async def fake_task(brain, text, level):
    model_calls.append(('task', brain, level))
    return 'Đã ghi chú đơn.', ''


async def fake_workflow(brain, slug, text, level):
    model_calls.append(('wf', brain, level))
    return 'ok', '', False


async def fake_send(chat_id, text, viec=None, web='', brain='', dedup=''):
    messages.append(text)
    return True, ''


def fake_receivers(request):
    host = request.url.host
    http_calls.append((host, request.headers.get('idempotency-key'), request.method))
    if host == CRM_HOST:
        codes = crm_codes['codes']
        code = codes.pop(0) if len(codes) > 1 else codes[0]
        return httpx.Response(code, headers={'Retry-After': '0'})
    if host == 'script.google.com':
        return httpx.Response(302, headers={'Location': ECHO_URL})
    if host == 'script.googleusercontent.com':
        return httpx.Response(200, text=json.dumps({'ok': True}))
    return httpx.Response(404)


def find_plugin(brain, slug, name):
    if brain != '/b1' or slug != 'giao-hang':
        return None

    def ship(data, ctx):
        plugin_deliveries.append(data['delivery_id'])
        return {'status': 'accepted', 'ref': 'VD-' + data['event_id'][-4:]}

    return {'handler': ship, 'ctx': None, 'min_mode': 'safe'}


def build_feature(**overrides):
    deps = dict(
        state_dir=lambda: FEATURE_DIR,
        run_task=fake_task,
        run_workflow=fake_workflow,
        send=fake_send,
        base_url=lambda _r: 'https://x',
        workflow_exists=lambda b, s: True,
        incident_hook=lambda *a, **k: incidents.append(a),
        plugin_handler=find_plugin,
        http_transport=httpx.MockTransport(fake_receivers),
        resolve=public_dns,
    )
    deps.update(overrides)
    return wt.WebhookFeature(wt.WebhookDeps(**deps))


@contextlib.contextmanager
def worker_paused(feature):
    """Hold accepted events in the queue while the owner edits the hook, then restore the kick."""
    feature._kick = lambda: None
    try:
        yield
    finally:
        del feature._kick


async def drain(feature, rounds=12):
    """wait_idle, then move pending retries forward in time instead of sleeping for minutes."""
    for _ in range(rounds):
        await feature.wait_idle()
        db = feature.store()._db
        if not db.execute("SELECT 1 FROM events WHERE status='queued'").fetchone():
            return
        db.execute("UPDATE deliveries SET next_at=0 WHERE status='retry'")
        db.execute("UPDATE events SET next_at=0 WHERE status='queued'")
        feature._kick()


def hits(host):
    return sum(1 for call in http_calls if call[0] == host)


async def four_branches(feature, store):
    hook, token, err = feature.create(
        '/b1',
        name='Đơn',
        target='task',
        text='Ghi chú đơn',
        level='full',
        chat_id='web:1',
        actions=ACTIONS,
    )
    check(
        'create: a hook with four actions',
        not err and len(feature._find(feature._load(), hook['id'])['actions']) == 4,
        err,
    )
    check('create: the view masks the API key', API_KEY not in json.dumps(feature.view(hook)))

    code, accepted = await feature.accept(hook['id'], token, b'{"order":"A1"}', JSON, 'e1')
    await feature.wait_idle()
    run_id = accepted['run_id']
    event = store.get(run_id)
    by_action = {b['action_id']: b for b in event['branches']}
    check(
        'all four branches ran once and the event is done',
        code == 202
        and event['status'] == 'done'
        and statuses(event)
        == {'crm': 'completed', 'sheet': 'completed', 'ship': 'accepted', 'ai': 'completed'},
        statuses(event),
    )
    crm_delivery = by_action['crm']['delivery_id']
    check(
        'each branch has its own stable delivery id, and the receiver gets it',
        crm_delivery == wa.delivery_id(run_id, 'crm')
        and (CRM_HOST, crm_delivery, 'POST') in http_calls
        and plugin_deliveries == [by_action['ship']['delivery_id']],
    )
    check(
        "the plugin's ref is kept as its receipt",
        by_action['ship']['receipt']['ref'].startswith('VD-'),
    )
    check(
        "the notice lists the deliveries in the spec's words and never shows the API key",
        messages
        and 'crm: succeeded' in messages[-1]
        and API_KEY not in ''.join(messages)
        and API_KEY not in json.dumps(event, default=str),
        (messages, event.get('hook_snapshot')),
    )
    return hook, token, run_id


async def owner_retry(feature, store, hook, token):
    # One branch unknown (500): the rest are done, and the owner's retry runs ONLY that branch.
    models_before = len(model_calls)
    crm_codes['codes'] = [500, 200]
    http_calls.clear()
    plugin_deliveries.clear()
    _, accepted = await feature.accept(hook['id'], token, b'{"order":"A2"}', JSON, 'e2')
    await feature.wait_idle()
    run_id = accepted['run_id']
    event = store.get(run_id)
    check(
        'crm 500 -> its branch is unknown, so is the event, and the other branches are done',
        event['status'] == 'unknown'
        and statuses(event)
        == {'crm': 'unknown', 'sheet': 'completed', 'ship': 'accepted', 'ai': 'completed'},
    )
    check('nothing is sent again by itself', hits(CRM_HOST) == 1)
    ok, _ = store.retry(run_id)
    feature._kick()
    await feature.wait_idle()
    event = store.get(run_id)
    check(
        'owner retry: only the unknown branch runs again, with the SAME delivery id',
        ok
        and event['status'] == 'done'
        and hits(CRM_HOST) == 2
        and len({c[1] for c in http_calls if c[0] == CRM_HOST}) == 1
        and hits('script.google.com') == 1
        and len(plugin_deliveries) == 1
        and len(model_calls) == models_before + 1,
        (event['status'], http_calls, plugin_deliveries),
    )
    check(
        'an event that is done cannot be retried',
        store.retry(run_id) == (False, 'not_retryable'),
    )


async def automatic_retry(feature, store, hook, token):
    # 429 then 200: that branch alone is retried automatically (the receiver did not process it).
    crm_codes['codes'] = [429, 200]
    http_calls.clear()
    plugin_deliveries.clear()
    models_before = len(model_calls)
    _, accepted = await feature.accept(hook['id'], token, b'{"order":"A3"}', JSON, 'e3')
    await drain(feature)
    event = store.get(accepted['run_id'])
    crm = branch(event, 'crm')
    check(
        '429 -> that branch is resent by itself with the same delivery id; the others ran once',
        event['status'] == 'done'
        and crm['tries'] == 2
        and hits(CRM_HOST) == 2
        and len(plugin_deliveries) == 1
        and len(model_calls) == models_before + 1,
        (event['status'], crm, http_calls),
    )

    crm_codes['codes'] = [429]
    _, accepted = await feature.accept(hook['id'], token, b'{"order":"A4"}', JSON, 'e4')
    await drain(feature)
    event = store.get(accepted['run_id'])
    crm = branch(event, 'crm')
    check(
        'still busy after 4 attempts (spec §7) -> dead (certainly not processed), and the event'
        ' partly failed',
        event['status'] == 'failed'
        and event['state'] == 'partial_failed'
        and crm['status'] == 'failed'
        and crm['state'] == 'dead'
        and crm['tries'] == wa.MAX_BRANCH_TRIES == 4,
        crm,
    )
    crm_codes['codes'] = [200]


async def lowered_level(feature, store, hook, token):
    # Outside branches are refused at run time; the AI branch runs at the lower level.
    feature.update(hook['id'], {'level': 'auto'})
    _, accepted = await feature.accept(hook['id'], token, b'{"order":"A6"}', JSON, 'e6')
    await feature.wait_idle()
    run_id = accepted['run_id']
    by_action = {b['action_id']: b for b in store.get(run_id)['branches']}
    check(
        'at level auto: HTTP and Apps Script are blocked (they send data out), the `safe` plugin'
        ' runs, and the AI runs at auto',
        by_action['crm']['status'] == 'blocked'
        and 'level full' in by_action['crm']['detail']
        and by_action['sheet']['status'] == 'blocked'
        and by_action['ship']['status'] == 'accepted'
        and model_calls[-1][2] == 'auto',
        {k: (v['status'], v['detail']) for k, v in by_action.items()},
    )
    http_calls.clear()
    models_before, plugins_before = len(model_calls), len(plugin_deliveries)
    feature.update(hook['id'], {'level': 'full'})
    await drain(feature)
    event = store.get(run_id)
    check(
        'putting the level back reruns the blocked deliveries and not the finished ones (spec §7:'
        ' blocked waits for the fix)',
        event['status'] == 'done'
        and statuses(event)['crm'] == 'completed'
        and len(model_calls) == models_before
        and len(plugin_deliveries) == plugins_before
        and hits(CRM_HOST) == 1,
        (event['status'], event['branches']),
    )


async def removed_action():
    feature = build_feature()
    hook, token, _ = feature.create(
        '/b1',
        name='Gỡ',
        target='task',
        text='x',
        level='full',
        actions=[http_action(), {'id': 'ai', 'kind': 'ai'}],
    )
    with worker_paused(feature):
        _, accepted = await feature.accept(hook['id'], token, b'{}', JSON, 'e7')
        _, err, _ = feature.update(hook['id'], {'actions': [{'id': 'ai', 'kind': 'ai'}]})
    http_calls.clear()
    feature._kick()
    await feature.wait_idle()
    event = feature.store().get(accepted['run_id'])
    check(
        'an action removed before the event ran is cancelled rather than run',
        not err
        and statuses(event) == {'crm': 'cancelled', 'ai': 'completed'}
        and not http_calls
        and event['status'] == 'done',
        event['branches'],
    )


async def rotated_key():
    # The key changes while the event waits: the run uses the hook's key of NOW, and the event
    # store never holds it.
    keys_seen = []

    def receiver(request):
        keys_seen.append(request.headers.get('x-api-key'))
        return httpx.Response(200)

    feature = build_feature(http_transport=httpx.MockTransport(receiver))
    hook, token, _ = feature.create(
        '/b1',
        name='Khoá',
        target='',
        text='',
        level='full',
        actions=[http_action(headers={'X-Api-Key': 'old-KEY'})],
    )
    with worker_paused(feature):
        _, accepted = await feature.accept(hook['id'], token, b'{}', JSON, 'e10')
        feature.update(hook['id'], {'actions': [http_action(headers={'X-Api-Key': 'new-KEY'})]})
    feature._kick()
    await feature.wait_idle()
    db = feature.store()._db
    raw = db.execute(
        'SELECT hook_snapshot FROM events WHERE id=?', (accepted['run_id'],)
    ).fetchone()[0]
    raw += json.dumps([tuple(r) for r in db.execute('SELECT config FROM hook_revisions')])
    check(
        'a rotated key applies to a waiting event, and neither the event store nor the revisions'
        ' ever hold the key',
        keys_seen == ['new-KEY'] and 'old-KEY' not in raw and 'new-KEY' not in raw,
        (keys_seen, raw[:200]),
    )


async def no_model_without_ai():
    async def no_model(*args, **kwargs):
        raise AssertionError('a model runner was called for a non-AI hook')

    feature = build_feature(run_task=no_model, run_workflow=no_model)
    hook, token, err = feature.create(
        '/b1', name='Chuyển', target='', text='', level='full', actions=[http_action()]
    )
    check('create: a hook with only outside actions needs no task text', not err, err)
    crm_codes['codes'] = [400]
    incidents.clear()
    _, accepted = await feature.accept(hook['id'], token, b'{}', JSON, 'e8')
    await feature.wait_idle()
    event = feature.store().get(accepted['run_id'])
    check(
        'a non-AI hook: the branch fails, with no model call and no incident triage',
        event['status'] == 'failed' and not incidents,
    )
    crm_codes['codes'] = [200]


async def plugin_of_other_brain():
    feature = build_feature()
    ship = {'id': 'ship', 'kind': 'plugin', 'plugin': 'giao-hang', 'handler': 'new_order'}
    hook, token, _ = feature.create(
        '/b2', name='Khác brain', target='task', text='x', level='full', actions=[ship]
    )
    _, accepted = await feature.accept(hook['id'], token, b'{}', JSON, 'e9')
    await feature.wait_idle()
    first = feature.store().get(accepted['run_id'])['branches'][0]
    check(
        'a plugin visible only to another brain is not run from this one (blocked, not broadcast)',
        first['status'] == 'blocked' and 'not installed' in first['detail'],
    )


async def event_routes(feature, hook, run_id):
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(feature.router)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t')
    resp = await client.get(f'/webhooks/events/{run_id}')
    check(
        'the event detail lists the branches with delivery ids and receipts and no secret',
        resp.status_code == 200
        and len(resp.json()['event']['branches']) == 4
        and API_KEY not in resp.text,
    )
    shown = feature.view(feature._find(feature._load(), hook['id']))['actions']
    resp = await client.post('/webhooks/update', json={'id': hook['id'], 'actions': shown})
    stored = feature._find(feature._load(), hook['id'])['actions'][0]['headers']['X-Api-Key']
    check(
        'saving the actions back from the dashboard keeps the stored API key',
        resp.status_code == 200 and feature._secret(stored) == API_KEY,
    )
    await client.aclose()


async def main():
    feature = build_feature()
    store = feature.store()
    hook, token, first_run = await four_branches(feature, store)
    await owner_retry(feature, store, hook, token)
    await automatic_retry(feature, store, hook, token)
    await lowered_level(feature, store, hook, token)
    await removed_action()
    await rotated_key()
    await no_model_without_ai()
    await plugin_of_other_brain()
    await event_routes(feature, hook, first_run)


CRASH_CHILD = """\
import asyncio, os, httpx, webhook_triggers as wt
from pathlib import Path

STATE = Path(os.environ['NAOTA_STATE_DIR'])


async def receiver(request):
    # Let the AI branch be dispatched first, so the crash finds both branches dispatched.
    await asyncio.sleep(1.0)
    (STATE / 'effects.txt').open('a').write(request.url.host + '\\n')
    return httpx.Response(200)


async def slow_task(brain, text, level):
    await asyncio.sleep(30)
    return 'late', ''


async def no_workflow(*a, **k):
    return '', '', False


async def send(*a, **k):
    return True, ''


feature = wt.WebhookFeature(wt.WebhookDeps(
    state_dir=lambda: STATE, run_task=slow_task, run_workflow=no_workflow, send=send,
    base_url=lambda r: '', http_transport=httpx.MockTransport(receiver),
    resolve=lambda host: ['93.184.216.34']))


async def go():
    actions = [{'id': 'crm', 'kind': 'http', 'url': 'https://crm.example/h'},
               {'id': 'ai', 'kind': 'ai'}]
    hook, token, err = feature.create('/b', name='C', target='task', text='x', level='full',
                                      actions=actions)
    print('HOOK', hook['id'], token, flush=True)
    code, resp = await feature.accept(hook['id'], token, b'{}', 'application/json', 'c1')
    print('ACK', code, resp['run_id'], flush=True)
    await feature.wait_idle()


asyncio.run(go())
"""


def crash_mid_branch():
    state = Path(tempfile.mkdtemp(prefix='wh-m3-crash-'))
    effects = state / 'effects.txt'
    env = dict(
        os.environ,
        NAOTA_STATE_DIR=str(state),
        PYTHONPATH=str(SERVER),
        NAOTA_WH_CRASH_AT='after_dispatch',
    )
    child = subprocess.run(
        [sys.executable, '-c', CRASH_CHILD], env=env, capture_output=True, text=True, timeout=90
    )
    reached = effects.read_text().splitlines() if effects.exists() else []
    check(
        'child: the HTTP branch reached the receiver once, then the process died mid-event',
        child.returncode == 77 and reached == [CRM_HOST],
        (child.returncode, child.stdout, child.stderr[-400:]),
    )
    event_id = [ln.split()[2] for ln in child.stdout.splitlines() if ln.startswith('ACK')][0]
    store = ws.Store(state / 'webhook_events.sqlite3')
    store.recover(now=time.time() + ws.LEASE_S + 1)
    event = store.get(event_id)
    check(
        'recovery: both dispatched branches are unknown (one finished its effect, one was running),'
        ' and so is the event',
        event['status'] == 'unknown' and statuses(event) == {'crm': 'unknown', 'ai': 'unknown'},
        event['branches'],
    )
    check('recovery sends nothing again', len(effects.read_text().splitlines()) == 1)
    ok, _ = store.resolve(event_id, 'done', 'checked the CRM: order is there')
    resolved = store.get(event_id)
    check(
        'the owner reconciles: the unknown branches are marked done and the event is done',
        ok
        and resolved['status'] == 'done'
        and all(b['status'] == 'completed' for b in resolved['branches']),
    )


validation()
address_checks()
body_modes()
http_outcomes()
apps_script()
plugin_handlers()
real_plugin_host()
del os.environ['NAOTA_WH_NO_NETWORK']
asyncio.run(main())
crash_mid_branch()

actions_src = (SERVER / 'webhook_actions.py').read_text(encoding='utf-8')
check(
    'the actions module holds no model',
    not any(word in actions_src for word in ('aux_engine', 'claude_cli', 'anthropic', 'run_task')),
)

if failures:
    print(f'\nFAIL {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_webhook_actions_m3: all pass')
