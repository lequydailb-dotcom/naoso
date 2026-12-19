"""image_vision.py: ChatGPT LOOKS at images in the brain and describes them, on the signed-in plan.

Why it is needed. The six API engines (OpenRouter, OpenAI API, Gemini...) only ever get tool results back as text: the
hub drops every MCP content block that is not text, and none of those engines sends image input. So a brain running on
one of them has no eyes when it must know what a picture shows (a photo posted in a Zalo group, a screenshot under
attachments/). The CLI engines (Claude Code, Codex) open the file themselves; every other engine borrows eyes here.

How it works: the very Codex Responses endpoint that `image_gen.py` already calls on the ChatGPT OAuth plan (no API key),
with the pictures attached as `input_image`, no tools, streamed, and `response.output_text.delta` collected. Files are
read through `image_gen.read_reference_image`, so the "must stay inside the brain" fence and the size cap are literally
the same code.

The prompt stays in Vietnamese on purpose (prompts sent to a model are not translated, see them-mot-ngon-ngu); the model
is told to reply in the user's language regardless.
"""

import contextlib
import ipaddress
import json
import os
import re
import urllib.parse
from collections.abc import Iterable
from pathlib import Path

import httpx

import image_gen
import localefmt
import openai_oauth

_VISION_ENV = os.getenv('NAOTA_VISION_MODEL', '').strip()
VISION_MODEL = _VISION_ENV or image_gen.HOST_MODEL
MAX_IMAGES = image_gen.MAX_REF_IMAGES
MAX_OUTPUT_CHARS = 12000  # longer answers are cut, with ' ...' appended
INSTRUCTIONS = (
    'Bạn là đôi mắt của một trợ lý AI không tự xem được ảnh. Mô tả ĐÚNG những gì thấy trong ảnh để trợ lý đó dùng: '
    'chép lại NGUYÊN VĂN mọi chữ, số, giá, mã đơn, số điện thoại, ngày giờ đọc được; nêu đồ vật, người, bối cảnh, biểu đồ, '
    'bảng. Không đoán điều không thấy, chỗ mờ thì nói là mờ. Trả lời bằng ngôn ngữ của phần yêu cầu.'
)


def build_prompt(question: str = '', labels: list[str] | None = None) -> str:
    """The text half of the request: what to look for, and a label per image so each answer can be matched up."""
    asked = str(question or '').strip()
    out = ['Yêu cầu: ' + asked if asked else 'Yêu cầu: mô tả chi tiết từng ảnh.']
    names = [str(name or '').strip() for name in labels or []]
    if any(names) or len(names) > 1:
        out.append('Các ảnh gửi kèm theo đúng thứ tự:')
        out.extend(
            f'- Ảnh {number}: {name}' if name else f'- Ảnh {number}'
            for number, name in enumerate(names, start=1)
        )
        out.append('Trả lời theo từng ảnh, mở đầu mỗi phần bằng "Ảnh N:".')
    return '\n'.join(out)


def build_payload(prompt: str, data_urls: Iterable[str], model: str = '') -> dict:
    """The Responses body for one look at N images. No tools, so the reply is plain text."""
    parts: list = [{'type': 'input_text', 'text': prompt}]
    parts += [{'type': 'input_image', 'image_url': url} for url in data_urls]
    message = {'type': 'message', 'role': 'user', 'content': parts}
    body = {'model': model or VISION_MODEL, 'store': False, 'instructions': INSTRUCTIONS}
    body['input'] = [message]
    body['stream'] = True
    return body


def text_from_completed(obj: object) -> str:
    """Used when no delta came through: pulls the output_text out of a `response.completed` event."""
    response = obj.get('response') if isinstance(obj, dict) else None
    pieces = []
    for block in (response or {}).get('output') or []:
        if isinstance(block, dict):
            for piece in block.get('content') or []:
                is_text = isinstance(piece, dict) and piece.get('type') in ('output_text', 'text')
                if is_text and piece.get('text'):
                    pieces.append(str(piece['text']))
    return ''.join(pieces)


# ---- downloading an image someone posted in a chat (the Zalo customer bot) ----

FETCH_TIMEOUT = 60
MAX_REDIRECTS = 3
_EXT_BY_TYPE = {
    'image/jpeg': '.jpg',
    'image/jpg': '.jpg',
    'image/png': '.png',
    'image/webp': '.webp',
    'image/gif': '.gif',
}
_EXT_RE = re.compile(r'\.(jpe?g|png|webp|gif)$', re.IGNORECASE)
SAFE_PART = re.compile(r'[^0-9A-Za-z_-]')
_PRIVATE_SUFFIXES = ('.localhost', '.local', '.internal')
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})


def url_allowed(url: str) -> bool:
    """https on a real hostname only: no localhost and no bare IP. The link arrives in a chat message, so it is
    untrusted input."""
    parsed = None
    with contextlib.suppress(ValueError):
        parsed = urllib.parse.urlparse(str(url or ''))
    hostname = (parsed.hostname or '').lower() if parsed is not None else ''
    private = hostname == 'localhost' or hostname.endswith(_PRIVATE_SUFFIXES)
    public_https = (
        parsed is not None and parsed.scheme == 'https' and hostname != '' and not private
    )
    return public_https and not _is_ip_literal(hostname)


def _is_ip_literal(name: str) -> bool:
    with contextlib.suppress(ValueError):
        ipaddress.ip_address(name)
        return True
    return False


# Labels a CDN gives a file when it does not say what the file is. Zalo's photo servers answer
# `application/octet-stream` for some photos (it really happened: every photo from one customer was thrown away as
# "not an image" before the bot ever saw it). A file carrying one of these labels is downloaded, and its first bytes
# decide instead.
_GENERIC_TYPES = (
    '',
    'application/octet-stream',
    'binary/octet-stream',
    'application/binary',
    'application/x-binary',
    'application/unknown',
    'application/download',
    'application/force-download',
)


def _bare_type(content_type) -> str:
    """The media type of a Content-Type header, lowercased, without parameters."""
    return str(content_type or '').split(';')[0].strip().lower()


def header_may_be_image(content_type: str) -> bool:
    """True for an image Content-Type, and for a generic binary label that the bytes still have to settle."""
    media = _bare_type(content_type)
    return media in _GENERIC_TYPES or media.startswith('image/')


_SIGNATURES = (
    (0, b'\xff\xd8\xff', 'image/jpeg'),
    (0, b'\x89PNG\r\n\x1a\n', 'image/png'),
    (0, b'GIF87a', 'image/gif'),
    (0, b'GIF89a', 'image/gif'),
)


def sniff_image_type(head: bytes) -> str:
    """The image MIME type told by a file's first bytes (JPEG, PNG, GIF, WebP), or "" for anything else."""
    data = bytes(head or b'')
    for offset, magic, mime in _SIGNATURES:
        if data[offset : offset + len(magic)] == magic:
            return mime
    is_webp = data[:4] == b'RIFF' and data[8:12] == b'WEBP'
    return 'image/webp' if is_webp else ''


def image_extension(url: str, content_type: str = '') -> str:
    known = _EXT_BY_TYPE.get(_bare_type(content_type))
    if known:
        return known
    found = _EXT_RE.search(urllib.parse.urlparse(str(url or '')).path or '')
    if found is None:
        return '.jpg'
    suffix = found.group(1).lower()
    return '.jpg' if suffix == 'jpeg' else '.' + suffix


def _saved_copy(folder: Path, stem: str):
    """A non-empty file saved earlier under `stem`, if there is one."""
    if not folder.is_dir():
        return None
    for candidate in folder.glob(stem + '.*'):
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    return None


async def _download(url: str, max_bytes: int):
    """(bytes, content type, final url, '') or (None, '', '', reason). Redirects are followed by hand, and every hop
    is checked before it is requested."""
    limit = httpx.Timeout(FETCH_TIMEOUT, connect=15)
    async with httpx.AsyncClient(timeout=limit, follow_redirects=False) as client:
        for _attempt in range(MAX_REDIRECTS + 1):
            async with client.stream('GET', url) as reply:
                code = reply.status_code
                if code in _REDIRECT_CODES:
                    target = str(reply.url.join(reply.headers.get('location') or ''))
                    if not url_allowed(target):
                        return (
                            None,
                            '',
                            '',
                            'link ảnh chuyển hướng ra địa chỉ không an toàn nên không tải',
                        )
                    url = target
                    continue
                if code != 200:
                    return None, '', '', f'máy chủ ảnh trả HTTP {code} (link có thể đã hết hạn)'
                declared = reply.headers.get('content-type') or ''
                if not header_may_be_image(declared):
                    return None, '', '', f'link không phải ảnh ({declared.split(";")[0]})'
                body = bytearray()
                async for chunk in reply.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > max_bytes:
                        megabytes = max_bytes // (1024 * 1024)
                        return None, '', '', f'ảnh lớn hơn {megabytes}MB nên không tải'
                return body, declared, url, ''
    return None, '', '', 'link ảnh chuyển hướng quá nhiều lần'


async def fetch_image(
    url: str, dest_dir: Path, stem: str, max_bytes: int = image_gen.MAX_REF_BYTES
) -> tuple[Path | None, str]:
    """Store one posted image as `<dest_dir>/<stem>.<ext>`; gives `(path, "")` or `(None, reason)`.

    A copy saved earlier under the same stem is reused. Redirects are walked by hand so each hop is vetted BEFORE it
    is requested: had httpx followed them, a request would already have gone to whatever internal address a hop
    named."""
    folder = Path(dest_dir)
    earlier = _saved_copy(folder, stem)
    if earlier is not None:
        return earlier, ''
    allowed = url_allowed(url)
    if not allowed:
        return None, 'link ảnh không phải https hợp lệ nên không tải'
    try:
        body, declared, url, why = await _download(url, max_bytes)
    except Exception as exc:  # noqa: BLE001 - the caller replies with a sentence, never a traceback
        return None, f'tải ảnh lỗi: {type(exc).__name__}: {exc}'
    if body is None:
        return None, why
    if len(body) == 0:
        return None, 'ảnh rỗng'
    sniffed = sniff_image_type(bytes(body[:16]))
    labelled_image = str(declared or '').lower().startswith('image/')
    if not (sniffed or labelled_image):
        # A generic binary label is trusted only once the bytes back it up: an HTML error page sent as
        # octet-stream stays out.
        shown = (declared or 'không rõ loại').split(';')[0]
        return None, f'link không phải ảnh ({shown})'
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / (stem + image_extension(url, sniffed or declared))
    target.write_bytes(bytes(body))
    return target, ''


def connected() -> bool:
    # A status that cannot be read means "not connected", never a crash inside a tool.
    with contextlib.suppress(Exception):
        return bool(openai_oauth.status().get('connected'))
    return False


def not_connected_reason() -> str:
    """Why nothing can look at the image right now, in the owner's language."""
    return localefmt.chu(
        'Chưa kết nối ChatGPT (OAuth) nên không có ai xem ảnh hộ. Vào trang Model đăng nhập ChatGPT rồi thử lại - '
        'dùng chính gói ChatGPT, không cần API key.',
        'ChatGPT (OAuth) is not connected, so nothing can look at the image. Sign in to ChatGPT on the Models page and '
        'try again - it uses your ChatGPT plan, no API key needed.',
    )


def _owner_upload(path) -> bool:
    # Imported here rather than at the top: mcp_hub loads the plugins, and those import this module.
    from mcp_hub import owner_upload

    return owner_upload(path)


def _failure(message) -> dict:
    return {'ok': False, 'error': message}


def _read_all(paths, vault_root):
    """(data URLs, None) for every path, or (None, error) naming the first unreadable one."""
    urls = []
    for wanted in paths:
        # An image the owner just dropped into the chat lives outside the brain (in the upload area); only the
        # owner's own turn may show it, nothing else.
        loaded = image_gen.read_reference_image(wanted, vault_root, allow_outside=_owner_upload)
        if not loaded.get('ok'):
            fallback = localefmt.chu(
                f"Không đọc được ảnh '{wanted}'.", f"Could not read image '{wanted}'."
            )
            return None, loaded.get('error') or fallback
        urls.append(loaded['data_url'])
    return urls, None


async def describe_images(
    paths: list[str],
    question: str = '',
    vault_root: str | None = None,
    labels: list[str] | None = None,
    timeout_s: float = 180.0,
) -> dict:
    """Send up to MAX_IMAGES brain images to ChatGPT; gives `{ok, text, count}` or `{ok: False, error}`."""
    wanted = [str(item).strip() for item in paths or [] if str(item or '').strip()]
    if not wanted:
        return _failure(localefmt.chu('Thiếu đường dẫn ảnh.', 'Missing image path.'))
    count = len(wanted)
    if count > MAX_IMAGES:
        return _failure(
            localefmt.chu(
                f'Xem tối đa {MAX_IMAGES} ảnh một lượt (đang gửi {count}).',
                f'At most {MAX_IMAGES} images per look (sending {count}).',
            )
        )
    import plan_ban

    paused = plan_ban.refusal('openai-oauth')
    if paused:
        # The card was paused after a lock, so account 1 is not asked at all.
        return _failure(paused)
    signed_in = openai_oauth.valid_creds()
    if not (signed_in and signed_in.get('access_token')):
        return _failure(not_connected_reason())
    # Every file is read BEFORE any network call, so a bad path is reported by name instead of as a vague answer.
    data_urls, unreadable = _read_all(wanted, vault_root)
    if unreadable is not None:
        return _failure(unreadable)
    prompt = build_prompt(question, labels or ['' for _ in wanted])
    headers = image_gen._headers(signed_in['access_token'], signed_in.get('account_id') or '')
    # The same model order as image generation: when the plan lacks HOST_MODEL the look moves on to another model of
    # that same account, instead of telling the user "model is not supported" (seen with gpt-5.5 on such a plan).
    models = [_VISION_ENV] if _VISION_ENV else image_gen.host_model_candidates()
    body = build_payload(prompt, data_urls, model=models[0] if models else '')
    deltas, completed, error, status = [], '', '', 0
    for model in models:
        body = build_payload(prompt, data_urls, model=model)
        deltas, completed, error, status = await _look_once(body, headers, timeout_s)
        if status < 0:
            return _failure(error)
        answered = bool(deltas or completed)
        if answered or not image_gen.model_rejected(status, error):
            break
    answered = bool(deltas or completed)
    if status not in (0, -1) and not answered:
        # The provider refused account 1; this is never the model's own wording.
        plan_ban.note_error('openai-oauth', error)
        return _failure(error)
    text = (''.join(deltas) or completed).strip()
    if text == '':
        if error:
            plan_ban.note_error('openai-oauth', error)
            return _failure(f'ChatGPT: {error}')
        return _failure(
            localefmt.chu(
                'ChatGPT không trả lời gì về ảnh này.', 'ChatGPT said nothing about this image.'
            )
        )
    shown = text if len(text) <= MAX_OUTPUT_CHARS else text[:MAX_OUTPUT_CHARS] + ' ...'
    return {'ok': True, 'text': shown, 'count': len(data_urls), 'model': body['model']}


_FAILURE_EVENTS = ('response.failed', 'error', 'response.error', 'response.incomplete')


def _stream_event(line):
    """The JSON object carried by one `data:` line, '[DONE]' at the end marker, or None to skip the line."""
    stripped = (line or '').strip()
    if not stripped.startswith('data:'):
        return None
    data = stripped[5:].strip()
    if data == '[DONE]':
        return data
    event = None
    with contextlib.suppress(json.JSONDecodeError):
        event = json.loads(data)
    return event if isinstance(event, dict) else None


def _event_error(event, kind) -> str:
    detail = (event.get('response') or {}).get('error') or event.get('error') or {}
    message = detail.get('message') if isinstance(detail, dict) else str(detail)
    return message or kind


def _take_event(event, deltas):
    """Apply one stream event. None means keep reading; (completed text, error) means the stream is over.

    Text deltas are appended to `deltas`; '[DONE]' ends the stream with nothing more to add."""
    if event == '[DONE]':
        return '', ''
    kind = event.get('type') if event is not None else None
    if kind == 'response.output_text.delta':
        deltas.append(str(event.get('delta') or ''))
    elif kind in _FAILURE_EVENTS:
        return '', _event_error(event, kind)
    elif kind == 'response.completed':
        return text_from_completed(event), ''
    return None


async def _look_once(payload: dict, headers: dict, timeout_s: float):
    """One streamed look, giving (deltas, completed text, error, status). status is the HTTP code of a refused
    request, 0 when the stream ran (any error inside it is in `error`), -1 when the call itself failed."""
    deltas: list[str] = []
    completed = ''
    error = ''
    try:
        limit = httpx.Timeout(timeout_s, connect=20)
        async with httpx.AsyncClient(timeout=limit) as client:
            request = client.stream(
                'POST', image_gen.CODEX_RESPONSES_URL, headers=headers, json=payload
            )
            async with request as reply:
                if reply.status_code != 200:
                    raw = await reply.aread()
                    detail = raw.decode('utf-8', 'replace')[:300]
                    return [], '', f'ChatGPT {reply.status_code}: {detail}', reply.status_code
                async for line in reply.aiter_lines():
                    finished = _take_event(_stream_event(line), deltas)
                    if finished is not None:
                        completed, error = finished
                        break
    except Exception as exc:  # noqa: BLE001 - a tool replies with a sentence, never a traceback
        message = localefmt.chu(
            f'Gọi ChatGPT lỗi: {type(exc).__name__}: {exc}',
            f'Calling ChatGPT failed: {type(exc).__name__}: {exc}',
        )
        return [], '', message, -1
    return deltas, completed, error, 0
