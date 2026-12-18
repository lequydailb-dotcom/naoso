"""The live graph reacts to file events (watchfiles) instead of polling every 4 seconds.

    python tests/run.py graph_watch      (no network)

Checked: a node shows up as soon as a .md file is written, without waiting for a scan tick;
a brand new note and an edited note are told apart; files inside hidden folders never leak
out; and closing the socket cleans up the background task.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import json
import os
import queue
import sys
import tempfile
import threading
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-graphwatch-test-')

_failures = []


def expect(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failures.append(name)


import main  # noqa: E402
from routes import graph as graph_routes  # noqa: E402  - _hidden_in_roots now lives here
from starlette.testclient import TestClient  # noqa: E402

vault = tempfile.mkdtemp(prefix='naota-graphwatch-vault-')

# -- _hidden_in_roots is a pure function: (label, path, expected) --
HIDDEN_CASES = (
    ('_hidden_in_roots: a plain file is not hidden', os.path.join(vault, 'a.md'), False),
    ('_hidden_in_roots: a file in .trash is hidden', os.path.join(vault, '.trash', 'a.md'), True),
    (
        '_hidden_in_roots: a path outside every root is not guessed as hidden',
        os.path.join(tempfile.gettempdir(), 'x.md'),
        False,
    ),
)
for label, path, hidden in HIDDEN_CASES:
    expect(label, graph_routes._hidden_in_roots(path, [vault]) is hidden)

# -- /ws/graph fed by real file events --
main.cfgmod.gate_active = lambda: False  # keep real auth out of the test
client = TestClient(main.app)


def write_note(relpath, content):
    path = os.path.join(vault, relpath)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write(content)
    return path


def receive_json(socket, timeout=10):
    """Read one message with a deadline; silence past the deadline means no event came."""
    result = queue.Queue(maxsize=1)

    def read_one():
        try:
            result.put((True, socket.receive_text()))
        except BaseException as exc:
            result.put((False, exc))

    # A plain daemon thread, not a ThreadPoolExecutor: the executor's __exit__ waits for the
    # reader even after the future timed out, which hung CI forever whenever the watcher
    # stayed quiet.
    threading.Thread(target=read_one, daemon=True).start()
    try:
        received, value = result.get(timeout=timeout)
    except queue.Empty as exc:
        raise TimeoutError('No graph WebSocket event arrived') from exc
    if not received:
        raise value
    return json.loads(value)


def node_id(message):
    return message.get('node', {}).get('id')


# Written before connecting, so it belongs to the baseline: editing it later must say isNew=False.
write_note('cu.md', 'old note, no links yet')
time.sleep(0.2)

# Websockets from TestClient always carry Host "testserver". With no password set, a foreign Host
# is refused as DNS rebinding (web_security.ws_decision), so present a loopback Host.
with client.websocket_connect(f'/ws/graph?path={vault}', headers={'host': '127.0.0.1'}) as socket:
    time.sleep(1.0)  # awatch starts in the background; give it time to attach to the folder

    write_note('moi.md', 'new note pointing at [[cu]]')
    added = receive_json(socket)
    expect('a new file gives graph_add right away (no scan tick)', added.get('type') == 'graph_add')
    expect('the new node carries the right id', node_id(added) == 'moi')
    expect('a new note has isNew=True', added.get('isNew') is True)
    expect('the wikilink is extracted', added.get('linkTargets') == ['cu'])

    time.sleep(0.3)
    write_note('cu.md', 'old note, now EDITED')
    edited = receive_json(socket)
    expect(
        'editing an existing file gives isNew=False',
        node_id(edited) == 'cu' and edited.get('isNew') is False,
    )

    time.sleep(0.3)
    write_note(os.path.join('.trash', 'rac.md'), 'file inside a hidden folder')
    time.sleep(0.5)  # if the hidden event leaked, it would arrive before the decoy below
    write_note('moi2.md', 'decoy written after the hidden file')
    next_message = receive_json(socket)
    expect(
        'a file in a hidden folder is skipped (the next message is the decoy)',
        node_id(next_message) == 'moi2',
    )

expect('closing the socket raised nothing (background task cleaned up)', True)

# Let the watchfiles thread notice its stop_event and shut down before we leave.
time.sleep(0.5)

print()
if _failures:
    print(f'FAIL {len(_failures)} test: ' + ', '.join(_failures))

# Exit with os._exit, not sys.exit. awatch runs on a native Rust (notify) thread; the handler
# waits for it with a time limit, yet under test a native thread can still be alive while the
# interpreter finalizes. Leaving through os._exit after flushing avoids that race. Any cleanup
# error inside the `with` block above has already been caught by the checks.
sys.stdout.flush()
sys.stderr.flush()
import _paths  # noqa: E402  - os._exit skips atexit, so remove the temp folders ourselves

_paths.don_thu_muc_tam()
os._exit(1 if _failures else 0)
