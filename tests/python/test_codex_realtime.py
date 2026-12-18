"""Long-lived Codex app-server behind ChatGPT Live (server/codex_realtime.py).

    python tests/run.py codex_realtime

No real Codex runs: `popen_factory` builds a fake process speaking JSON-RPC over
stdin/stdout. Pinned:
  - start-up sends `initialize` with capabilities.experimentalApi, then `initialized`, and
    passes features.realtime_conversation on the command line (Codex before 0.159 ships
    with realtime off);
  - responses are matched by id, and a JSON-RPC error becomes AppServerError with its text;
  - requests coming from the server (approvals and so on) are refused at once, so the
    process never hangs;
  - notifications are routed to the queue of their threadId; unknown threads are dropped;
  - when the process dies, a pending request raises, queues get an `_exit` marker, and
    get_app_server starts a new one.
"""

import _paths  # noqa: F401
import asyncio
import importlib
import json
import os
import queue
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-codexrt-'))

import codex_realtime  # noqa: E402

_fails = []

TRANSCRIPT_DELTA = 'thread/realtime/transcript/delta'
SIGNED_IN = {'model': {'openai_oauth': {'refresh_token': 'r'}}}


def check(name, cond) -> None:
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


class _StdinPipe:
    """Decodes each JSON line the client writes and lets the fake process answer it."""

    def __init__(self, process) -> None:
        self._process = process

    def write(self, msg) -> None:
        for line in msg.splitlines():
            if not line.strip():
                continue
            request = json.loads(line)
            self._process.sent.append(request)
            for reply in self._process._handler(request) or ():
                self._process.emit(reply)

    def flush(self) -> None:
        return None


class _StdoutPipe:
    def __init__(self, process) -> None:
        self._process = process

    def readline(self):
        message = self._process._out.get()
        return '' if message is None else json.dumps(message) + '\n'


class FakeProc:
    """Stand-in Codex process; `handler` decides the replies to each request."""

    def __init__(self, argv, handler) -> None:
        self.argv = argv
        self._handler = handler
        self.sent = []
        self.returncode = None
        self._out = queue.Queue()
        self.stdin = _StdinPipe(self)
        self.stdout = _StdoutPipe(self)

    def emit(self, msg) -> None:
        self._out.put(msg)

    def die(self) -> None:
        self.returncode = 1
        self._out.put(None)

    def poll(self):
        return self.returncode

    def kill(self) -> None:
        self.die()

    def wait(self, timeout=None):
        return self.returncode


def default_handler(msg):
    method = msg.get('method')
    if method == 'initialize':
        return [{'id': msg['id'], 'result': {'userAgent': 'fake'}}]
    if method == 'thread/start':
        return [{'id': msg['id'], 'result': {'thread': {'id': 'th-1'}}}]
    if method == 'boom':
        failure = {'code': -32600, 'message': 'thread không hỗ trợ realtime'}
        return [{'id': msg['id'], 'error': failure}]
    return []


launched = []


def factory(argv, **kw):
    process = FakeProc(argv, default_handler)
    launched.append(process)
    return process


async def app_server_error(awaitable):
    """Await and return the AppServerError raised, or None if it completed normally."""
    try:
        await awaitable
    except codex_realtime.AppServerError as exc:
        return exc
    return None


def delta(thread_id, text, role=None):
    params = {'threadId': thread_id, 'delta': text}
    if role:
        params['role'] = role
    return {'method': TRANSCRIPT_DELTA, 'params': params}


async def main() -> None:
    server = codex_realtime.AppServer('codex-fake', popen_factory=factory)
    await server.ensure_started()
    process = launched[-1]

    # Start-up handshake.
    check(
        'dòng lệnh bật cờ realtime và chạy app-server',
        process.argv[1:] == ['-c', 'features.realtime_conversation=true', 'app-server'],
    )
    first_request = process.sent[0]
    check(
        'initialize có capabilities.experimentalApi',
        first_request.get('method') == 'initialize'
        and first_request['params'].get('capabilities', {}).get('experimentalApi') is True,
    )
    check(
        'gửi thông báo initialized sau initialize',
        any(sent.get('method') == 'initialized' and 'id' not in sent for sent in process.sent),
    )

    # Request/response matching and error mapping.
    started = await server.request('thread/start', {'ephemeral': True})
    check('request trả result khớp id', started.get('thread', {}).get('id') == 'th-1')
    rpc_error = await app_server_error(server.request('boom', {}))
    check(
        'lỗi JSON-RPC thành AppServerError mang câu lỗi',
        rpc_error is not None and 'realtime' in str(rpc_error),
    )

    # Notification routing by thread.
    thread_one = server.subscribe('th-1')
    process.emit(delta('th-1', 'chào', role='user'))
    process.emit(delta('khac', 'x', role='user'))
    received = await asyncio.wait_for(thread_one.get(), 2)
    check('thông báo đúng thread vào đúng hàng đợi', received['params']['delta'] == 'chào')
    await asyncio.sleep(0.06)
    check('thông báo thread khác không lọt vào', thread_one.empty())

    # A server-initiated approval request is answered with an error right away.
    process.emit(
        {
            'id': 99,
            'method': 'item/commandExecution/requestApproval',
            'params': {'threadId': 'th-1'},
        }
    )
    await asyncio.sleep(0.12)
    replies_to_99 = [sent for sent in process.sent if sent.get('id') == 99]
    check(
        'yêu cầu duyệt quyền từ server bị từ chối',
        bool(replies_to_99) and 'error' in replies_to_99[0],
    )

    server.unsubscribe('th-1')
    process.emit(delta('th-1', 'y'))
    await asyncio.sleep(0.06)
    check('huỷ đăng ký thì không nhận nữa', thread_one.empty())

    # The process dies while a request is waiting.
    thread_two = server.subscribe('th-2')
    waiting = asyncio.ensure_future(server.request('im/lang', {}, timeout=5))
    await asyncio.sleep(0.06)
    process.die()
    death_error = await app_server_error(asyncio.wait_for(waiting, 2))
    check('tiến trình chết thì request đang chờ ném lỗi', death_error is not None)
    exit_marker = await asyncio.wait_for(thread_two.get(), 2)
    check('hàng đợi nhận dấu _exit khi tiến trình chết', exit_marker.get('method') == '_exit')
    check('alive = False sau khi chết', server.alive is False)

    # The shared accessor replaces a dead server and reuses a live one.
    codex_realtime._SERVER = server
    codex_realtime._popen_factory = factory
    codex_realtime._find_cli = lambda: 'codex-fake'
    replacement = await codex_realtime.get_app_server()
    check(
        'get_app_server dựng lại tiến trình mới khi bản cũ chết',
        replacement is not server and replacement.alive,
    )
    check(
        'get_app_server dùng lại bản đang sống',
        await codex_realtime.get_app_server() is replacement,
    )
    codex_realtime._SERVER = None
    codex_realtime._find_cli = lambda: None
    missing_cli = await app_server_error(codex_realtime.get_app_server())
    check(
        'không có Codex CLI thì báo lỗi dễ hiểu',
        missing_cli is not None and 'Codex' in str(missing_cli),
    )


asyncio.run(main())

# Availability for the settings page.
codex_realtime._find_cli = lambda: 'codex-fake'
usable, reason = codex_realtime.realtime_available(SIGNED_IN)
check('có Codex và đã nối ChatGPT -> dùng được', usable is True)
codex_realtime._codex_logged_in = lambda: False
usable, reason = codex_realtime.realtime_available({'model': {}})
check(
    'chưa nối ChatGPT -> không dùng được, lý do no_login', usable is False and reason == 'no_login'
)
codex_realtime._find_cli = lambda: None
usable, reason = codex_realtime.realtime_available(SIGNED_IN)
check('không có Codex CLI -> lý do no_cli', usable is False and reason == 'no_cli')

# Choosing among installed CLIs: the NEWEST one at 0.153 or above wins; with only older
# builds the reason is old_cli (0.147 was refused by OpenAI for sending an extra
# session.model, measured).
fresh_module = importlib.reload(codex_realtime)
versions = {'old.exe': (0, 147, 0), 'mid.exe': (0, 153, 4), 'new.exe': (0, 158, 0)}
fresh_module._candidate_clis = lambda: ['old.exe', 'mid.exe', 'new.exe']
fresh_module._version_of = lambda path: versions[path]
check('chọn bản Codex mới nhất đủ điều kiện', fresh_module._find_cli() == 'new.exe')
fresh_module._candidate_clis = lambda: ['old.exe']
check(
    'chỉ có Codex cũ -> None, lý do old_cli',
    fresh_module._find_cli() is None and fresh_module._LAST_CLI_REASON == 'old_cli',
)
usable, reason = fresh_module.realtime_available(SIGNED_IN)
check('realtime_available báo old_cli', usable is False and reason == 'old_cli')
fresh_module._candidate_clis = lambda: []
check(
    'không có Codex nào -> lý do no_cli',
    fresh_module._find_cli() is None and fresh_module._LAST_CLI_REASON == 'no_cli',
)

if _fails:
    print('\nFAIL:', len(_fails), _fails)
    raise SystemExit(1)
print('\nOK - codex realtime app-server')
