"""Ingress benchmark for the webhook platform (spec section 16), measured over a real local socket.

Usage:
    .venv/bin/python tools/webhook_bench.py                       # full target: 60 s, 20 req/s, 5 hooks, 10 KiB
    .venv/bin/python tools/webhook_bench.py --seconds 10 --slow 2   # short run, the receiver stalls 2 s per action

The spec asks for: 10 KiB bodies, 5 hooks, 20 requests per second in total for 60 seconds, a p95
acknowledgement (sent after the durable commit) below 250 ms, zero lost events and zero model calls
on a branch that only runs code. Receive latency is reported separately from business latency.
The numbers describe the machine running the benchmark, nothing more.

Method:
  * A child process serves the real webhook router, store and worker with uvicorn on 127.0.0.1 and
    a throwaway state folder. Each hook carries one HTTP action whose target is an in-process fake
    receiver (no real network) that replies after `--slow` seconds. Every model entry point is
    replaced by a guard that records the call and raises; its counter has to end at zero.
  * The parent fires an open-loop schedule (request k is due at k / rate no matter how earlier
    requests are doing) and records the time from send to reply, which is the sender's ACK latency.
  * Then it polls the store until processing settles and checks: each 202 became an event in a
    final or waiting state, deliveries line up, and the guard counter is still zero.

Returns exit code 0 when every target passes, 1 otherwise. tests/python/test_webhook_bench_short.py
imports `run()` directly.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / 'server'

# Source of the child process. It runs with cwd=server/ so `webhook_triggers` imports directly.
CHILD = r"""
import asyncio
import json
import os
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI

import webhook_triggers

state_dir = Path(os.environ['NAOTA_STATE_DIR'])
stall_seconds = float(os.environ['BENCH_SLOW'])
counter_file = state_dir / 'model_calls.txt'


def trip_guard(*_args, **_kwargs):
    previous = int(counter_file.read_text() or 0) if counter_file.exists() else 0
    counter_file.write_text(str(previous + 1))
    raise RuntimeError('benchmark: a model path was called')


async def fake_task(*_args, **_kwargs):
    trip_guard()


async def fake_workflow(*_args, **_kwargs):
    trip_guard()


async def fake_send(*_args, **_kwargs):
    return True, ''


async def fake_receiver(_request):
    if stall_seconds:
        await asyncio.sleep(stall_seconds)
    return httpx.Response(status_code=200, json={'ok': True})


deps = webhook_triggers.WebhookDeps(
    state_dir=lambda: state_dir,
    run_task=fake_task,
    run_workflow=fake_workflow,
    send=fake_send,
    base_url=lambda _request: 'http://127.0.0.1',
    http_transport=httpx.MockTransport(fake_receiver),
    resolve=lambda _host: ['93.184.216.34'],
    incident_hook=lambda *_args, **_kwargs: trip_guard(),
)
feature = webhook_triggers.WebhookFeature(deps)

with_ai_control = os.environ.get('BENCH_AI') == '1'
created = []
for index in range(int(os.environ['BENCH_HOOKS'])):
    # Negative control: hook 0 gets an AI action so the guard is proven to count.
    is_control = with_ai_control and index == 0
    actions = [
        {
            'id': 'crm',
            'kind': 'http',
            'url': 'https://receiver%d.example/in' % index,
            'body': 'raw',
            'retry_safety': 'idempotent',
        }
    ]
    if is_control:
        actions.append({'id': 'ai', 'kind': 'ai'})
    hook, token, problem = feature.create(
        '/bench',
        name='bench %d' % index,
        target='task' if is_control else '',
        text='x' if is_control else '',
        level='full',
        notify='none',
        limits={'per_minute': 6000, 'burst': 1000},
        actions=actions,
    )
    assert hook, problem
    created.append({'id': hook['id'], 'token': token})

(state_dir / 'hooks.json').write_text(json.dumps(created))

web = FastAPI()
web.include_router(feature.router)


@web.on_event('startup')
async def boot_worker():
    feature.start()


uvicorn.run(
    web,
    host='127.0.0.1',
    port=int(os.environ['BENCH_PORT']),
    log_level='warning',
    access_log=False,
)
"""

# Event states that count as settled: either finished or parked on purpose.
FINAL_OR_WAITING = (
    'done',
    'silent',
    'failed',
    'dead',
    'unknown',
    'waiting',
    'blocked',
    'cancelled',
)

_PROXY_VARS = ('HTTPS_PROXY', 'HTTP_PROXY', 'https_proxy', 'http_proxy', 'ALL_PROXY', 'all_proxy')
_ACK_TARGET_MS = 250
_POLL_S = 0.5


def _pick_port() -> int:
    """Ask the OS for an unused local TCP port."""
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def _is_listening(port_no: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(0.2)
        return probe.connect_ex(('127.0.0.1', port_no)) == 0


def _pct(values: list, fraction: float):
    """Nearest-rank percentile rounded to 2 decimals, None for an empty sample."""
    if not values:
        return None
    ordered = sorted(values)
    rank = min(int(len(ordered) * fraction), len(ordered) - 1)
    return round(ordered[rank], 2)


async def _drive_load(
    port_no: int, hooks: list, duration: float, rate: float, size_kib: int
) -> dict:
    """Send the open-loop schedule and collect ACK timings and status codes."""
    import httpx

    filler = 'x' * max(0, size_kib * 1024 - 200)
    total = int(duration * rate)
    timings_ms: list = []
    status_counts: dict = {}
    failures: list = []
    started = time.perf_counter()

    pool = httpx.Limits(max_connections=200, max_keepalive_connections=50)
    client = httpx.AsyncClient(
        base_url=f'http://127.0.0.1:{port_no}', limits=pool, timeout=30, trust_env=False
    )

    async def fire(seq: int) -> None:
        due = started + seq / rate
        await asyncio.sleep(max(0.0, due - time.perf_counter()))
        hook = hooks[seq % len(hooks)]
        payload = json.dumps({'id': seq, 'status': 1, 'shop_id': 7, 'pad': filler}).encode()
        headers = {
            'X-Naota-Token': hook['token'],
            'Content-Type': 'application/json',
            'X-Naota-Event-Id': f'bench-{seq}',
        }
        sent_at = time.perf_counter()
        try:
            reply = await client.post(f"/hooks/{hook['id']}", content=payload, headers=headers)
        except Exception as exc:  # refused or reset connections are recorded as failures
            failures.append(f'{type(exc).__name__}: {exc}')
            return
        timings_ms.append((time.perf_counter() - sent_at) * 1000)
        status_counts[reply.status_code] = status_counts.get(reply.status_code, 0) + 1

    async with client:
        await asyncio.gather(*[fire(seq) for seq in range(total)])

    return {
        'sent': total,
        'wall_s': round(time.perf_counter() - started, 2),
        'codes': status_counts,
        'errors': failures[:5],
        'ack_ms': {
            'p50': _pct(timings_ms, 0.5),
            'p95': _pct(timings_ms, 0.95),
            'p99': _pct(timings_ms, 0.99),
            'max': round(max(timings_ms), 2) if timings_ms else None,
        },
    }


def _read_store(db: Path) -> tuple:
    """One read-only snapshot: event counts by status, processing times, delivery counts."""
    conn = sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=5)
    try:
        events = dict(conn.execute('SELECT status, COUNT(*) FROM events GROUP BY status'))
        durations = [
            row[0]
            for row in conn.execute(
                'SELECT finished_at - received_at FROM events WHERE finished_at > 0'
            )
        ]
        deliveries = dict(conn.execute('SELECT status, COUNT(*) FROM deliveries GROUP BY status'))
    finally:
        conn.close()
    return events, durations, deliveries


def _wait_settled(db: Path, timeout: float) -> dict:
    """Poll the store until no event is still in flight, or until `timeout` seconds pass."""
    give_up_at = time.time() + timeout
    while True:
        events, durations, deliveries = _read_store(db)
        in_flight = sum(n for status, n in events.items() if status not in FINAL_OR_WAITING)
        if in_flight == 0 or time.time() > give_up_at:
            break
        time.sleep(_POLL_S)
    return {
        'events': events,
        'deliveries': deliveries,
        'open': in_flight,
        'processing_s': {
            'p50': _pct(durations, 0.5),
            'p95': _pct(durations, 0.95),
            'max': _pct(durations, 1.0),
        },
    }


def _child_env(state: Path, port: int, hooks: int, slow: float, ai_control: bool) -> dict:
    env = dict(os.environ)
    env.update(
        NAOTA_STATE_DIR=str(state),
        PYTHONPATH=str(SERVER),
        BENCH_PORT=str(port),
        BENCH_HOOKS=str(hooks),
        BENCH_SLOW=str(slow),
        NAOTA_NO_REAL_JUDGE_ENGINE='1',
        BENCH_AI=str(int(bool(ai_control))),
    )
    for name in _PROXY_VARS:
        env.pop(name, None)
    return env


def _wait_until_ready(child: subprocess.Popen, state: Path, port: int) -> None:
    limit = time.time() + 60
    while True:
        if (state / 'hooks.json').exists() and _is_listening(port):
            return
        if child.poll() is not None or time.time() > limit:
            output = child.stdout.read() if child.stdout else ''
            raise RuntimeError('benchmark server did not start: ' + output)
        time.sleep(0.2)


def _stop(child: subprocess.Popen) -> None:
    child.terminate()
    try:
        child.wait(10)
    except subprocess.TimeoutExpired:
        child.kill()


def _targets(load: dict, store: dict, guard_calls: int, slow: float, ai_control: bool) -> dict:
    got_202 = load['codes'].get(202, 0)
    stored = sum(store['events'].values())
    p95 = load['ack_ms']['p95']
    every_202 = got_202 == load['sent'] and not load['errors']
    checks = {
        'every request answered 202': every_202,
        'p95 ACK under 250 ms': (p95 if p95 else 1e9) < _ACK_TARGET_MS,
    }
    if slow:
        # A stalled receiver leaves a backlog, which is fine as long as it is still queued.
        backlog_ok = all(
            status in FINAL_OR_WAITING or status in ('received', 'queued', 'running')
            for status in store['events']
        )
        checks['every 202 stored durably; the rest waits in the queue, none dropped'] = (
            stored == got_202 and backlog_ok
        )
    else:
        checks['every 202 stored with a final or waiting state'] = (
            stored == got_202 and store['open'] == 0
        )
    # The AI control adds a second action on hook 0, so the delivery count only matches without it.
    checks['one delivery per event, none lost'] = (
        ai_control or sum(store['deliveries'].values()) == got_202
    )
    checks['no model call on the code-only path'] = guard_calls == 0
    return checks


def run(
    seconds: float = 60,
    rate: float = 20,
    hooks: int = 5,
    size_kib: int = 10,
    slow: float = 0.0,
    settle_s: float = 120,
    ai_control: bool = False,
) -> dict:
    """Run one benchmark and return the measurements plus a pass/fail map under 'targets'.

    With `ai_control`, hook 0 also carries an AI action, so the model guard must record calls:
    that shows a zero on the normal run is a real zero.
    """
    state = Path(tempfile.mkdtemp(prefix='naota-wh-bench-'))
    port = _pick_port()
    child = subprocess.Popen(
        [sys.executable, '-c', CHILD],
        env=_child_env(state, port, hooks, slow, ai_control),
        cwd=str(SERVER),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        _wait_until_ready(child, state, port)
        hook_list = json.loads((state / 'hooks.json').read_text())
        load = asyncio.run(_drive_load(port, hook_list, seconds, rate, size_kib))
        # Each hook delivers one at a time (spec section 11), so with a slow receiver the queue
        # outlives the run by design; a short wait is enough to see nothing was dropped.
        wait_s = min(settle_s, 15) if slow else settle_s
        store = _wait_settled(state / 'webhook_events.sqlite3', wait_s)
    finally:
        _stop(child)

    counter_file = state / 'model_calls.txt'
    guard_calls = int(counter_file.read_text() or 0) if counter_file.exists() else 0

    result = {
        'params': {
            'seconds': seconds,
            'rate': rate,
            'hooks': hooks,
            'size_kib': size_kib,
            'slow_s': slow,
        },
        'load': load,
        'store': store,
        'model_calls': guard_calls,
        'state_dir': str(state),
    }
    # The worker pool is shared by the process and runs at most min(hooks, WORKER_MAX) at once.
    sys.path.insert(0, str(SERVER))
    import webhook_worker

    concurrent = min(hooks, webhook_worker.WORKER_MAX)
    result['throughput_limit_per_s'] = round(concurrent / slow, 2) if slow else None
    result['targets'] = _targets(load, store, guard_calls, slow, ai_control)
    result['ok'] = all(result['targets'].values())
    return result


def _print_summary(result: dict) -> None:
    load, store = result['load'], result['store']
    ack, proc = load['ack_ms'], store['processing_s']
    print(
        f"sent {load['sent']} in {load['wall_s']} s, answers {load['codes']}, "
        f"errors {len(load['errors'])}"
    )
    print(f"ACK ms p50 {ack['p50']}  p95 {ack['p95']}  p99 {ack['p99']}  max {ack['max']}")
    print(f"processing s p50 {proc['p50']}  p95 {proc['p95']}  max {proc['max']}")
    print(
        f"events {store['events']}  deliveries {store['deliveries']}  "
        f"model calls {result['model_calls']}"
    )
    limit = result['throughput_limit_per_s']
    if limit:
        print(f'processing limit (one delivery per hook, shared pool): {limit} events/s')
    for label, passed in result['targets'].items():
        print(('ok   ' if passed else 'FAIL ') + label)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Webhook ingress benchmark (spec §16).')
    parser.add_argument('--seconds', type=float, default=60)
    parser.add_argument(
        '--rate', type=float, default=20, help='requests per second, all hooks together'
    )
    parser.add_argument('--hooks', type=int, default=5)
    parser.add_argument('--size-kib', type=int, default=10)
    parser.add_argument(
        '--slow', type=float, default=0.0, help='seconds the fake receiver waits before answering'
    )
    parser.add_argument('--json', action='store_true', help='print the whole result as JSON')
    opts = parser.parse_args(argv)
    result = run(opts.seconds, opts.rate, opts.hooks, opts.size_kib, opts.slow)
    if opts.json:
        print(json.dumps(result, indent=1, ensure_ascii=False))
    else:
        _print_summary(result)
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
