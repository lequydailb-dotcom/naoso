"""The live graph is driven by file EVENTS (watchfiles) instead of a 4 s poll.

Run with: python tests/run.py graph_watch    (no network)

Covered: a node appears AS SOON AS a .md file is written (no waiting for a scan tick), a new note
is told apart from an edited one, files inside hidden folders stay out, and disconnecting cleans
up the background task.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  (puts server/ on sys.path, see tests/python/_paths.py)
import json
import os
import queue
import sys
import tempfile
import threading
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-graphwatch-test-')

failed_checks = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


import main  # noqa: E402
from routes import graph as graph_routes  # noqa: E402  (_hidden_in_roots was moved here)
from starlette.testclient import TestClient  # noqa: E402

vault = tempfile.mkdtemp(prefix='naota-graphwatch-vault-')


def hidden(path):
    return graph_routes._hidden_in_roots(path, [vault])


# _hidden_in_roots is a pure function.
check(
    '_hidden_in_roots: an ordinary file is not hidden', hidden(os.path.join(vault, 'a.md')) is False
)
check(
    '_hidden_in_roots: a file inside .trash is hidden',
    hidden(os.path.join(vault, '.trash', 'a.md')) is True,
)
check(
    '_hidden_in_roots: a path outside the root is False (no guessing)',
    hidden(os.path.join(tempfile.gettempdir(), 'x.md')) is False,
)

# The /ws/graph endpoint, fed by real file events.
main.cfgmod.gate_active = lambda: False  # keep real auth out of this test
client = TestClient(main.app)


def write_note(relative_path, text):
    full_path = os.path.join(vault, relative_path)
    os.makedirs(os.path.dirname(full_path), exist_ok=True)
    with open(full_path, 'w', encoding='utf-8') as handle:
        handle.write(text)
    return full_path


def next_event(socket, timeout=10):
    """Wait for one JSON message, giving up after `timeout` seconds as "no event came".

    The read runs on a daemon thread fed into a queue. A ThreadPoolExecutor would not do: its
    __exit__ joins the reader even after Future.result() timed out, so CI hung forever whenever
    the watcher stayed silent.
    """
    outcome = queue.Queue(maxsize=1)

    def read_one():
        try:
            outcome.put((True, socket.receive_text()))
        except BaseException as error:
            outcome.put((False, error))

    threading.Thread(target=read_one, daemon=True).start()
    try:
        succeeded, payload = outcome.get(timeout=timeout)
    except queue.Empty as error:
        raise TimeoutError('Không nhận được sự kiện graph WebSocket') from error
    if not succeeded:
        raise payload
    return json.loads(payload)


def node_id(event):
    return event.get('node', {}).get('id')


# A file that exists BEFORE connecting is part of the baseline, so editing it must give isNew=False.
write_note('cu.md', 'note cũ, chưa có link')
time.sleep(0.2)

# Send a loopback Host. TestClient puts "testserver" on websocket requests, and without a password
# web_security.ws_decision treats any non-local Host as DNS rebinding and refuses it.
with client.websocket_connect(f'/ws/graph?path={vault}', headers={'host': '127.0.0.1'}) as socket:
    time.sleep(1.0)  # give the background awatch time to attach to the folder

    write_note('moi.md', 'note mới trỏ [[cu]]')
    event = next_event(socket)
    check('a new file yields graph_add right away (no scan tick)', event.get('type') == 'graph_add')
    check('the new node has the right id', node_id(event) == 'moi')
    check('a new note carries isNew=True', event.get('isNew') is True)
    check('the wikilink is extracted', event.get('linkTargets') == ['cu'])

    time.sleep(0.3)
    write_note('cu.md', 'note cũ vừa được SỬA')
    event = next_event(socket)
    check(
        'editing an existing file gives isNew=False',
        node_id(event) == 'cu' and event.get('isNew') is False,
    )

    time.sleep(0.3)
    write_note(os.path.join('.trash', 'rac.md'), 'file trong thư mục ẩn')
    time.sleep(0.5)  # let a hidden-file event (if it leaked) arrive before the bait file
    write_note('moi2.md', 'file mồi sau file ẩn')
    event = next_event(socket)
    check(
        'a file in a hidden folder is skipped (the next message is the bait)',
        node_id(event) == 'moi2',
    )

check('disconnecting raised nothing (background task cleaned up)', True)

# Give the watchfiles background thread time to notice stop_event and shut down before we exit.
time.sleep(0.5)

print()
if failed_checks:
    print(f'FAIL {len(failed_checks)} test: ' + ', '.join(failed_checks))

# os._exit instead of sys.exit: watchfiles' awatch runs on a native Rust (notify) thread. The
# handler waits for the watcher with a time limit, but under test a native thread can still be
# alive while the interpreter finalizes. Exiting this way after flushing the results sidesteps
# that race; a WebSocket cleanup error inside the with block above is still caught as usual.
sys.stdout.flush()
sys.stderr.flush()
import _paths  # noqa: E402  (os._exit skips atexit, so remove the temp folders by hand first)

_paths.don_thu_muc_tam()
os._exit(1 if failed_checks else 0)
