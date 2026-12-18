"""A brief run of the §16 ingress benchmark (tools/webhook_bench.py) over a real HTTP socket.

    python tests/run.py webhook_bench_short

The full target (60 s at 20 req/s, 5 hooks, 10 KiB, ACK p95 below 250 ms) is a manual run whose
numbers live in docs/webhook-platform/README.md. CI runs a few seconds at the same rate and payload
against the same targets, plus a receiver with slow actions (ingress must not wait on them) and a
negative control showing the model-guard counter really counts.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import sys

sys.path.insert(0, str(ROOT / 'tools'))
import webhook_bench as wb  # noqa: E402

fails = []

# Shared load shape of the two main runs: 20 requests a second over 5 hooks, 10 KiB each.
STANDARD_LOAD = {'rate': 20, 'hooks': 5, 'size_kib': 10}


def check(name, cond, detail=''):
    note = '  [' + str(detail) + ']' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        fails.append(name)


def check_normal_run():
    result = wb.run(seconds=8, **STANDARD_LOAD)
    context = {
        'ack': result['load']['ack_ms'],
        'store': result['store'],
        'codes': result['load']['codes'],
    }
    for target, met in result['targets'].items():
        check(f'§16 benchmark (8 s, 20 req/s, 5 hooks, 10 KiB): {target}', met, context)


def check_slow_receiver():
    result = wb.run(seconds=5, slow=1.5, **STANDARD_LOAD)
    check(
        '§16 benchmark: with every action waiting 1.5 s at the receiver, ACK p95 stays under'
        ' 250 ms (ingress is not held by business latency), every 202 is stored and the rest'
        ' waits in the queue',
        result['ok'],
        {'ack': result['load']['ack_ms'], 'targets': result['targets']},
    )
    processing = result['store']['processing_s']
    check(
        '§16 benchmark: processing latency is measured apart and does show the slow receiver',
        (processing['p50'] or 0) >= 1.4,
        processing,
    )


def check_negative_control():
    # Without this, "zero model calls" above could just mean the counter is broken.
    result = wb.run(seconds=2, rate=10, hooks=2, size_kib=1, ai_control=True)
    check(
        'negative control: a hook WITH an AI action does reach the model guard (the zero above'
        ' is a real zero)',
        result['model_calls'] > 0,
        result['model_calls'],
    )


check_normal_run()
check_slow_receiver()
check_negative_control()

if fails:
    print(f'\nFAIL {len(fails)}: ' + '; '.join(fails))
    sys.exit(1)
print('\nOK - test_webhook_bench_short: all pass')
