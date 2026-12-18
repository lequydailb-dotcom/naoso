"""The three spots that /health/loop still showed freezing the event loop, moved off it.

    python tests/run.py ba_cho_dung_vong      (no network)

The three remaining loop stalls from a /health/loop report:
- graph.py `_fs_watcher`, 3 times, 3.08 s: awatch built its RustNotify (one OS watch per folder) on
  the loop each time the graph screen opened. Now the sync `watch` builds and waits on its own
  thread and hands batches to the loop.
- main.py `_load_community_announcements`, 1.82 s: httpx 0.27 builds a new SSL context (the whole
  certifi bundle) for every client, on the thread that creates it. Now every default client shares
  one context (ssl_shared.py), built on a worker thread at start-up.
- zalo_personal_channel `_parse_lines < watch_history < _history_turn`, 1.19 s: the history file
  was read and parsed on the loop after each Zalo read. Now on a worker thread (checked in
  test_zalo_history_catch_up.py)."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import queue
import sys
import tempfile
import threading
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-bachodung-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

_failures = []


def record(label, passed, extra=''):
    print(
        ('ok   ' if passed else 'FAIL ')
        + label
        + (('  [' + str(extra) + ']') if extra and not passed else '')
    )
    if not passed:
        _failures.append(label)


# Part 1: a shared SSL context, so each call does not rebuild one on the event loop.
import httpx  # noqa: E402
import ssl_shared  # noqa: E402

record('ssl_shared cài được vào httpx đang dùng', ssl_shared.install())
a, b, c = httpx.AsyncClient(), httpx.AsyncClient(timeout=8), httpx.Client()
ssl_ctx = a._transport._pool._ssl_context
record(
    'mọi client mặc định dùng chung MỘT bối cảnh SSL',
    ssl_ctx is b._transport._pool._ssl_context and ssl_ctx is c._transport._pool._ssl_context,
)
verify_off = httpx.AsyncClient(verify=False)
record(
    'verify=False vẫn đi đường riêng, không dùng chung bối cảnh kiểm chứng chỉ',
    verify_off._transport._pool._ssl_context is not ssl_ctx
    and verify_off._transport._pool._ssl_context.verify_mode == 0,
)
record('bối cảnh chung vẫn kiểm chứng chỉ', ssl_ctx.verify_mode == 2 and ssl_ctx.check_hostname)
http2_client = (
    httpx.AsyncClient(http2=True) if __import__('importlib').util.find_spec('h2') else None
)
if http2_client is not None:
    record(
        'http2 có bối cảnh riêng của nó', http2_client._transport._pool._ssl_context is not ssl_ctx
    )
started = time.time()
for _ in range(20):
    httpx.AsyncClient()
record(
    'tạo 20 client không dựng lại bối cảnh SSL (dưới 0,5 giây)',
    time.time() - started < 0.5,
    round(time.time() - started, 3),
)
main_src = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
record(
    'main.py cài ssl_shared ngay khi nạp và dựng sẵn trên luồng nền lúc khởi động',
    'ssl_shared.install()' in main_src and 'await asyncio.to_thread(ssl_shared.warm)' in main_src,
)


# Part 2: the graph watcher runs on its own thread.
import main  # noqa: E402
from routes import graph as graph_routes  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
import watchfiles  # noqa: E402

gsrc = (ROOT / 'server' / 'routes' / 'graph.py').read_text(encoding='utf-8')
record('graph.py không còn awatch (RustNotify dựng trên event loop)', 'awatch(' not in gsrc)

observed = {}
vault_dir = tempfile.mkdtemp(prefix='naota-bachodung-vault-')
note_path = os.path.join(vault_dir, 'moi.md')


# Stands in for watchfiles.watch: slow to start (a big brain), then reports one new note.
def fake_watch(*paths, stop_event=None, watch_filter=None, **kw):
    observed['thread'] = threading.current_thread().name
    time.sleep(0.8)
    with open(note_path, 'w', encoding='utf-8') as f:
        f.write('note mới')
    yield {(watchfiles.Change.added, note_path)}
    while not stop_event.is_set():
        time.sleep(0.05)
    observed['stopped'] = True


watchfiles.watch = fake_watch


# The watcher is shared and lingers after its last socket (see test_graph_shared_watch.py); 0 here so
# closing the screen still stops it, as checked below.
graph_routes._WATCH_LINGER_S = 0
main.cfgmod.gate_active = lambda: False
client = TestClient(main.app)


def recv(sock, timeout=10):
    inbox = queue.Queue(maxsize=1)
    threading.Thread(target=lambda: inbox.put(sock.receive_text()), daemon=True).start()
    return json.loads(inbox.get(timeout=timeout))


with client.websocket_connect(f'/ws/graph?path={vault_dir}', headers={'host': '127.0.0.1'}) as sock:
    started = time.time()
    resp = client.get('/brains')
    record(
        'trong lúc bộ theo dõi đang dựng, server vẫn trả lời ngay',
        resp.status_code == 200 and time.time() - started < 0.6,
        (resp.status_code, round(time.time() - started, 3)),
    )
    frame = recv(sock)
    record(
        'sự kiện từ luồng theo dõi tới được trình duyệt',
        frame.get('type') == 'graph_add' and frame.get('node', {}).get('id') == 'moi',
        frame,
    )
record(
    'bộ theo dõi chạy trên luồng riêng của nó', observed.get('thread') == 'ws-graph-watch', observed
)
for _ in range(60):
    if observed.get('stopped'):
        break
    time.sleep(0.05)
record('đóng màn đồ thị thì luồng theo dõi dừng', observed.get('stopped') is True)

if _failures:
    print(f'\nFAIL {len(_failures)}: ' + ', '.join(_failures))
    sys.stdout.flush()
    os._exit(1)
print('\nOK - test_ba_cho_dung_vong: all pass')
sys.stdout.flush()
os._exit(0)
