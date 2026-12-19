"""Middleware nén gzip những câu trả lời API gửi đi TRỌN MỘT LẦN.

Lý do: Naota thường chạy trên VPS còn trình duyệt ở xa. Khi thử một bộ não 2000 note, `/graph` trả
989 KB JSON không nén, đường 8 Mbps mất 1,5 giây chỉ để tải, nén gzip thì còn 62 KB. Các danh sách
khác (hội thoại, file, ký ức, việc) cũng đi trần như thế, vì trước đó chỉ `/static/` được nén (xem
`_NenTinh` trong main.py).

Không dùng GZipMiddleware cho mọi đường vì nó gom hết response streaming rồi mới trả một lần, khiến
luồng chat (text/event-stream) chỉ hiện ra khi đã xong. Ở đây chỉ nén khi cả câu trả lời nằm trong
MỘT tin ASGI (`more_body` false): JSONResponse, HTMLResponse, PlainTextResponse, file nhỏ. Mẩu đầu
của StreamingResponse luôn có `more_body: true`, nên nó đi qua nguyên vẹn từng mẩu như cũ; kiểu
`text/event-stream` còn không bị giữ tin mở đầu lại chút nào.

Phải đặt ở LỚP TRONG CÙNG (add_middleware TRƯỚC mọi middleware khác): các middleware
`@app.middleware("http")` biến response thành stream, đứng sau chúng thì không còn câu trả lời nào
là một cục nữa."""

from __future__ import annotations

import asyncio
import gzip

# Nhỏ hơn một gói TCP thì nén chẳng được lợi gì.
MIN_SIZE = 1400
# Thân từ cỡ này trở lên thì nén trên luồng phụ cho vòng sự kiện khỏi bị chặn.
OFF_LOOP_SIZE = 64 * 1024

_COMPRESSIBLE_TYPES = frozenset(
    {
        'application/json',
        'application/javascript',
        'application/xml',
        'image/svg+xml',
        'text/css',
        'text/csv',
        'text/html',
        'text/javascript',
        'text/markdown',
        'text/plain',
        'text/xml',
    }
)


def _find_header(headers, wanted: bytes) -> bytes:
    """Giá trị header đầu tiên tên `wanted` (so chữ thường), không có thì b''."""
    return next((value for key, value in headers if key.lower() == wanted), b'')


def nen_duoc(content_type: bytes) -> bool:
    """Kiểu nội dung này có đáng nén không (bỏ phần tham số sau dấu chấm phẩy)."""
    media = content_type.partition(b';')[0].strip().lower()
    return media.decode('latin-1') in _COMPRESSIBLE_TYPES


def _start_allows_gzip(start: dict) -> bool:
    """Tin mở đầu cho phép nén: mã 2xx (trừ 204, 206), chưa nén sẵn, kiểu nội dung nén được."""
    status = start.get('status', 200)
    if not 200 <= status < 300 or status in (204, 206):
        return False
    headers = start.get('headers') or []
    if _find_header(headers, b'content-encoding'):
        return False
    return nen_duoc(_find_header(headers, b'content-type'))


def _gzip_headers(start: dict, packed_size: int) -> list:
    """Header của câu trả lời đã nén: thay content-length, thêm Accept-Encoding vào vary."""
    original = start.get('headers') or []
    kept = [
        (key, value) for key, value in original if key.lower() not in (b'content-length', b'vary')
    ]
    earlier_vary = _find_header(original, b'vary')
    vary = earlier_vary + b', Accept-Encoding' if earlier_vary else b'Accept-Encoding'
    kept.append((b'content-encoding', b'gzip'))
    kept.append((b'content-length', str(packed_size).encode()))
    kept.append((b'vary', vary))
    return kept


class NenPhanHoi:
    def __init__(
        self, app, minimum_size: int = MIN_SIZE, level: int = 5, skip_prefixes=('/static/',)
    ):
        self.app = app
        self.minimum_size = minimum_size
        self.level = level
        self.skip_prefixes = tuple(skip_prefixes)

    def _should_try(self, scope) -> bool:
        if scope.get('type') != 'http' or scope.get('method') == 'HEAD':
            return False
        if scope.get('path', '').startswith(self.skip_prefixes):
            return False
        accepted = _find_header(scope.get('headers') or [], b'accept-encoding')
        return b'gzip' in accepted.lower()

    async def _pack(self, body: bytes) -> bytes:
        # Thân lớn (đồ thị não 2000 note cỡ 1 MB) nén trên luồng phụ chứ không trên vòng sự kiện,
        # nơi nó từng chặn mọi request khác; zlib nhả GIL khi chạy.
        if len(body) < OFF_LOOP_SIZE:
            return gzip.compress(body, self.level)
        return await asyncio.to_thread(gzip.compress, body, self.level)

    def _gzip_sender(self, send):
        """Bọc `send`: giữ tin mở đầu lại cho tới khi biết thân có đến trọn một lần không."""
        held = None  # tin mở đầu đang giữ
        decided = False  # đã chọn xong (nén hay cho đi thẳng); sau đó chỉ chuyển tiếp

        async def route(message) -> list:
            nonlocal held, decided
            if decided:
                return [message]
            kind = message['type']
            if kind == 'http.response.start':
                if _start_allows_gzip(message):
                    held = message
                    return []
                decided = True
                return [message]
            if kind != 'http.response.body' or held is None:
                return [message]
            decided = True
            body = message.get('body', b'')
            if message.get('more_body', False) or len(body) < self.minimum_size:
                return [held, message]
            packed = await self._pack(body)
            return [
                dict(held, headers=_gzip_headers(held, len(packed))),
                {'type': 'http.response.body', 'body': packed, 'more_body': False},
            ]

        async def relay(message):
            for outgoing in await route(message):
                await send(outgoing)

        return relay

    async def __call__(self, scope, receive, send):
        sender = self._gzip_sender(send) if self._should_try(scope) else send
        await self.app(scope, receive, sender)
