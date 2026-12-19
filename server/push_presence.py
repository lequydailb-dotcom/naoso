"""Chủ đang đọc chat nào ngay lúc này, trên BẤT KỲ thiết bị nào.

Chủ báo: "câu trả lời nào cũng làm điện thoại rung trong khi anh đang đọc nó trên máy tính; vừa nói
vừa chat thì rung liên tục". Phần kiểm im lặng trong dashboard/sw.js chỉ thấy các tab của CHÍNH thiết
bị nó, nên điện thoại không có tab Naota nào ở trước vẫn hiện mọi thông báo "Naota đã trả lời" mà
máy tính đang hiển thị rồi.

Vì vậy mỗi tab dashboard báo về đây nó đang hiện chat nào và chủ có đang ở trước nó không (tab đang
hiện, và cửa sổ đang được focus hay mới chạm trong hai phút; dashboard/push.js). Một push về một
chat (`quiet_if_visible` cùng `session_id`, webpush.gui_het) bị bỏ trên MỌI thiết bị khi có báo cáo
còn mới nói chat đó đang được đọc.

Chỉ trong bộ nhớ, không có file: khởi động lại thì quên hết tab, cùng lắm câu trả lời tiếp theo rung
một lần. Một báo cáo có giá trị `FRESH_S` giây; tab gửi nhịp đều khi đang hoạt động và báo "không hoạt
động" ngay khi bị ẩn, nên điện thoại bỏ túi tệ nhất cũng rung lại trong khoảng đó."""

from __future__ import annotations

import threading
import time

# Tab gửi nhịp 30 giây một lần khi hoạt động; lỡ hai nhịp là không còn tính.
FRESH_S = 75
# Trần của bảng: một loạt id tab giả không thể làm bộ nhớ phình mãi.
MAX_TABS = 200
SEEN_KEEP = 500

_LOCK = threading.Lock()
# id tab -> {"sid": id chat, "active": bool, "ts": thời điểm}
_TABS: dict = {}
# id chat -> lần cuối có tab báo đã đọc (push_policy: một push đã được đọc ở nơi khác)
_SEEN: dict = {}


def _keep_newest(table: dict, limit: int, stamp) -> None:
    """Bỏ các mục cũ nhất (theo `stamp`) cho tới khi bảng còn `limit` mục."""
    extra = len(table) - limit
    if extra > 0:
        for key in sorted(table, key=stamp)[:extra]:
            del table[key]


def _clean(now: float) -> None:
    stale = [key for key, entry in _TABS.items() if now - entry['ts'] > FRESH_S]
    for key in stale:
        del _TABS[key]
    _keep_newest(_TABS, MAX_TABS, lambda key: _TABS[key]['ts'])


def _now(now) -> float:
    return time.time() if now is None else now


def report(tab: str, session_id: str, active: bool, now: float = None) -> bool:
    """Một tab báo nó đang hiện chat nào và chủ có đang ở trước nó không. False khi id tab rỗng."""
    tab_id = str(tab or '').strip()[:64]
    if not tab_id:
        return False
    moment = _now(now)
    with _LOCK:
        _TABS[tab_id] = {'sid': str(session_id or '')[:128], 'active': bool(active), 'ts': moment}
        if active and session_id:
            _SEEN[str(session_id)[:128]] = moment
            _keep_newest(_SEEN, SEEN_KEEP, _SEEN.get)
        _clean(moment)
    return True


def watching(session_id: str, now: float = None) -> bool:
    """True khi có tab nào đó, trên thiết bị nào đó, đang hiện chat này và chủ đang ở trước nó."""
    wanted = str(session_id or '')
    if not wanted:
        return False
    moment = _now(now)
    with _LOCK:
        for entry in _TABS.values():
            if entry['active'] and entry['sid'] == wanted and moment - entry['ts'] <= FRESH_S:
                return True
    return False


def seen_after(session_id: str, ts: float) -> bool:
    """True khi có tab đã cho chủ xem chat này sau thời điểm `ts` (tính từ lúc server chạy)."""
    with _LOCK:
        last = _SEEN.get(str(session_id or ''), 0)
    return float(last) > float(ts or 0)


def reset() -> None:
    """Quên hết các tab (cho test)."""
    with _LOCK:
        _TABS.clear()
        _SEEN.clear()
