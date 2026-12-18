"""Every graph socket on a folder shares a single OS file watcher.

    python tests/run.py graph_shared_watch      (no network)

Why: /health/loop kept listing graph.py _fs_watcher, four times and up to 2.74 s. watchfiles
creates its RustNotify while it holds the GIL, so even creating it on a side thread froze the
event loop, and each graph tab and each reconnect created another. The first socket now creates
the watcher, later sockets join it, and it stays alive for a while after the last one leaves.

Covered here: two sockets share one watcher and both see the change; a socket returning after
everyone left reuses the lingering watcher; the watcher stops when the linger time is over and
the next socket creates a new one; a folder nested in another is watched only once.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import queue
import sys
import tempfile
import threading
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-sharedwatch-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

_failures = []


def expect(name, cond, extra=''):
    detail = '  [' + str(extra) + ']' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        _failures.append(name)


import main  # noqa: E402
from routes import graph as graph_routes  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
import watchfiles  # noqa: E402

SETTLE_S = 0.3
LOCAL_HOST = {'host': '127.0.0.1'}


def check_nested_roots():
    outer = tempfile.mkdtemp(prefix='naota-sharedwatch-roots-')
    nested = os.path.join(outer, 'inner')
    # Same text prefix as `outer` but a different folder: it must not be folded into it.
    look_alike = outer + ' b'
    os.makedirs(nested)
    os.makedirs(look_alike)
    candidates = [
        nested,
        outer,
        look_alike,
        os.path.join(outer, 'missing'),
        '',
        None,
        outer + os.sep,
    ]
    roots = graph_routes._watch_roots(candidates)
    expect(
        'a root inside another root is dropped, a sibling with the same prefix is kept, missing ones are skipped',
        roots == [os.path.normpath(outer), os.path.normpath(look_alike)],
        roots,
    )


class FakeWatcher:
    """Replaces watchfiles.watch: records each creation, emits queued paths, stops on request."""

    def __init__(self):
        self.creations = []
        self.pending = queue.Queue()
        self.stopped = threading.Event()

    def __call__(self, *paths, stop_event=None, watch_filter=None, **kw):
        self.creations.append(paths)
        try:
            while not stop_event.is_set():
                try:
                    path = self.pending.get(timeout=0.05)
                except queue.Empty:
                    continue
                yield {(watchfiles.Change.added, path)}
        finally:
            self.stopped.set()


def receive_json(socket, timeout=10):
    """receive_text blocks forever on silence, so read it on a thread with a deadline."""
    inbox = queue.Queue(maxsize=1)
    threading.Thread(target=lambda: inbox.put(socket.receive_text()), daemon=True).start()
    return json.loads(inbox.get(timeout=timeout))


def node_id(message):
    return message.get('node', {}).get('id')


def main_checks():
    check_nested_roots()

    vault = tempfile.mkdtemp(prefix='naota-sharedwatch-vault-')
    vault_key = os.path.normpath(vault)
    watcher = FakeWatcher()
    watchfiles.watch = watcher
    main.cfgmod.gate_active = lambda: False
    client = TestClient(main.app)
    graph_url = f'/ws/graph?path={vault}'

    def connect():
        return client.websocket_connect(graph_url, headers=LOCAL_HOST)

    def add_note(name):
        """Write a note into the vault and let the fake watcher report it."""
        path = os.path.join(vault, name)
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write('note ' + name)
        watcher.pending.put(path)

    # Two sockets at once.
    with connect() as first_socket:
        with connect() as second_socket:
            time.sleep(SETTLE_S)
            expect(
                'two graph sockets on one folder build ONE watcher',
                len(watcher.creations) == 1,
                len(watcher.creations),
            )
            add_note('first.md')
            first_message = receive_json(first_socket)
            second_message = receive_json(second_socket)
            expect(
                'both sockets get the change',
                node_id(first_message) == 'first' and node_id(second_message) == 'first',
                (first_message, second_message),
            )
    time.sleep(SETTLE_S)
    expect(
        'the watcher keeps running after the last socket leaves (lingers)',
        not watcher.stopped.is_set() and vault_key in graph_routes._shared_watches,
    )

    # A socket coming back while the watcher lingers.
    with connect() as returning_socket:
        time.sleep(SETTLE_S)
        expect(
            'a socket that comes back joins the lingering watcher, no rebuild',
            len(watcher.creations) == 1,
            len(watcher.creations),
        )
        add_note('second.md')
        returned_message = receive_json(returning_socket)
        expect(
            'the socket that came back gets changes',
            node_id(returned_message) == 'second',
            returned_message,
        )
        graph_routes._WATCH_LINGER_S = 0
    for _ in range(60):
        if watcher.stopped.is_set():
            break
        time.sleep(0.05)
    expect('once the linger time runs out the watcher stops', watcher.stopped.is_set())
    time.sleep(0.2)
    expect(
        'a stopped watcher leaves the shared table',
        vault_key not in graph_routes._shared_watches,
        list(graph_routes._shared_watches),
    )

    # After the stop, a new socket needs a new watcher.
    graph_routes._WATCH_LINGER_S = 900
    with connect() as fresh_socket:
        time.sleep(SETTLE_S)
        expect(
            'after it stopped, the next socket builds a fresh watcher',
            len(watcher.creations) == 2,
            len(watcher.creations),
        )
        add_note('third.md')
        fresh_message = receive_json(fresh_socket)
        expect(
            'the fresh watcher delivers changes', node_id(fresh_message) == 'third', fresh_message
        )

    graph_source = (ROOT / 'server' / 'routes' / 'graph.py').read_text(encoding='utf-8')
    expect(
        'ws_graph no longer builds a watcher per socket',
        '_watch_join(roots, loop, queue)' in graph_source
        and 'watch(*live' not in graph_source
        and 'async def _fs_watcher' not in graph_source,
    )


main_checks()
print()
if _failures:
    print(f'FAIL {len(_failures)}: ' + ', '.join(_failures))
else:
    print('OK - test_graph_shared_watch: all pass')
sys.stdout.flush()
sys.stderr.flush()
import _paths  # noqa: E402  - os._exit skips atexit handlers, so remove the temp folders here

_paths.don_thu_muc_tam()
os._exit(1 if _failures else 0)
