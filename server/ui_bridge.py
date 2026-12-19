"""Đường nối từ một TOOL chạy trong server sang DASHBOARD chạy trong trình duyệt.

Lý do có file này: Voice V1 (voice-call-spec, phụ lục A6) cho model mở trang, mở file, mở việc trên dashboard bằng
tool `naota_ui`. Tool chạy ở server, còn thứ cần bấm nằm trong trình duyệt, nên cần một đường qua
WebSocket `/ws` sẵn có và một chỗ CHỜ trình duyệt trả lời: model phải biết ngay trong lượt là "đã
mở" hay "không có tab nào đang mở", không phải đoán.

Một yêu cầu đi như sau:
    tool gọi request()       -> runtime.publish({"type": "ui_action", id, ...})
                                (mọi tab đang mở đều nhận, tab đúng phiên mới làm)
    trình duyệt gửi qua /ws  -> {"action": "ui_result", id, ok, detail}
    vòng nhận WS gọi resolve(id, ok, detail) -> future mà request() đang chờ có kết quả

Không import `main`: lúc khởi động main GẮN runtime vào đây (`attach`), còn plugin thì import module
này, giống `naota-task` import `tasks` rồi gọi `tasks.current()`.

Chờ tối đa 4 giây: dashboard là JS trong một tab, tab treo hay bị đóng giữa chừng thì không ai đáp,
và tool không được kéo lượt chat treo theo."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from typing import Any, Optional

TIMEOUT_S = 4.0

# ChatRuntime mà main.py gắn vào lúc khởi động; None khi máy chủ chưa sẵn sàng.
_runtime: Optional[Any] = None
# id yêu cầu -> future đang chờ trình duyệt trả lời.
_pending: dict[str, asyncio.Future] = {}


def attach(runtime: Any) -> None:
    """main.py gọi đúng một lần để đưa `_CHAT_RUNTIME` vào đây."""
    global _runtime
    _runtime = runtime


def has_clients() -> bool:
    """Đang có tab dashboard nào nối WebSocket không."""
    with contextlib.suppress(Exception):
        return bool(getattr(_runtime, '_clients', None))
    return False


def _failure(detail: str) -> dict:
    return {'ok': False, 'detail': detail}


def _action_frame(request_id: str, action, target, session_id, extra) -> dict:
    frame = dict(
        type='ui_action',
        id=request_id,
        action=str(action or ''),
        target=str(target or ''),
        session_id=str(session_id or ''),
    )
    # Trường thêm không được ghi đè trường chuẩn của khung tin.
    for key, value in (extra or {}).items():
        frame.setdefault(key, value)
    return frame


def _why_unreachable() -> str:
    """Lý do chưa gửi được yêu cầu nào tới dashboard, hoặc '' khi gửi được."""
    if _runtime is None:
        return 'cầu nối dashboard chưa sẵn sàng (máy chủ đang khởi động?)'
    return '' if has_clients() else 'không có dashboard nào đang mở để thực hiện'


async def request(
    action: str,
    target: str = '',
    session_id: str = '',
    extra: Optional[dict] = None,
    timeout: float = TIMEOUT_S,
) -> dict:
    """Nhờ dashboard làm một việc rồi chờ nó trả lời.

    Trả dict `{"ok": bool, "detail": str, ...}`. Không bao giờ ném lỗi ra ngoài: tool phải kể lại
    được mọi đường hỏng bằng một câu."""
    blocked = _why_unreachable()
    if blocked:
        return _failure(blocked)
    request_id = uuid.uuid4().hex[:12]
    answer = asyncio.get_running_loop().create_future()
    _pending[request_id] = answer
    try:
        await _runtime.publish(_action_frame(request_id, action, target, session_id, extra))
        return await asyncio.wait_for(answer, timeout=timeout)
    except asyncio.TimeoutError:
        return _failure(f'dashboard không phản hồi trong {timeout:g} giây')
    except Exception as err:  # pragma: no cover - phòng trường hợp writer lạ
        return _failure(f'{type(err).__name__}: {err}')
    finally:
        _pending.pop(request_id, None)


def resolve(rid: str, ok: bool, detail: str = '', **rest: Any) -> bool:
    """Vòng nhận WS gọi khi trình duyệt gửi `ui_result`. True nếu có ai đang chờ id này.

    Nhiều tab cùng nhận một `ui_action`; tab không phải phiên đó trả `skipped=True`, và câu trả lời
    đó KHÔNG được giải future (tab đúng phiên có thể đáp sau vài mili giây)."""
    waiting = _pending.get(str(rid or ''))
    answerable = waiting is not None and not waiting.done() and not rest.get('skipped')
    if answerable:
        outcome = {'ok': bool(ok), 'detail': str(detail or '')}
        outcome.update((key, value) for key, value in rest.items() if key not in outcome)
        waiting.set_result(outcome)
    return answerable


def pending_count() -> int:
    return len(_pending)
