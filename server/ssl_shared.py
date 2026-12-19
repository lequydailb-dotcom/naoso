"""ssl_shared.py: một SSL context dùng chung cho mọi client httpx server tạo ra.

Vì sao. httpx 0.27 dựng một SSL context MỚI cho TỪNG client: `ssl.create_default_context()` cộng với
nạp cả bộ certifi, tất cả chạy trên luồng tạo client. Server tạo client ở khoảng 130 chỗ, phần lớn
nằm trong code `async def`, nên việc đó chạy trên event loop. Trên VPS của chủ, lúc GIL bận, một lần
như thế làm mọi request đứng 1,8 giây (/health/loop: main.py `_load_community_announcements`, bên
trong `httpx.AsyncClient(timeout=8)` -> `create_ssl_context`).

Làm gì. `install()` bọc `create_ssl_context` của httpx để trường hợp MẶC ĐỊNH (verify=True, không có
chứng chỉ client), cũng là cách gần như mọi chỗ gọi dùng, trả về một context dựng một lần rồi dùng
chung. Chính httpx khuyên dùng lại context; một `ssl.SSLContext` chia sẻ an toàn giữa các kết nối và
luồng. Mọi trường hợp khác (verify=False, đường dẫn CA hay context riêng, chứng chỉ client) chuyển
nguyên cho httpx. Khoá gồm trust_env, http2 và hai biến SSL_CERT_FILE / SSL_CERT_DIR, nên đổi cái
nào cũng ra context riêng. `warm()` dựng sẵn context chung, được gọi trên luồng phụ lúc khởi động để
cả client đầu tiên cũng không phải trả giá trên loop.

Nếu httpx đổi phần bên trong (không thấy hàm cần bọc, hay chữ ký của nó đổi), `install()` không làm
gì và httpx vẫn chạy như cũ."""

from __future__ import annotations

import os
import threading

_contexts: dict = {}
_build_lock = threading.Lock()
_state = {'installed': False}
_MARK = '_naota_shared'


def _key(trust_env, http2):
    env = os.environ
    return bool(trust_env), bool(http2), env.get('SSL_CERT_FILE'), env.get('SSL_CERT_DIR')


def _shared_context(build, trust_env, http2):
    """Context chung cho khoá này; chỉ dựng khi chưa có, và chỉ một luồng dựng."""
    key = _key(trust_env, http2)
    cached = _contexts.get(key)
    if cached is not None:
        return cached
    with _build_lock:
        if key not in _contexts:
            _contexts[key] = build(cert=None, verify=True, trust_env=trust_env, http2=http2)
        return _contexts[key]


def install() -> bool:
    """Bọc hàm dựng context của httpx một lần. True khi context chung đang được dùng."""
    if _state['installed']:
        return True
    try:
        from httpx import _config as httpx_config
        from httpx._transports import default as httpx_default
    except Exception:  # noqa: BLE001
        return False
    upstream = getattr(httpx_default, 'create_ssl_context', None)
    if upstream is None:
        return False
    if getattr(upstream, _MARK, False):
        return True

    def create_ssl_context(cert=None, verify=True, trust_env=True, http2=False, *args, **kwargs):
        default_case = cert is None and verify is True and not args and not kwargs
        if not default_case:
            return upstream(cert, verify, trust_env, http2, *args, **kwargs)
        return _shared_context(upstream, trust_env, http2)

    setattr(create_ssl_context, _MARK, True)
    httpx_default.create_ssl_context = create_ssl_context
    # httpx._config có bản tham chiếu riêng tới cùng hàm; chỉ thay khi nó vẫn trỏ về bản gốc.
    if getattr(httpx_config, 'create_ssl_context', None) is upstream:
        httpx_config.create_ssl_context = create_ssl_context
    _state['installed'] = True
    return True


def warm() -> None:
    """Dựng context chung ngay bây giờ (gọi trên luồng phụ lúc khởi động)."""
    if install():
        try:
            from httpx._transports import default as httpx_default

            httpx_default.create_ssl_context()
        except Exception:  # noqa: BLE001 - hỏng ở đây chỉ có nghĩa client đầu tiên sẽ tự dựng
            return
