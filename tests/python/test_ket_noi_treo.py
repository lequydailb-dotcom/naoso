"""Guards against the dashboard showing "Mất kết nối tới máy chủ" for minutes on end.

Run with: python tests/run.py ket_noi_treo

Three areas are covered:
- chat_runtime fans each event out so one tab with a wedged socket cannot stall the turn or
  the other tabs;
- loop_watch notices when the event loop freezes, keeps the stack that froze it, and notes a
  restart that followed a crash;
- the source keeps the SDK option building off the loop and the page re-dials a handshake that
  never leaves CONNECTING.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
import time

import chat_runtime  # noqa: E402
import loop_watch  # noqa: E402

failed_names = []


def check(label, passed, detail=''):
    verdict = 'ok   ' if passed else 'FAIL '
    note = f'  {str(detail)[:400]}' if detail and not passed else ''
    print(verdict + label + note)
    if not passed:
        failed_names.append(label)


def read_source(relative):
    return (ROOT / relative).read_text(encoding='utf-8')


# ---- chat_runtime: one wedged tab must not hold everyone else ----

chat_runtime.SEND_WAIT_S = 0.2
chat_runtime.STUCK_S = 0.6


async def publish_timed(runtime, number):
    started = time.monotonic()
    await runtime.publish({'type': 'x', 'n': number})
    return time.monotonic() - started


async def run_fanout_scenario():
    """Three tabs: one healthy, one that never finishes a send, one slow only at first."""
    runtime = chat_runtime.ChatRuntime()
    healthy_seen = []
    slow_seen = []
    dropped_tabs = []
    never_finishes = asyncio.Event()
    release_slow_tab = asyncio.Event()

    async def healthy_tab(event):
        healthy_seen.append(event['n'])

    async def wedged_tab(event):
        await never_finishes.wait()

    async def slow_at_first_tab(event):
        if event['n'] == 0:
            await release_slow_tab.wait()
        slow_seen.append(event['n'])

    runtime.add_client('good', healthy_tab)
    runtime.add_client('dead', wedged_tab, lambda: dropped_tabs.append('dead'))
    runtime.add_client('slow', slow_at_first_tab)

    first_wait = await publish_timed(runtime, 0)
    healthy_after_first = list(healthy_seen)
    later_waits = [await publish_timed(runtime, number) for number in (1, 2, 3)]

    release_slow_tab.set()
    await asyncio.sleep(0.05)
    # Sleep long enough that the wedged tab has been stuck for longer than STUCK_S.
    await asyncio.sleep(0.7)
    await runtime.publish({'type': 'x', 'n': 4})
    await asyncio.sleep(0.05)
    outcome = {
        'first': first_wait,
        'good_after_first': healthy_after_first,
        'next': later_waits,
        'good': list(healthy_seen),
        'slow': list(slow_seen),
        'dropped': list(dropped_tabs),
        'clients': sorted(runtime._clients),
    }
    never_finishes.set()
    await asyncio.sleep(0.05)
    return outcome


fanout = asyncio.run(run_fanout_scenario())
check(
    'publish waits no longer than SEND_WAIT_S for a tab whose send hangs',
    fanout['first'] < 0.5,
    fanout['first'],
)
check(
    'the healthy tab already has the event when publish returns',
    fanout['good_after_first'] == [0],
    fanout,
)
check(
    'events after the first never wait on the wedged tab',
    all(wait < 0.1 for wait in fanout['next']),
    fanout['next'],
)
check(
    'the tab that was only slow catches up on every event in order',
    fanout['slow'] == [0, 1, 2, 3, 4],
    fanout['slow'],
)
check(
    'the healthy tab saw all five events in order',
    fanout['good'] == [0, 1, 2, 3, 4],
    fanout['good'],
)
check(
    'a tab stuck longer than STUCK_S is removed and its on_drop hook fires',
    fanout['dropped'] == ['dead'] and fanout['clients'] == ['good', 'slow'],
    fanout,
)


async def run_raising_tab_scenario():
    runtime = chat_runtime.ChatRuntime()
    received = []

    async def closed_tab(event):
        raise ConnectionResetError('tab closed')

    async def open_tab(event):
        received.append(event['n'])

    runtime.add_client('err', closed_tab)
    runtime.add_client('ok', open_tab)
    for number in (1, 2):
        await runtime.publish({'n': number})
    return received, sorted(runtime._clients)


received_by_open_tab, _remaining = asyncio.run(run_raising_tab_scenario())
check(
    'an exception from one tab does not keep events from the rest',
    received_by_open_tab == [1, 2],
    received_by_open_tab,
)


# ---- loop_watch: freezes and unclean restarts ----

loop_watch.BLOCK_S = 0.3
state_dir = tempfile.mkdtemp(prefix='naota-loopwatch-')


def frozen_here():
    # Plain blocking sleep: the loop cannot run anything while this is on the stack.
    time.sleep(0.9)


async def freeze_the_loop_once():
    loop_watch.start(state_dir=state_dir)
    await asyncio.sleep(0.3)
    frozen_here()
    await asyncio.sleep(0.6)
    return loop_watch.report()


watch_report = asyncio.run(freeze_the_loop_once())
incident = watch_report['incidents'][0] if watch_report['incidents'] else {}
check(
    'exactly one freeze is on record',
    watch_report['running'] and len(watch_report['incidents']) == 1,
    watch_report,
)
check(
    'the recorded stack points at the function that blocked',
    any('frozen_here' in frame for frame in incident.get('stack', [])),
    incident,
)
check(
    'the freeze is closed out with how long it lasted',
    incident.get('ended') and incident.get('seconds', 0) >= 0.5,
    incident,
)
check(
    'a first boot reports no unclean restart', watch_report['unclean_restarts'] == [], watch_report
)

# Fake a heartbeat left by a process that died without stopping cleanly.
heartbeat_path = os.path.join(state_dir, 'loop_beat.json')
with open(heartbeat_path, 'w', encoding='utf-8') as handle:
    json.dump({'pid': 999999, 'alive': 1700000000.0, 'clean': False}, handle)
loop_watch._note_restart(state_dir)
restarts = loop_watch.report()['unclean_restarts']
check(
    'booting after a crash logs the restart with the pid and last heartbeat',
    len(restarts) == 1
    and restarts[0]['last_alive'] == 1700000000.0
    and restarts[0]['pid'] == 999999,
    restarts,
)
loop_watch.stop()
loop_watch._note_restart(state_dir)
check(
    'stopping cleanly adds no new crash entry',
    len(loop_watch.report()['unclean_restarts']) == 1,
)


# ---- source pins ----

sdk_source = read_source('server/claude_sdk_engine.py')
check(
    'the SDK engine builds its options in a worker thread',
    'options = await asyncio.to_thread(self._options)' in sdk_source
    and 'options = self._options()' not in sdk_source,
)
main_source = read_source('server/main.py')
check(
    'the chat socket hands chat_runtime a hook that closes it',
    '_CHAT_RUNTIME.add_client(client_id, send_client, _drop_client)' in main_source,
)
check(
    'startup launches the watchdog and serves /health/loop',
    'loop_watch.start(state_dir=' in main_source and '@app.get("/health/loop")' in main_source,
)
app_source = read_source('dashboard/app.js')
check(
    'the dashboard re-dials a socket still CONNECTING',
    'SOCKET_OPEN_MS' in app_source
    and 'openSocket.readyState === WebSocket.CONNECTING' in app_source,
)
check(
    'the dashboard allows 20 seconds for a pong',
    'SOCKET_PONG_MS = 20000' in app_source,
)
for watched_file in ('server/loop_watch.py', 'server/chat_runtime.py'):
    body = read_source(watched_file)
    check(f'{watched_file} contains no long dash', '\u2014' not in body and '\u2013' not in body)

print()
print(f'FAIL - {len(failed_names)} check(s)' if failed_names else 'PASS - test_ket_noi_treo')
raise SystemExit(1 if failed_names else 0)
