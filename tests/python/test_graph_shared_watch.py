"""All graph sockets open on one folder share one OS file watcher.

    python tests/run.py graph_shared_watch      (no network)

Background: /health/loop kept naming graph.py _fs_watcher, four times, for as long as 2.74 s.
watchfiles builds its RustNotify while holding the GIL, so building it even on a side thread froze
the event loop, and every graph tab and every reconnect built one more. Now the first socket builds
the watcher, later sockets attach to it, and it lingers a while after the last socket goes.

What is checked: two sockets share a watcher and both receive the change; a socket that returns
after all left reuses the lingering watcher; when the linger runs out the watcher stops and the
next socket builds a new one; a folder inside another folder is watched once only.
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

problems = []


def expect(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        problems.append(label)


import main  # noqa: E402
from routes import graph as graph_routes  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
import watchfiles  # noqa: E402

PAUSE = 0.3
HEADERS = {'host': '127.0.0.1'}


def roots_are_deduplicated():
    top = tempfile.mkdtemp(prefix='naota-sharedwatch-roots-')
    child = os.path.join(top, 'inner')
    # Shares the text prefix of `top` yet is another folder, so it must survive on its own.
    sibling = top + ' b'
    for folder in (child, sibling):
        os.makedirs(folder)
    given = [child, top, sibling, os.path.join(top, 'missing'), '', None, top + os.sep]
    kept = graph_routes._watch_roots(given)
    expect(
        'a nested root is dropped, a same-prefix sibling stays, and missing roots are ignored',
        kept == [os.path.normpath(top), os.path.normpath(sibling)],
        kept,
    )


class StubWatch:
    """Stands in for watchfiles.watch: counts builds, yields queued paths, ends when asked to stop."""

    def __init__(self):
        self.creations = []
        self.pending = queue.Queue()
        self.stopped = threading.Event()

    def __call__(self, *paths, stop_event=None, watch_filter=None, **kw):
        self.creations.append(paths)
        try:
            while not stop_event.is_set():
                try:
                    changed = self.pending.get(timeout=0.05)
                except queue.Empty:
                    continue
                yield {(watchfiles.Change.added, changed)}
        finally:
            self.stopped.set()


def next_message(ws, timeout=10):
    """receive_text never returns on silence, so call it from a thread and wait with a deadline."""
    box = queue.Queue(maxsize=1)
    threading.Thread(target=lambda: box.put(ws.receive_text()), daemon=True).start()
    return json.loads(box.get(timeout=timeout))


def node_of(msg):
    return msg.get('node', {}).get('id')


def wait_until(flag, tries=60, step=0.05):
    for _ in range(tries):
        if flag.is_set():
            return
        time.sleep(step)


def run_all():
    roots_are_deduplicated()

    vault = tempfile.mkdtemp(prefix='naota-sharedwatch-vault-')
    key = os.path.normpath(vault)
    stub = StubWatch()
    watchfiles.watch = stub
    main.cfgmod.gate_active = lambda: False
    app = TestClient(main.app)

    def open_socket():
        return app.websocket_connect(f'/ws/graph?path={vault}', headers=HEADERS)

    def drop_note(name):
        """Create a note in the vault and have the stub watcher announce it."""
        target = os.path.join(vault, name)
        with open(target, 'w', encoding='utf-8') as fh:
            fh.write('note ' + name)
        stub.pending.put(target)

    def builds():
        return len(stub.creations)

    with open_socket() as left, open_socket() as right:
        time.sleep(PAUSE)
        expect('one folder with two graph sockets builds a SINGLE watcher', builds() == 1, builds())
        drop_note('first.md')
        got_left, got_right = next_message(left), next_message(right)
        expect(
            'the change reaches both sockets',
            node_of(got_left) == 'first' and node_of(got_right) == 'first',
            (got_left, got_right),
        )
    time.sleep(PAUSE)
    expect(
        'after the last socket closes the watcher lingers on',
        not stub.stopped.is_set() and key in graph_routes._shared_watches,
    )

    with open_socket() as back:
        time.sleep(PAUSE)
        expect(
            'a returning socket attaches to the lingering watcher without a rebuild',
            builds() == 1,
            builds(),
        )
        drop_note('second.md')
        got = next_message(back)
        expect('the returning socket receives changes', node_of(got) == 'second', got)
        graph_routes._WATCH_LINGER_S = 0
    wait_until(stub.stopped)
    expect('when the linger time is up the watcher stops', stub.stopped.is_set())
    time.sleep(0.2)
    expect(
        'a watcher that stopped is removed from the shared table',
        key not in graph_routes._shared_watches,
        list(graph_routes._shared_watches),
    )

    graph_routes._WATCH_LINGER_S = 900
    with open_socket() as newcomer:
        time.sleep(PAUSE)
        expect('once stopped, the following socket builds a new watcher', builds() == 2, builds())
        drop_note('third.md')
        got = next_message(newcomer)
        expect('the new watcher passes changes on', node_of(got) == 'third', got)

    source = (ROOT / 'server' / 'routes' / 'graph.py').read_text(encoding='utf-8')
    expect(
        'ws_graph stopped building one watcher per socket',
        '_watch_join(roots, loop, queue)' in source
        and 'watch(*live' not in source
        and 'async def _fs_watcher' not in source,
    )


run_all()
print()
if problems:
    print(f'FAIL {len(problems)}: ' + ', '.join(problems))
else:
    print('OK - test_graph_shared_watch: all pass')
sys.stdout.flush()
sys.stderr.flush()
import _paths  # noqa: E402  - os._exit bypasses atexit, so the temp folders are cleared here

_paths.don_thu_muc_tam()
os._exit(1 if problems else 0)
