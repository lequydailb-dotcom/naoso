"""Nhận ra một thẻ gói đã mất đăng nhập, và khoảng chờ trước khi thử lại thẻ đó.

Anh Vương báo ngày 12/11/2026, kèm ảnh chụp của một khách: bot có agent chạy trên ChatGPT mất đăng
nhập ChatGPT lúc 11:13, từ đó mọi lượt đều hỏng, dù trên cùng máy vẫn có model khác đang đăng nhập.
Lượt hết HẠN MỨC thì đã được chuyển sang tài khoản hay thẻ kế tiếp (spec 6.4,
docs/dev/2026-10-model-routing-spec.md); còn lượt bị từ chối vì gói đã đăng xuất thì chưa đường nào
chuyển.

Module này chỉ trả lời câu "đoạn chữ này có phải lỗi đăng nhập không". Dấu đánh lên thẻ nằm ở
main.py (`_SIGNED_OUT`, `_note_signin_lost`), cạnh dấu hết hạn mức, vì bộ định tuyến đọc hai dấu đó
như nhau. Không import gì của app, để test riêng được, giống danh sách mẫu riêng của aux_engine."""

import re

# Thẻ bị đánh dấu đăng xuất bao lâu thì cho một lượt thử lại. Đăng nhập không tự quay lại, nhưng
# lượt bị từ chối chưa chắc là mất đăng nhập (hai tiến trình tranh một refresh token, dịch vụ đăng
# nhập chập chờn), nên dấu phải tự gỡ được mà không cần chủ. Thẻ vẫn còn đăng xuất thì từ chối ngay
# trước khi viết chữ nào và lượt chuyển đi liền, nên mỗi khoảng chờ chỉ tốn một lần từ chối nhanh.
RETRY_S = 600.0

# Câu chữ CLI của các gói và backend ChatGPT nói khi mất đăng nhập; chữ thường, so trong từng dòng.
# Nhóm đầu khớp tay với connect_health._ENGINE_AUTH_PATTERNS và aux_engine._AUTH_FINAL_PATTERNS
# (các module đó phải import riêng được). Không có chữ về API key: key không phải đăng nhập.
_SHARED_WORDING = (
    'failed to authenticate',
    'oauth session expired',
    'oauth token has expired',
    'please run /login',
    'not logged in',
    'could not be refreshed',
    'refresh token was already used',
    'log out and sign in again',
)
_CODEX_WORDING = (
    '401 unauthorized',
    'token_invalidated',
    'token has been invalidated',
    'sign in again',
    'signing in again',
    'refresh token has expired',
    'refresh token was revoked',
)
_GROK_WORDING = ('not authenticated',)
# Antigravity CLI (antigravity_cli._la_loi_chua_dang_nhap); không có phiên thì nó mở menu đăng nhập.
_ANTIGRAVITY_WORDING = (
    'not signed in',
    'login required',
    'unauthenticated',
    'select login method',
)
# Câu của chính Naota cho lượt ChatGPT không có token dùng được (engine.py, đường bot trong main.py).
_NAOTA_WORDING = (
    'chưa đăng nhập được chatgpt',
    'chưa đăng nhập chatgpt',
    'not signed in to chatgpt',
)
_PATTERNS = _SHARED_WORDING + _CODEX_WORDING + _GROK_WORDING + _ANTIGRAVITY_WORDING + _NAOTA_WORDING

# Lời từ chối của backend ChatGPT theo cách engine.ev_loi_http ghi: "ChatGPT 401: ...".
_HTTP_401 = re.compile(r'^\W*chatgpt 401\b')
# Dòng nói về một máy chủ MCP là chuyện đăng nhập của máy chủ đó, không phải của gói: Codex in kèm
# mấy dòng cuối log khi lỗi, và một connector trả 401 không được khiến cả thẻ phải nghỉ.
_NOT_THE_PLAN = ('mcp',)

# Lời từ chối đăng nhập in ra như câu trả lời chỉ là một dòng ngắn; câu trả lời dài là nội dung thật.
ANSWER_MAX_CHARS = 400
ERROR_SCAN_CHARS = 2000


def _line_says_signed_out(line: str) -> bool:
    about_mcp = any(marker in line for marker in _NOT_THE_PLAN)
    worded = _HTTP_401.search(line) is not None or any(phrase in line for phrase in _PATTERNS)
    return worded and not about_mcp


def _short_enough(text: str) -> bool:
    return len(text) <= ANSWER_MAX_CHARS and text.count('\n') <= 2


def is_signin_error(text, answer: bool = False) -> bool:
    """`text` có nói đăng nhập của gói đã mất không.

    `answer=False`: chữ là lỗi riêng của engine (sự kiện `error`, final hỏng), dòng nào nói cũng tính.
    `answer=True`: chữ ra như câu trả lời của model (Claude Code in "Not logged in · Please run /login"
    kiểu đó); chỉ tính khi nó đúng là một dòng lỗi ngắn, để câu trả lời có trích mấy chữ này không bị
    bắt nhầm."""
    cleaned = str(text or '').strip()
    if not cleaned or (answer and not _short_enough(cleaned)):
        return False
    scanned = cleaned[:ERROR_SCAN_CHARS].lower()
    return any(_line_says_signed_out(line) for line in scanned.splitlines())


# Lỗi đăng nhập của CLI in ra như câu trả lời thì bắt đầu thế nào (chữ thường). Claude Code 2.1.x
# từng gửi vào nhóm Telegram của một khách: "Failed to authenticate: this login reached its time
# limit and cannot be renewed. Run claude auth login to sign in again, or use claude setup-token and
# set CLAUDE_CODE_OAUTH_TOKEN for unattended jobs".
_ANSWER_START = re.compile(
    r'^\W*('
    r'failed to authenticate|not logged in|please run /login|oauth (?:token|session)\b'
    r'|not authenticated|not signed in|login required|unauthenticated'
    r'|your access token could not be refreshed|your refresh token'
    r'|401 unauthorized|chatgpt 401\b|api error: 401\b'
    r')'
)
# Những thứ chỉ CLI mới nhắc khi chỉ cách đăng nhập lại. Bot hỗ trợ khuyên khách "log out and sign
# in again" không nhắc thứ nào trong đây, nên câu đó vẫn được gửi.
_ANSWER_HINTS = (
    '/login',
    'auth login',
    'setup-token',
    'oauth',
    'refresh token',
    'access token',
    'codex login',
    'grok login',
)


def is_signin_answer(text) -> bool:
    """Câu trả lời có CHỈ là lỗi đăng nhập của CLI gói không, xét chặt vì đây có thể là câu thật gửi khách.

    `is_signin_error(answer=True)` đủ cho chủ, người vẫn đọc câu đó. Bot của khách cần chặt hơn:
    "Please log out and sign in again" có thể là câu trả lời thật của bot hỗ trợ. Nên dòng lỗi ngắn
    còn phải mở đầu đúng kiểu CLI, hoặc nhắc thứ chỉ CLI mới nhắc (`/login`, `claude auth login`,
    OAuth hay refresh token)."""
    cleaned = str(text or '').strip()
    lowered = cleaned.lower()
    cli_shaped = _ANSWER_START.search(lowered) is not None or any(
        hint in lowered for hint in _ANSWER_HINTS
    )
    return cli_shaped and is_signin_error(cleaned, answer=True)
