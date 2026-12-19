"""Mạch Claude Code đầy tới mức không đi tiếp được thì xử lý như một mạch đã mất.

Khi ngữ cảnh vừa tự nén xong lại đầy ngay, Claude Code bỏ mạch đó ("Autocompact is thrashing: the
context refilled to the limit ..."). Nối lại mạch ấy thì tin nào sau cũng hỏng y như vậy; từng có
bot nhóm Zalo kẹt ở đây và đăng nguyên dòng tiếng Anh đó vào nhóm ba lần.

Cách làm: không sửa claude_sdk_engine.py (file đó bị khoá theo bằng chứng kiểm định gốc, xem
plan_limits.cai_vao_claude_sdk), mà bọc hàm `map_message` cấp module của nó, giống claude_stream_text
và bộ đếm cache. ResultMessage loại này được đổi thành đúng thứ một mạch mất vẫn sinh ra: sự kiện
`error` có `resume_failed` (cả hai vòng lặp engine bỏ session id khi gặp nó, nơi gọi mồi mạch mới từ
lịch sử đã lưu) và một `final` rỗng chữ, để thông báo không bao giờ thành câu trả lời. Các sự kiện
mang thêm cờ `thread_full`.

Nếu mạch báo đầy sau khi lượt đã gọi công cụ thì không chạy lại từ đầu (`after_tools`), vì công cụ
có thể đã gửi hay ghi gì đó rồi. Session id vẫn bị bỏ; người dùng tự gửi lại."""

import localefmt

MARK = 'autocompact is thrashing'

_RETRY_SKIPPED = (
    'Mạch hội thoại phía Claude Code đã đầy sau khi một công cụ đã chạy, nên Naota không chạy lại yêu cầu '
    '(công cụ có thể đã làm xong việc của nó). Tin nhắn kế tiếp sẽ mở mạch mới từ lịch sử đã lưu.',
    'The Claude Code conversation thread filled up after a tool had already run, so Naota did not run the '
    'request again (the tool may have done its part). Your next message starts a new thread from the '
    'saved history.',
)

_FRESH_THREAD = (
    'Mạch hội thoại phía Claude Code đã đầy (tự nén liên tục mà không xuể). Naota mở mạch mới và mồi '
    'lại từ lịch sử đã lưu.',
    'The Claude Code conversation thread is full (it kept compacting without room to spare). Naota '
    'opens a new thread and primes it from the saved history.',
)


def _closing_words(msg):
    """Chữ lỗi và chữ kết quả của tin gộp lại (chữ thường), kèm cờ is_error của tin."""
    pieces = [str(item) for item in (getattr(msg, 'errors', None) or [])]
    pieces.append(str(getattr(msg, 'result', '') or ''))
    return ' '.join(pieces).strip().lower(), bool(getattr(msg, 'is_error', False))


def is_thread_full(msg) -> bool:
    """True khi ResultMessage này là Claude Code từ chối đi tiếp vì mạch quá đầy.

    Chữ phải BẮT ĐẦU bằng thông báo đó (hoặc tin có cờ is_error), để một câu trả lời chỉ trích lại
    thông báo không bị nhận nhầm."""
    try:
        said, flagged = _closing_words(msg)
    except Exception:  # noqa: BLE001 - tin lạ không đọc nổi thì coi là tin thường
        said, flagged = '', False
    return said.startswith(MARK) or (flagged and MARK in said)


def after_tools(ev: dict, ran_tool: bool) -> dict:
    """Bản `ev` mà nơi gọi nên thấy.

    Mạch đầy sau khi công cụ đã chạy thì không đánh dấu chạy lại, và lời báo nói rõ điều đó. Nơi
    nào giữ id mạch thì bỏ nó khi thấy `thread_full` (dashboard làm vậy) để tin sau mở mạch mới."""
    rerun_flagged = isinstance(ev, dict) and ev.get('thread_full') and ev.get('resume_failed')
    shown = ev
    if ran_tool and rerun_flagged:
        shown = {**ev, 'resume_failed': False}
        if ev.get('type') == 'error':
            shown['content'] = localefmt.chu(*_RETRY_SKIPPED)
    return shown


def _full_thread_event() -> dict:
    return dict(
        type='error',
        resume_failed=True,
        thread_full=True,
        content=localefmt.chu(*_FRESH_THREAD),
    )


def _is_kind(event, kind: str) -> bool:
    return isinstance(event, dict) and event.get('type') == kind


def mapped(msg, out):
    """Nhận `out` = (sự kiện, session id) của `map_message(msg)`; mạch đầy thì đổi thành mạch mất."""
    events, _session = out
    finals = [event for event in events if _is_kind(event, 'final')]
    # Tin không phải mạch đầy, hoặc đã là mạch mất sẵn (giữ lời báo của chính nó): để nguyên.
    leave_alone = (
        type(msg).__name__ != 'ResultMessage'
        or not is_thread_full(msg)
        or any(event.get('resume_failed') for event in finals)
    )
    if leave_alone:
        return out
    for event in finals:
        event.update(content='', resume_failed=True, thread_full=True, session_id=None)
    # Bỏ dòng chung "kết thúc có lỗi, không trả về gì": lời báo mới đã nói đúng chuyện gì xảy ra.
    others = [event for event in events if not _is_kind(event, 'error')]
    return [_full_thread_event(), *others], None


def _wrapper_chain(fn):
    """Hàm đang đặt ở map_message rồi lần ngược qua từng lớp bọc (`__wrapped__`)."""
    while fn is not None:
        yield fn
        fn = getattr(fn, '__wrapped__', None)


def install() -> bool:
    """Bọc claude_sdk_engine.map_message; gọi nhiều lần vẫn chỉ bọc một lớp trong cả chuỗi bọc."""
    import claude_sdk_engine

    chain = _wrapper_chain(claude_sdk_engine.map_message)
    if not any(getattr(layer, '_thread_full', False) for layer in chain):
        original = claude_sdk_engine.map_message

        def guarded_map_message(msg):
            result = original(msg)
            try:
                return mapped(msg, result)
            except Exception:  # noqa: BLE001 - lỗi ở đây không được làm hỏng lượt chat
                return result

        guarded_map_message._thread_full = True
        guarded_map_message.__wrapped__ = original
        claude_sdk_engine.map_message = guarded_map_message
    return True
