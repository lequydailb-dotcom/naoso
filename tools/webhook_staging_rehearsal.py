"""webhook_staging_rehearsal.py: parts 1, 2 and 4 of the staging pack, run locally against the REAL host app.

    .venv/bin/python tools/webhook_staging_rehearsal.py [--out report.json]

What it exercises (docs/webhook-platform/staging-pilot-pack.md):
  - `main.app` served by uvicorn in a CHILD process with a fresh temporary NAOTA_STATE_DIR, real HTTP
    sockets and real SQLite.
  - Local receivers on 127.0.0.1 (`allow_private` actions): one replies at once, one after 6 s, one
    with a 500.
  - Every model path (run_task, run_workflow, incident triage) is refused inside the child: a call is
    noted in a marker file and the run fails.
  - Real process kills: SIGKILL halfway through a burst and halfway through a slow delivery, each
    followed by a restart on the same state folder.

What it does NOT cover (that needs a real source, part 3 of the pack): POSCake, Apps Script (whose
address must be script.google.com), plugins on a real thread, Stripe, GitHub, Shopify, Systeme.io.
Passing here does not make any adapter "production verified".
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import signal
import socket
import subprocess
import sys
import shutil
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / 'server'

# Source run by the child interpreter: patch every model entry point to fail loudly, then serve.
CHILD = r"""
import os

marker_path = os.environ["REHEARSAL_MODEL_MARKER"]


def refuse_model(*args, **kwargs):
    with open(marker_path, "a") as marker:
        marker.write("model path reached\n")
    raise RuntimeError("FAIL-FAST: a real model path was reached")


import main
import uvicorn

main.webhook_feature.deps.run_task = refuse_model
main.webhook_feature.deps.run_workflow = refuse_model
main.incident_desk.deps.ask = refuse_model
uvicorn.run(
    main.app,
    host="127.0.0.1",
    port=int(os.environ["REHEARSAL_PORT"]),
    log_level="warning",
    access_log=False,
)
"""

ORDER = {
    'shop_id': 7,
    'id': 1001,
    'status': 1,
    'bill_full_name': 'Nguyen Lan',
    'bill_phone_number': '0912345678',
    'items': [{'name': 'Nuoc mam'}, {'name': 'Goi TRO LY AI NAOTA 12 thang'}],
}
_PRODUCT_CONDITION = {
    'path': 'items[*].name',
    'op': 'contains',
    'value': 'TRO LY AI NAOTA',
    'quantifier': 'any',
    'case_sensitive': False,
    'reason': 'product_not_found',
}
RULES = {
    'filter': {'all': [{'path': 'status', 'op': 'eq', 'value': 1}, _PRODUCT_CONDITION]},
    'dedup': {
        'policy_version': 1,
        'business_paths': ['shop_id', 'id', 'status'],
        'ttl_s': 604800,
        'missing': 'quarantine',
    },
    'correlation': 'id',
}
FINAL = (
    'done',
    'silent',
    'failed',
    'dead',
    'unknown',
    'waiting',
    'blocked',
    'cancelled',
    'filtered',
    'duplicate',
    'invalid',
)

results: list = []


def check(name: str, ok: bool, detail='') -> None:
    passed = bool(ok)
    results.append({'step': name, 'pass': passed, 'detail': '' if passed else detail})
    line = f'PASS {name}' if passed else f'FAIL {name}  {str(detail)[:600]}'
    print(line, flush=True)


# Local receivers

LOG: list = []
LOG_LOCK = threading.Lock()


class Receiver(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        length = int(self.headers.get('content-length') or 0)
        payload = self.rfile.read(length) if length else b''
        event_id = self.headers.get('X-Naota-Event-Id') or ''
        delivery_id = self.headers.get('X-Naota-Delivery-Id') or event_id
        with LOG_LOCK:
            LOG.append(
                {
                    'path': self.path,
                    'delivery': delivery_id,
                    'event': event_id,
                    'at': time.time(),
                    'len': len(payload),
                }
            )
        if self.path.startswith('/slow'):
            time.sleep(6)
        status = 500 if self.path.startswith('/fail') else 200
        reply = json.dumps({'ok': status == 200}).encode()
        self.send_response(status)
        self.send_header('content-type', 'application/json')
        self.send_header('content-length', str(len(reply)))
        self.end_headers()
        try:
            self.wfile.write(reply)
        except (BrokenPipeError, ConnectionResetError):
            # The host was killed during the call (part 1.2), which is exactly what is tested.
            pass


def hits(prefix: str) -> list:
    with LOG_LOCK:
        return [entry for entry in LOG if entry['path'].startswith(prefix)]


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def _decoded(response):
    """(status code, JSON body), or the raw text when the body is not JSON."""
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, response.text


class Host:
    def __init__(self, state: Path, marker: Path):
        self.state = state
        self.marker = marker
        self.port = free_port()
        self.proc = None
        self.base = f'http://127.0.0.1:{self.port}'

    def _ready(self) -> bool:
        try:
            return httpx.get(f'{self.base}/webhooks', timeout=2).status_code < 500
        except httpx.HTTPError:
            return False

    def start(self) -> None:
        env = {
            **os.environ,
            'NAOTA_STATE_DIR': str(self.state),
            'REHEARSAL_PORT': str(self.port),
            'REHEARSAL_MODEL_MARKER': str(self.marker),
            'PYTHONPATH': str(SERVER),
            'NAOTA_REQUIRE_LOGIN': '0',
        }
        self.proc = subprocess.Popen(
            [sys.executable, '-c', CHILD],
            env=env,
            cwd=str(SERVER),
            stdout=subprocess.DEVNULL,
            stderr=open(self.state / 'host.log', 'ab'),
        )
        # Up to about a minute for the app to answer.
        for _ in range(300):
            if self._ready():
                return
            time.sleep(0.2)
        raise RuntimeError('the host did not start (see host.log)')

    def kill9(self) -> None:
        self.proc.send_signal(signal.SIGKILL)
        self.proc.wait(timeout=10)

    def stop(self) -> None:
        if not self.proc or self.proc.poll() is not None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.kill9()

    def api(self, method: str, path: str, **kw):
        response = httpx.request(
            method, self.base + path, timeout=30, headers={'origin': self.base}, **kw
        )
        return _decoded(response)

    def hook(self, **cfg) -> tuple:
        config = {'target': '', 'text': '', 'level': 'full', **cfg}
        status, created = self.api('POST', '/webhooks', json=config)
        assert status == 200 and created.get('ok'), (status, created)
        return created['hook']['id'], created['token']

    def send(self, hid: str, token: str, doc, key: str = '') -> tuple:
        headers = {'X-Naota-Token': token, 'content-type': 'application/json'}
        if key:
            headers['Idempotency-Key'] = key
        response = httpx.post(
            f'{self.base}/hooks/{hid}',
            content=json.dumps(doc).encode(),
            headers=headers,
            timeout=30,
        )
        return _decoded(response)

    def event(self, eid: str) -> dict:
        status, body = self.api('GET', f'/webhooks/events/{eid}')
        if status == 200 and isinstance(body, dict):
            return body.get('event')
        return {}

    def wait(self, eids, timeout=240.0, want=FINAL) -> dict:
        """Poll until every event is in one of `want`; the last snapshot either way."""
        deadline = time.time() + timeout
        snapshot = {}
        while time.time() < deadline:
            snapshot = {eid: self.event(eid) for eid in eids}
            if all((event or {}).get('status') in want for event in snapshot.values()):
                break
            time.sleep(1)
        return snapshot


def http_action(aid: str, path: str, rport: int, **kw) -> dict:
    action = {
        'id': aid,
        'kind': 'http',
        'url': f'http://127.0.0.1:{rport}{path}',
        'allow_private': True,
    }
    action.update(kw)
    return action


def _status(event) -> str | None:
    return (event or {}).get('status')


def _wait_one(host: Host, eid, **kw) -> dict:
    return host.wait([eid], **kw)[eid] or {}


def _wait_until(predicate, seconds: float, pause: float):
    deadline = time.time() + seconds
    while time.time() < deadline and not predicate():
        time.sleep(pause)


def _part1_burst(host: Host, rport: int) -> None:
    # 20 events; the server is SIGKILLed after 10 and restarted on the same state.
    hid, token = host.hook(
        name='Burst',
        rules={'filter': {'all': [{'path': 'n', 'op': 'exists'}]}},
        actions=[http_action('fwd', '/ok', rport, retry='safe')],
    )
    accepted = []
    for number in range(20):
        if number == 10:
            host.kill9()
            host.start()
        status, body = host.send(hid, token, {'n': number})
        if status == 202:
            accepted.append(body['event_id'])
    events = host.wait(accepted)
    unsettled = {
        eid: _status(event) for eid, event in events.items() if _status(event) not in FINAL
    }
    check(
        '1.1 20 events, SIGKILL after 10 and a restart: every 202 has an event with a final or waiting state',
        len(accepted) == 20 and not unsettled,
        {'accepted': len(accepted), 'not_final': unsettled},
    )
    delivered = {entry['event'] for entry in hits('/ok')}
    check(
        '1.1 every accepted event reached the receiver',
        set(accepted) <= delivered,
        sorted(set(accepted) - delivered)[:5],
    )


def _owner_notices(state: Path, eid) -> list:
    with sqlite3.connect(state / 'webhook_events.sqlite3') as db:
        return db.execute(
            'SELECT status, text FROM notifications WHERE event_id=?', (eid,)
        ).fetchall()


def _part1_slow_kill(host: Host, rport: int, state: Path) -> None:
    # SIGKILL while a slow delivery is in flight (manual_on_ambiguous): unknown after the restart.
    hid, token = host.hook(name='Slow', actions=[http_action('slow', '/slow', rport)])
    status, body = host.send(hid, token, {'n': 'slow'})
    eid = body.get('event_id') if isinstance(body, dict) else ''
    _wait_until(lambda: hits('/slow'), 30, 0.1)
    host.kill9()
    host.start()
    event = _wait_one(host, eid, timeout=400, want=('unknown', 'done', 'failed'))
    branch = (event.get('branches') or [{}])[0]
    slow_sends = len(hits('/slow'))
    check(
        '1.2 SIGKILL during a slow delivery: after the restart it is unknown, sent once, never resent alone',
        status == 202 and branch.get('status') == 'unknown' and slow_sends == 1,
        {
            'event': event.get('status'),
            'delivery': branch.get('status'),
            'detail': branch.get('detail'),
            'sends': slow_sends,
        },
    )
    notices = []
    deadline = time.time() + 60
    while time.time() < deadline and not notices:
        notices = _owner_notices(state, eid)
        time.sleep(1)
    check(
        '1.2 the owner is told (a notice queued and sent for that event)',
        bool(notices) and notices[0][0] == 'sent',
        notices,
    )


def _part1_quota(host: Host, rport: int) -> None:
    # A 429 first, then the same Idempotency-Key once the window has room again.
    hid, token = host.hook(
        name='Quota',
        limits={'per_minute': 1, 'burst': 1},
        actions=[http_action('fwd', '/ok', rport, retry='safe')],
    )
    first, _ = host.send(hid, token, {'n': 1}, key='k-1')
    second, _ = host.send(hid, token, {'n': 2}, key='k-2')
    time.sleep(62)
    resent, resent_body = host.send(hid, token, {'n': 2}, key='k-2')
    duplicate = isinstance(resent_body, dict) and resent_body.get('duplicate')
    check(
        '1.3 a 429, then the same Idempotency-Key is received (202), not a duplicate',
        (first, second, resent) == (202, 429, 202) and not duplicate,
        {'first': first, 'second': second, 'resend': resent, 'resend_body': resent_body},
    )


def _part2_rules(host: Host, rport: int):
    """Returns the hook id, whose events the export checks of part 4 read."""
    hid, token = host.hook(
        name='POSCake-like',
        rules=RULES,
        actions=[http_action('fwd', '/ok', rport, retry='safe')],
    )
    sim_status, simulated = host.api(
        'POST', '/webhooks/simulate', json={'id': hid, 'payload': json.dumps(ORDER)}
    )
    _, body = host.send(hid, token, ORDER, key='order-a')
    first = _wait_one(host, body['event_id'])
    decision = (simulated or {}).get('decision') if isinstance(simulated, dict) else None
    check(
        "2.1 the decision on receipt equals the simulation's (run)",
        sim_status == 200 and decision == 'run' and first.get('status') == 'done',
        {'simulate': decision, 'event': first.get('status')},
    )
    status, body = host.send(hid, token, ORDER, key='order-b')
    again = _wait_one(host, body['event_id'])
    check(
        '2.2 the same order with another idempotency key is a duplicate of the first',
        status in (200, 202) and again.get('status') == 'duplicate',
        {'code': status, 'event': again.get('status')},
    )
    forwarded_before = len(hits('/ok'))
    rejected = []
    for doc in (dict(ORDER, id=2001, status='1'), dict(ORDER, id=2002, items=[{'sku': 'x'}])):
        _, body = host.send(hid, token, doc)
        rejected.append(_wait_one(host, body['event_id']))
    reasons = [
        (event.get('status'), event.get('reason') or event.get('error') or '') for event in rejected
    ]
    # Types are strict: the text "1" is not the number 1, so the status condition fails (spec §5 calls
    # the reason status_mismatch); items without a name fail the product condition (its own label).
    check(
        '2.3 status as text, or an item without a name: ignored with its reason, never run',
        [state for state, _ in reasons] == ['filtered', 'filtered']
        and len(hits('/ok')) == forwarded_before
        and reasons[0][1] == 'status_mismatch'
        and reasons[1][1] == 'product_not_found',
        reasons,
    )
    return hid


def _part4_breaker(host: Host, rport: int) -> None:
    hid, token = host.hook(name='Breaker', actions=[http_action('bad', '/fail', rport)])
    for number in range(7):
        _, body = host.send(hid, token, {'n': number})
        host.wait([body['event_id']], timeout=60, want=FINAL + ('retry', 'queued'))
    time.sleep(3)
    _, health = host.api('GET', '/webhooks/health')
    failures = len(hits('/fail'))
    check(
        '4.2 a receiver answering 500: after 5 failures sending pauses, no sends during the pause',
        failures == 5,
        {'sends': failures, 'health': str(health)[:300]},
    )


def _part4_ai_budget(host: Host, marker: Path) -> None:
    hid, token = host.hook(
        name='AI zero',
        target='task',
        text='Ghi chu don',
        ai_per_hour=0,
        actions=[{'id': 'ai', 'kind': 'ai'}],
    )
    _, body = host.send(hid, token, {'n': 1})
    event = _wait_one(host, body['event_id'], timeout=60)
    check(
        '4.3 ai_per_hour 0: the AI delivery is blocked before any model is called',
        event.get('status') == 'blocked' and not marker.exists(),
        {'event': event.get('status')},
    )


def _part4_export(host: Host, hid) -> None:
    status, exported = host.api('GET', f'/webhooks/events/export?hook={hid}&format=csv')
    text = exported if isinstance(exported, str) else json.dumps(exported)
    cells = [cell.strip('"') for row in text.splitlines()[1:] for cell in row.split(',')]
    formulas = [cell for cell in cells if cell[:1] in ('=', '+', '@')]
    check(
        '4.4 CSV export: customer phone masked, no cell starts a formula',
        status == 200 and '0912345678' not in text and not formulas,
        text[:300],
    )
    status, _ = host.api('GET', f'/webhooks/events/export?hook={hid}&format=csv&raw=1&body=1')
    _, audit = host.api('GET', '/webhooks/audit')
    check(
        '4.4 raw=1 export is written to the audit log',
        status == 200 and 'export_raw' in json.dumps(audit),
        '',
    )


def _part4_narrow_ui(host: Host, state: Path) -> None:
    screenshots = state / 'ui'
    screenshots.mkdir()
    browser = os.environ.get('CHROMIUM_PATH', '/opt/pw-browsers/chromium')
    script = ROOT / 'tools' / 'webhook_ui_narrow_check.mjs'
    finished = subprocess.run(
        ['node', str(script), host.base, str(screenshots)],
        capture_output=True,
        text=True,
        timeout=180,
        env={**os.environ, 'CHROMIUM_PATH': browser},
    )
    check(
        '4.5 UI at 390 px: no sideways scroll, nothing under 16px, no page error',
        finished.returncode == 0,
        (finished.stdout + finished.stderr)[-500:],
    )


def _short_sha() -> str:
    found = subprocess.run(
        ['git', '-C', str(ROOT), 'rev-parse', '--short', 'HEAD'], capture_output=True, text=True
    )
    return found.stdout.strip()


def _arguments():
    parser = argparse.ArgumentParser()
    parser.add_argument('--out', default='')
    parser.add_argument(
        '--keep',
        action='store_true',
        help='keep the state folder (SQLite, host.log) even when all pass',
    )
    return parser.parse_args()


def main() -> int:
    args = _arguments()
    rport = free_port()
    receivers = ThreadingHTTPServer(('127.0.0.1', rport), Receiver)
    threading.Thread(target=receivers.serve_forever, daemon=True).start()
    state = Path(tempfile.mkdtemp(prefix='naota-rehearsal-'))
    marker = state / 'model-calls.txt'
    host = Host(state, marker)
    began = time.time()
    try:
        host.start()
        _part1_burst(host, rport)
        _part1_slow_kill(host, rport, state)
        _part1_quota(host, rport)
        rules_hook = _part2_rules(host, rport)
        _part4_breaker(host, rport)
        _part4_ai_budget(host, marker)
        _part4_export(host, rules_hook)
        _part4_narrow_ui(host, state)
        check(
            'no model path reached in the whole run',
            not marker.exists(),
            marker.read_text() if marker.exists() else '',
        )
    finally:
        host.stop()
        receivers.shutdown()
    report = {
        'sha': _short_sha(),
        'seconds': round(time.time() - began),
        'state_dir': str(state),
        'results': results,
    }
    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8'
        )
    failed = [entry['step'] for entry in results if not entry['pass']]
    keep_state = bool(failed) or args.keep
    if not keep_state:
        # A failed run keeps its state folder so host.log can be read.
        shutil.rmtree(state, ignore_errors=True)
    summary = f'\n{len(results) - len(failed)} of {len(results)} passed in {report["seconds"]} s'
    if failed:
        summary += f'; FAILED: {failed}'
    if keep_state:
        summary += f'; state kept in {state}'
    print(summary)
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
