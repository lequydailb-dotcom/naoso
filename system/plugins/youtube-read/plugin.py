"""Plugin đi kèm app: đọc nội dung video YouTube cho MỌI engine.

Đăng ký tool `naota_youtube_read`, gọi youtube_read.read() (lấy phụ đề qua InnerTube, dự phòng bằng
cách cào trang watch). Vì sao làm plugin đi kèm thay vì để engine tự xoay xở:
  - Sáu engine API không có WebFetch, tức là KHÔNG mở được URL nào. Thiếu tool này thì chúng chỉ còn
    nước báo "không đọc được", đúng điều người dùng từng phàn nàn.
  - Ba engine CLI có WebFetch, nhưng tải trang YouTube về chỉ được bộ khung React rỗng, không có chữ
    lời thoại nào. Nên WebFetch cũng KHÔNG giải quyết được, chỉ thất bại chậm hơn.

min_mode=readonly: chỉ đọc, không ghi file, không tiêu tiền, không đụng tài khoản. Nhờ vậy loop hay
agent ở chế độ chỉ đọc vẫn tóm tắt được video.

Cố ý KHÔNG dùng cookie đăng nhập YouTube: cái giá là bó tay với video riêng tư thật sự, nhưng Naota
khỏi phải giữ phiên đăng nhập của người dùng trên máy chủ, thứ mà lộ ra là mất luôn tài khoản. Ca hay
gặp trên VPS ("nghi máy chủ là robot") đã có sáu kiểu trình phát và yt-dlp lo, không cần cookie."""

from __future__ import annotations

import youtube_read

# Chữ cho model đọc: mô tả tool và tham số.
DESCRIPTION = (
    'Đọc LỜI THOẠI (phụ đề) của một video YouTube từ link, để tóm tắt hoặc trích ý. GỌI TOOL '
    'NÀY mỗi khi người dùng gửi link YouTube (youtube.com, youtu.be, shorts) và muốn tóm '
    'tắt/hỏi về nội dung video - ĐỪNG dùng WebFetch cho link YouTube, trang đó không chứa lời '
    "thoại. Tham số: url (bắt buộc), lang (mã ngôn ngữ phụ đề muốn ưu tiên, vd 'vi'/'en'), "
    'start_min (đọc tiếp từ phút thứ mấy, cho video dài bị cắt bớt), timestamps (mặc định '
    'true), max_chars. Video không có phụ đề thì tool báo rõ - khi đó ĐỪNG bịa nội dung. Tool '
    'tự đổi qua nhiều kiểu trình phát rồi tới yt-dlp khi YouTube chặn máy chủ, nên link hỏng '
    'thật mới trả về lỗi.'
)
SCHEMA = {
    'type': 'object',
    'properties': {
        'url': {
            'type': 'string',
            'description': 'Link video YouTube (watch, youtu.be, shorts, live, embed) hoặc mã video 11 ký tự',
        },
        'lang': {
            'type': 'string',
            'description': "Mã ngôn ngữ phụ đề ưu tiên, vd 'vi' hoặc 'en'. Bỏ trống thì theo ngôn ngữ giao diện, rồi tới tiếng Anh.",
        },
        'start_min': {
            'type': 'number',
            'description': 'Đọc từ phút thứ mấy. Dùng khi lần trước bị cắt bớt vì video quá dài.',
        },
        'timestamps': {
            'type': 'boolean',
            'description': 'Có gắn mốc thời gian [phút:giây] vào lời thoại không. Mặc định true.',
        },
        'max_chars': {
            'type': 'integer',
            'description': 'Trần số ký tự lời thoại trả về (mặc định 40000, tối đa 120000).',
        },
    },
    'required': ['url'],
}


def _number(raw, cast, fallback):
    """Ép `raw` sang kiểu `cast`; rỗng hay sai thì lấy `fallback`."""
    try:
        return cast(raw or fallback)
    except Exception:
        return fallback


async def _read(args, cctx):
    params = args or {}
    url = str(params.get('url') or params.get('link') or '').strip()
    if not url:
        return "ERROR: thiếu 'url' (link video YouTube cần đọc)."
    marks = params.get('timestamps')
    result = await youtube_read.read(
        url,
        lang=str(params.get('lang') or '').strip() or None,
        timestamps=True if marks is None else bool(marks),
        start_min=_number(params.get('start_min'), float, 0.0),
        max_chars=_number(params.get('max_chars'), int, youtube_read.MAX_CHARS_DEFAULT),
    )
    return youtube_read.render(result)


def register(ctx):
    ctx.register_tool(
        name='naota_youtube_read',
        description=DESCRIPTION,
        handler=_read,
        min_mode='readonly',
        emoji='\U0001f3ac',
        schema=SCHEMA,
    )
