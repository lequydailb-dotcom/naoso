"""Three places that /health/loop still caught freezing the event loop, now moved off it.

    python tests/run.py ba_cho_dung_vong      (no network)

What the /health/loop report still listed:
- graph.py `_fs_watcher`, three times for 3.08 s in all: awatch built its RustNotify (one OS watch
  per folder) on the loop every time the graph screen opened. The sync `watch` now builds and
  waits on a thread of its own and passes batches over to the loop.
- main.py `_load_community_announcements`, 1.82 s: httpx 0.27 builds a fresh SSL context (the
  whole certifi bundle) for each client, on whichever thread creates it. All default clients now
  share one context (ssl_shared.py), built on a worker thread during start-up.
- zalo_personal_channel `_parse_lines < watch_history < _history_turn`, 1.19 s: the history file
  was read and parsed on the loop after every Zalo read. That now happens on a worker thread
  (covered by test_zalo_history_catch_up.py)."""

from _paths import ROOT  # noqa: E402  (also puts server/ on sys.path)
import contextlib
import importlib.util
import json
import os
import queue
import sys
import tempfile
import threading
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-bachodung-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

failed = []


def check(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed.append(label)


def ssl_context_of(client):
    return client._transport._pool._ssl_context


# ---- part 1: one shared SSL context, so no call rebuilds it on the loop ----
import httpx  # noqa: E402
import ssl_shared  # noqa: E402

check('ssl_shared installs into the httpx in use', ssl_shared.install())
shared = ssl_context_of(httpx.AsyncClient())
check(
    'every default client uses the SAME SSL context',
    shared is ssl_context_of(httpx.AsyncClient(timeout=8))
    and shared is ssl_context_of(httpx.Client()),
)
unverified = ssl_context_of(httpx.AsyncClient(verify=False))
check(
    'verify=False keeps its own path and does not reuse the verifying context',
    unverified is not shared and unverified.verify_mode == 0,
)
check(
    'the shared context still verifies certificates',
    shared.verify_mode == 2 and shared.check_hostname,
)
if importlib.util.find_spec('h2'):
    check(
        'http2 keeps a context of its own',
        ssl_context_of(httpx.AsyncClient(http2=True)) is not shared,
    )
began = time.time()
burst = [httpx.AsyncClient() for _ in range(20)]
elapsed = time.time() - began
check(
    'twenty new clients rebuild no SSL context (under half a second)',
    elapsed < 0.5,
    round(elapsed, 3),
)
main_source = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
check(
    'main.py installs ssl_shared on import and warms it on a worker thread at start-up',
    'ssl_shared.install()' in main_source
    and 'await asyncio.to_thread(ssl_shared.warm)' in main_source,
)


# ---- part 2: the graph watcher lives on its own thread ----
import main  # noqa: E402
from routes import graph as graph_module  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import watchfiles  # noqa: E402

graph_source = (ROOT / 'server' / 'routes' / 'graph.py').read_text(encoding='utf-8')
check(
    'graph.py no longer calls awatch (RustNotify built on the loop)', 'awatch(' not in graph_source
)

watch_log = {}
vault = tempfile.mkdtemp(prefix='naota-bachodung-vault-')
new_note = os.path.join(vault, 'moi.md')


def slow_watch(*_paths, stop_event=None, watch_filter=None, **_options):
    """Replaces watchfiles.watch: takes a while to start (a big brain), then sees one new note."""
    watch_log['thread'] = threading.current_thread().name
    time.sleep(STARTUP_DELAY_S)
    with open(new_note, 'w', encoding='utf-8') as handle:
        handle.write('note mới')
    yield {(watchfiles.Change.added, new_note)}
    stop_event.wait()
    watch_log['stopped'] = True


watchfiles.watch = slow_watch
STARTUP_DELAY_S = 0.8

# The watcher is shared and normally lingers after its last socket closes (see
# test_graph_shared_watch.py). Zero here, so closing the screen stops it, which is checked below.
graph_module._WATCH_LINGER_S = 0
main.cfgmod.gate_active = lambda: False
http = TestClient(main.app)


def next_frame(socket, timeout=10):
    """receive_text blocks, so read on a helper thread and give up after `timeout`."""
    box = queue.Queue(maxsize=1)
    threading.Thread(target=lambda: box.put(socket.receive_text()), daemon=True).start()
    return json.loads(box.get(timeout=timeout))


with http.websocket_connect(f'/ws/graph?path={vault}', headers={'host': '127.0.0.1'}) as socket:
    began = time.time()
    reply = http.get('/brains')
    waited = time.time() - began
    check(
        'the server answers at once while the watcher is still starting',
        reply.status_code == 200 and waited < 0.6,
        (reply.status_code, round(waited, 3)),
    )
    frame = next_frame(socket)
    check(
        "the watcher thread's event reaches the browser",
        frame.get('type') == 'graph_add' and frame.get('node', {}).get('id') == 'moi',
        frame,
    )
check('the watcher runs on its own thread', watch_log.get('thread') == 'ws-graph-watch', watch_log)
deadline = time.time() + 3
while not watch_log.get('stopped') and time.time() < deadline:
    time.sleep(0.05)
check('closing the graph screen stops the watcher thread', watch_log.get('stopped') is True)


def finish(summary, exit_code):
    # os._exit skips the interpreter shutdown, which would otherwise wait on the server threads.
    print(summary, flush=True)
    os._exit(exit_code)


if failed:
    finish(f'\nFAIL {len(failed)}: ' + ', '.join(failed), 1)
finish('\nOK - test_ba_cho_dung_vong: all pass', 0)
