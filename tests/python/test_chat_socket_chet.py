"""Socket chết mà không đóng: trang tự phát hiện và nối lại, không để "đang suy nghĩ" đếm mãi.

    python tests/run.py chat_socket_chet      (KHÔNG mạng)

Lỗi thật: ra lệnh xong Naota xử lý một lúc rồi đứng im, chip
"Naota đang suy nghĩ..." đếm tới 5 phút, phải gửi lại câu lệnh mới chạy tiếp.

Gốc: máy ngủ, đổi Wi-Fi, router rớt kết nối thì trình duyệt vẫn giữ WebSocket ở trạng thái OPEN
và không bao giờ gọi onclose. Lượt chat vẫn chạy xong trên server (job không thuộc socket), nhưng
câu trả lời không tới được trang. Bộ hồi sức cũ chỉ chạy khi tab bị ẩn quá 20 giây, mà máy ngủ
thường không phát sự kiện đó. Gửi lại câu lệnh "chữa" được chỉ vì lần ghi vào socket chết làm nó
lộ ra, rồi socket mới kéo về câu trả lời đã có sẵn.

Điều được ghim:
  1. Trang ghi mốc khung cuối cùng nhận được; im quá 30 giây thì gửi `ping`, 10 giây không có gì
     về thì bỏ socket đó (gỡ handler để onclose cũ không nối trùng) và nối socket mới.
  2. Server trả `pong` cho `ping` ngay trong vòng nhận, không đụng lượt đang chạy.
  3. `pong` không đi vào handleMessage.
  4. Nút Dừng luôn gửi thêm qua HTTP /stop: lệnh Dừng gửi vào socket chết là rơi mất.
  5. Socket mới chào "hello" mà phiên đang xem không còn chạy thì bỏ chip "đang suy nghĩ" còn sót.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import re
import sys

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

APP = (DASHBOARD / 'app.js').read_bytes().decode('utf-8')
MAIN = (SERVER / 'main.py').read_text(encoding='utf-8')

_fails = []


def check(name, cond, detail=''):
    print(('ok   ' if cond else 'FAIL ') + name + ('' if cond else f'  [{detail!r}]'))
    if not cond:
        _fails.append(name)


def fn(name):
    i = APP.index(f'function {name}(')
    j = APP.index('\n}\n', i)
    return APP[i:j]


# pong wait 10s -> 20s (a briefly busy server answers late), plus a 10s cap on a handshake stuck in CONNECTING.
check(
    'ngưỡng im 30 giây, chờ pong 20 giây, nối kẹt quá 10 giây thì thử lại',
    'const SOCKET_QUIET_MS = 30000,\n\tSOCKET_PONG_MS = 20000,\n\tSOCKET_OPEN_MS = 10000;' in APP,
)
check('kiểm socket theo nhịp', 'setInterval(probeSocket, 5000);' in APP)

conn = fn('dialSocket')
check(
    'mỗi khung nhận được đều dời mốc và xoá ping đang chờ',
    'lastFrameAt = Date.now();\n\t\tlastPingAt = 0;' in conn and 'chatSocket.onmessage' in conn,
)
check('pong không vào handleMessage', "if (pkt.type !== 'pong') onServerMessage(pkt);" in conn)

chk = fn('probeSocket')
check(
    'chỉ kiểm socket OPEN và tab đang hiện',
    'chatSocket.readyState !== WebSocket.OPEN' in chk and 'document.hidden' in chk,
)
check(
    'im quá ngưỡng thì gửi ping', 'pingServer();' in chk and 'nowTs - lastFrameAt < SOCKET_QUIET_MS' in chk
)
ping = fn('pingServer')
check(
    'ping now: only on an OPEN socket with no ping pending, marks the wait',
    'chatSocket.readyState !== WebSocket.OPEN || lastPingAt) return;' in ping
    and 'lastPingAt = Date.now();' in ping
    and "action: 'ping'" in ping,
)
check('ping không ai đáp thì bỏ socket', 'nowTs - lastPingAt > SOCKET_PONG_MS) discardDeadSocket()' in chk)

drop = fn('discardDeadSocket')
check(
    'bỏ socket cũ: gỡ handler để onclose cũ không nối trùng',
    'existing.onclose = null' in drop
    and 'existing.onmessage = null' in drop
    and drop.index('chatSocket = null') < drop.index('dialSocket()'),
)
check('bỏ socket cũ: báo đứt mạng rồi nối lại', 'showOffline(true)' in drop and 'dialSocket();' in drop)

stop = fn('stopTurn')
check(
    'Dừng luôn gửi thêm qua HTTP /stop',
    re.search(r"\n\tif \(chatId\) \{\s*\n(\s*//.*\n)*\s*fetch\('/stop'", stop) is not None
    and '} else if (chatId) {' not in stop,
)

i = APP.index("if (pkt.type === 'hello') {")
hello = APP[i : APP.index('flushOffline();', i)]
check(
    'hello: phiên đang xem không còn chạy thì bỏ chip còn sót',
    '!(turns[activeSid] && turns[activeSid].running)) clearActivity();' in hello
    and hello.index('(pkt.running || []).forEach') < hello.index('clearActivity()'),
)

i = MAIN.index('            if action == "ping":')
seg = MAIN[i : i + 400]
check(
    'server trả pong cho ping rồi đi tiếp vòng nhận',
    'await send_client({"type": "pong"})' in seg
    and 'continue' in seg
    and MAIN.index('            if action == "ping":')
    < MAIN.index('            if action == "stop":'),
)

print()
if _fails:
    print(f'ĐỎ {len(_fails)} mục: ' + ', '.join(_fails))
    sys.exit(1)
print('Tất cả xanh.')
