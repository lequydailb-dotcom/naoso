"""ChatGPT Live talks to one long-running Codex app-server (server/codex_realtime.py).

    python tests/run.py codex_realtime

Codex never really starts here: `popen_factory` hands back a pretend process that reads and
writes JSON-RPC lines. What must hold:
  - at start the client sends `initialize` (with capabilities.experimentalApi) and then
    `initialized`, and the command line turns on features.realtime_conversation, since Codex
    older than 0.159 ships with realtime switched off;
  - each reply is paired with its request by id, and a JSON-RPC error turns into an
    AppServerError carrying the message;
  - a request that the server sends to us (an approval, say) is refused straight away so the
    process is never left waiting;
  - a notification goes to the queue for its threadId, and one for an unknown thread is lost;
  - once the process dies, a waiting request raises, each queue receives an `_exit` marker,
    and get_app_server launches a fresh process.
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

failed = []

DELTA_METHOD = 'thread/realtime/transcript/delta'
CHATGPT_LINKED = {'model': {'openai_oauth': {'refresh_token': 'r'}}}


def check(label, passed) -> None:
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed.append(label)


def answer(request):
    """Replies the pretend Codex gives to one request line."""
    rid = request.get('id')
    kind = request.get('method')
    if kind == 'boom':
        return [{'id': rid, 'error': {'code': -32600, 'message': 'realtime bị từ chối ở thread'}}]
    results = {'initialize': {'userAgent': 'fake'}, 'thread/start': {'thread': {'id': 'th-1'}}}
    return [{'id': rid, 'result': results[kind]}] if kind in results else []


class PretendCodex:
    """Holds both pipe ends: lines written to stdin are recorded and answered on stdout."""

    def __init__(self, argv) -> None:
        self.argv = argv
        self.sent = []
        self.exit_code = None
        self.outbox = queue.Queue()
        self.stdin = self
        self.stdout = self

    # stdin side
    def write(self, chunk) -> None:
        for raw in filter(str.strip, chunk.splitlines()):
            parsed = json.loads(raw)
            self.sent.append(parsed)
            for reply in answer(parsed):
                self.push(reply)

    def flush(self) -> None:
        return None

    # stdout side: an empty string tells the reader the pipe closed
    def readline(self):
        item = self.outbox.get()
        return '' if item is None else json.dumps(item) + '\n'

    def push(self, message) -> None:
        self.outbox.put(message)

    # process side: the client only ever asks poll() and kill()
    def die(self) -> None:
        self.exit_code = 1
        self.outbox.put(None)

    kill = die

    def poll(self):
        return self.exit_code


spawned = []


def spawn(argv, **_kwargs):
    proc = PretendCodex(argv)
    spawned.append(proc)
    return proc


async def raised_by(awaitable):
    """The AppServerError the awaitable raises, or None when it finishes cleanly."""
    outcome = None
    try:
        await awaitable
    except codex_realtime.AppServerError as err:
        outcome = err
    return outcome


def patch(**names) -> None:
    for attr, value in names.items():
        setattr(codex_realtime, attr, value)


def transcript(thread, piece, role=None):
    params = {'threadId': thread, 'delta': piece}
    if role is not None:
        params['role'] = role
    return {'method': DELTA_METHOD, 'params': params}


async def live_server_checks() -> None:
    app = codex_realtime.AppServer('codex-fake', popen_factory=spawn)
    await app.ensure_started()
    proc = spawned[-1]

    check(
        'app-server chạy với cờ bật realtime trên dòng lệnh',
        proc.argv[1:] == ['-c', 'features.realtime_conversation=true', 'app-server'],
    )
    hello = proc.sent[0]
    caps = hello['params'].get('capabilities', {})
    check(
        'lệnh đầu là initialize, có experimentalApi',
        hello.get('method') == 'initialize' and caps.get('experimentalApi') is True,
    )
    notices = [m for m in proc.sent if m.get('method') == 'initialized' and 'id' not in m]
    check('sau initialize có thông báo initialized', len(notices) > 0)

    reply = await app.request('thread/start', {'ephemeral': True})
    check('kết quả trả về đúng theo id', reply.get('thread', {}).get('id') == 'th-1')
    err = await raised_by(app.request('boom', {}))
    check(
        'lỗi JSON-RPC thành AppServerError kèm lời lỗi', err is not None and 'realtime' in str(err)
    )

    inbox = app.subscribe('th-1')
    proc.push(transcript('th-1', 'chào', role='user'))
    proc.push(transcript('khac', 'x', role='user'))
    got = await asyncio.wait_for(inbox.get(), 2)
    check('thông báo của th-1 tới đúng hàng đợi', got['params']['delta'] == 'chào')
    await asyncio.sleep(0.06)
    check('thông báo của thread khác không lẫn vào', inbox.empty())

    approval = {'id': 99, 'method': 'item/commandExecution/requestApproval'}
    approval['params'] = {'threadId': 'th-1'}
    proc.push(approval)
    await asyncio.sleep(0.12)
    answered = [m for m in proc.sent if m.get('id') == 99]
    check(
        'server xin duyệt quyền thì bị từ chối ngay', len(answered) > 0 and 'error' in answered[0]
    )

    app.unsubscribe('th-1')
    proc.push(transcript('th-1', 'y'))
    await asyncio.sleep(0.06)
    check('bỏ đăng ký rồi thì không nhận thêm', inbox.empty())

    second = app.subscribe('th-2')
    pending = asyncio.ensure_future(app.request('im/lang', {}, timeout=5))
    await asyncio.sleep(0.06)
    proc.die()
    dead_err = await raised_by(asyncio.wait_for(pending, 2))
    check('process chết thì request đang chờ báo lỗi', dead_err is not None)
    marker = await asyncio.wait_for(second.get(), 2)
    check('hàng đợi được dấu _exit khi process chết', marker.get('method') == '_exit')
    check('process chết thì alive là False', app.alive is False)

    patch(_SERVER=app, _popen_factory=spawn, _find_cli=lambda: 'codex-fake')
    get_server = codex_realtime.get_app_server
    fresh = await get_server()
    check('bản cũ chết thì get_app_server mở process mới', fresh is not app and fresh.alive)
    again = await get_server()
    check('bản đang sống thì get_app_server giữ nguyên', again is fresh)
    patch(_SERVER=None, _find_cli=lambda: None)
    no_cli = await raised_by(get_server())
    check('thiếu Codex CLI thì có lỗi dễ đọc', no_cli is not None and 'Codex' in str(no_cli))


asyncio.run(live_server_checks())

# What the settings page shows as available.
patch(_find_cli=lambda: 'codex-fake')
verdict = codex_realtime.realtime_available(CHATGPT_LINKED)
check('Codex có sẵn và ChatGPT đã nối thì dùng được', verdict[0] is True)
patch(_codex_logged_in=lambda: False)
verdict = codex_realtime.realtime_available({'model': {}})
check('ChatGPT chưa nối thì không dùng được, lý do no_login', verdict == (False, 'no_login'))
patch(_find_cli=lambda: None)
verdict = codex_realtime.realtime_available(CHATGPT_LINKED)
check('không thấy Codex CLI thì lý do no_cli', verdict[0] is False and verdict[1] == 'no_cli')

# Among several installed CLIs the newest one at 0.153 or later is picked. When only older
# builds exist the reason is old_cli: OpenAI turned 0.147 away because it sent an extra
# session.model (measured).
rt = importlib.reload(codex_realtime)
builds = {'old.exe': (0, 147, 0), 'mid.exe': (0, 153, 4), 'new.exe': (0, 158, 0)}
rt._version_of = builds.__getitem__
rt._candidate_clis = lambda: list(builds)
check('lấy bản Codex mới nhất đạt yêu cầu', rt._find_cli() == 'new.exe')
rt._candidate_clis = lambda: ['old.exe']
picked = rt._find_cli()
check(
    'chỉ có Codex cũ thì None và lý do old_cli', picked is None and rt._LAST_CLI_REASON == 'old_cli'
)
usable, why = rt.realtime_available(CHATGPT_LINKED)
check('realtime_available trả lý do old_cli', usable is False and why == 'old_cli')
rt._candidate_clis = lambda: []
picked = rt._find_cli()
check('không có Codex nào thì lý do no_cli', picked is None and rt._LAST_CLI_REASON == 'no_cli')

if failed:
    print('\nFAIL:', len(failed), failed)
    raise SystemExit(1)
print('\nOK - codex realtime app-server')
