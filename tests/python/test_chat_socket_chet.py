"""A socket that dies silently is noticed by the page and replaced, so "thinking" never counts forever.

    python tests/run.py chat_socket_chet      (offline)

Seen in real use: after a command Naota worked for a while and then went quiet, the
"Naota đang suy nghĩ..." chip kept counting up to five minutes, and only sending the command again
got things moving.

Cause: when the computer sleeps, Wi-Fi changes or the router drops the line, the browser can keep
the WebSocket in the OPEN state and never fire onclose. The turn still finishes on the server (jobs
do not belong to a socket), but the answer has no way back to the page. The old recovery code only
ran after the tab had been hidden for over 20 seconds, which a sleeping machine usually never
reports. Resending "worked" only because writing into the dead socket finally exposed it, and the
replacement socket then fetched the answer that was already waiting.

Pinned by this file:
  1. The page timestamps the last frame it got. After 30 quiet seconds it sends `ping`; if nothing
     arrives within the pong wait it drops that socket (detaching its handlers so the stale onclose
     cannot reconnect a second time) and dials a new one.
  2. The server answers `ping` with `pong` inside the receive loop without touching a running turn.
  3. A `pong` never reaches handleMessage.
  4. Stop always also goes out over HTTP /stop, because a Stop written into a dead socket is lost.
  5. When the new socket's "hello" shows the open chat is no longer running, a leftover
     "thinking" chip is cleared.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import re
import sys

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

APP_JS = (DASHBOARD / 'app.js').read_bytes().decode('utf-8')
MAIN_PY = (SERVER / 'main.py').read_text(encoding='utf-8')
SERVER_PING_LINE = '            if action == "ping":'
SERVER_STOP_LINE = '            if action == "stop":'

failures = []


def check(name, cond, detail=''):
    if cond:
        print('ok   ' + name)
        return
    print('FAIL ' + name + f'  [{detail!r}]')
    failures.append(name)


def js_function(name):
    """Source of the top-level app.js function `name`, up to its closing brace."""
    begin = APP_JS.index(f'function {name}(')
    return APP_JS[begin : APP_JS.index('\n}\n', begin)]


def between(text, start_marker, end_marker):
    begin = text.index(start_marker)
    return text[begin : text.index(end_marker, begin)]


# --- timings. The pong wait went from 10 s to 20 s because a briefly busy server can answer late,
# and a handshake stuck in CONNECTING is retried after 10 s.
check(
    'quiet limit 30 s, pong wait 20 s, a stuck dial retried after 10 s',
    'const SOCKET_QUIET_MS = 30000,\n\tSOCKET_PONG_MS = 20000,\n\tSOCKET_OPEN_MS = 10000;'
    in APP_JS,
)
check('the socket is probed on a timer', 'setInterval(probeSocket, 5000);' in APP_JS)

# --- the page side of ping / pong
dial = js_function('dialSocket')
check(
    'every frame received moves the mark and clears a pending ping',
    'chatSocket.onmessage' in dial and 'lastFrameAt = Date.now();\n\t\tlastPingAt = 0;' in dial,
)
check(
    'a pong is kept out of handleMessage',
    "if (pkt.type !== 'pong') onServerMessage(pkt);" in dial,
)

probe = js_function('probeSocket')
check(
    'only an OPEN socket in a visible tab is probed',
    'document.hidden' in probe and 'chatSocket.readyState !== WebSocket.OPEN' in probe,
)
check(
    'a socket quiet past the limit is pinged',
    'nowTs - lastFrameAt < SOCKET_QUIET_MS' in probe and 'pingServer();' in probe,
)
ping = js_function('pingServer')
check(
    'ping now: only on an OPEN socket with no ping pending, marks the wait',
    'chatSocket.readyState !== WebSocket.OPEN || lastPingAt) return;' in ping
    and 'lastPingAt = Date.now();' in ping
    and "action: 'ping'" in ping,
)
check(
    'an unanswered ping drops the socket',
    'nowTs - lastPingAt > SOCKET_PONG_MS) discardDeadSocket()' in probe,
)

discard = js_function('discardDeadSocket')
check(
    'dropping the old socket detaches its handlers first',
    'existing.onclose = null' in discard
    and 'existing.onmessage = null' in discard
    and discard.index('chatSocket = null') < discard.index('dialSocket()'),
)
check(
    'dropping the old socket shows offline, then dials again',
    'showOffline(true)' in discard and 'dialSocket();' in discard,
)

# --- Stop and hello
stop = js_function('stopTurn')
stop_over_http = re.search(r"\n\tif \(chatId\) \{\s*\n(\s*//.*\n)*\s*fetch\('/stop'", stop)
check(
    'Stop always also goes over HTTP /stop',
    stop_over_http is not None and '} else if (chatId) {' not in stop,
)

on_hello = between(APP_JS, "if (pkt.type === 'hello') {", 'flushOffline();')
check(
    'hello: a leftover chip is cleared when the open chat is not running',
    '!(turns[activeSid] && turns[activeSid].running)) clearActivity();' in on_hello
    and on_hello.index('(pkt.running || []).forEach') < on_hello.index('clearActivity()'),
)

# --- the server side
ping_branch_at = MAIN_PY.index(SERVER_PING_LINE)
ping_branch = MAIN_PY[ping_branch_at : ping_branch_at + 400]
check(
    'the server answers ping with pong and keeps receiving',
    'await send_client({"type": "pong"})' in ping_branch
    and 'continue' in ping_branch
    and ping_branch_at < MAIN_PY.index(SERVER_STOP_LINE),
)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả xanh.')
