"""vision_input.py: images ride inside the chat turn, so the model running a bot looks at them itself.

Decision: no second model writes a description for the bot. That used to be ChatGPT, which meant a
brain without ChatGPT had no eyes at all. Instead the photo is saved into the bot's brain (inbox/ or
attachments/, cleaned by media_gc after 30 days or 300 MB) and sent as image input in the SAME turn to
whichever model runs the bot. A model that cannot see gets a description from another connected brain
(borrowed_eyes.py), or the honest old label when no brain can look; it never guesses.

Inside Naota the neutral shape is the OpenAI Chat Completions content list, which six providers speak
natively (OpenAI, Gemini's OpenAI endpoint, Groq, Ollama, OpenAI-compatible, OpenRouter):
    [{"type": "text", "text": "..."}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,..."}}]
Only the final user message of a turn carries images; history stays plain text, so later turns resend
nothing heavy. `to_anthropic`, `to_responses` and `split_last_images` convert for other shapes.

Standard library only, plus Pillow when installed (to shrink large photos). Without Pillow a photo
under the size cap is sent unchanged.
"""

from __future__ import annotations

import base64
import io
import json
import re
from pathlib import Path

IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.webp', '.gif')
# Per turn: customers seldom send more, and every image costs real tokens.
MAX_IMAGES = 4
# Anthropic's recommended long side; going larger adds tokens, not accuracy.
MAX_SIDE = 1568
# Stays under Anthropic's 5 MB per image, which also matters when Pillow is missing.
MAX_RAW_BYTES = 4_500_000
# Files larger than this are never read into memory.
MAX_INPUT_BYTES = 25_000_000

# Providers whose bot path can carry images today. The other two CLI brains (Antigravity, Grok Build)
# accept a single prompt string with no image channel, so they get the honest label instead.
SUPPORTED = (
    'openai',
    'openrouter',
    'gemini',
    'groq',
    'deepseek',
    'ollama',
    'ollama-local',
    'openai-compat',
    'anthropic-api',
    'anthropic',
    'anthropic-compat',
    'openai-oauth',
    'anthropic-cli',
)

_MIME_BY_EXT = {
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.png': 'image/png',
    '.webp': 'image/webp',
    '.gif': 'image/gif',
}
_DATA_URL = re.compile(r'^data:(image/[\w.+-]+);base64,(.+)$', re.S)
_PASS_THROUGH_EXTS = ('.jpg', '.jpeg', '.png')
_TRANSPARENT_MODES = ('RGBA', 'LA', 'P')
_TEXT_PART_TYPES = ('text', 'input_text', 'output_text')


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode('ascii')


def _data_url_match(part):
    """Regex match of an `image_url` part's inline data URL, or None."""
    url = (part.get('image_url') or {}).get('url')
    return _DATA_URL.match(str(url or ''))


def _is_image_part(part) -> bool:
    return isinstance(part, dict) and part.get('type') == 'image_url'


def supported(prov: str) -> bool:
    """Whether this provider's bot path can send images.

    An unknown name ends up on the Anthropic API path in `_api_stream`, so an empty provider is
    treated as that one.
    """
    return str(prov or 'anthropic-api') in SUPPORTED


def is_image_path(p) -> bool:
    return Path(str(p or '')).suffix.lower() in IMAGE_EXTS


def _flatten_to_rgb(picture, image_module):
    """RGB copy of `picture`; transparent areas become white, as the chat app showed them."""
    if picture.mode in _TRANSPARENT_MODES:
        with_alpha = picture.convert('RGBA')
        canvas = image_module.new('RGB', with_alpha.size, (255, 255, 255))
        canvas.paste(with_alpha, mask=with_alpha.split()[3])
        return canvas
    if picture.mode != 'RGB':
        return picture.convert('RGB')
    return picture


def _open_first_frame(data: bytes, image_module):
    picture = image_module.open(io.BytesIO(data))
    picture.load()
    if getattr(picture, 'is_animated', False):
        # For a GIF the first frame is what a person would describe.
        picture.seek(0)
    return picture


def _scaled(picture, longest: int, image_module):
    width, height = picture.size
    factor = longest / float(max(width, height))
    new_size = (max(1, round(width * factor)), max(1, round(height * factor)))
    return picture.resize(new_size, image_module.LANCZOS)


def _jpeg_b64(picture, quality: int) -> str:
    sink = io.BytesIO()
    picture.save(sink, 'JPEG', quality=quality, optimize=True)
    return _b64(sink.getvalue())


def load(path):
    """(mime, base64) of one image file, shrunk to `MAX_SIDE` and re-encoded when Pillow is there.

    None when the file is missing, too large, or not an image Pillow can open.
    """
    file = Path(str(path or ''))
    try:
        size = file.stat().st_size
    except OSError:
        return None
    if not size or size > MAX_INPUT_BYTES or not is_image_path(file):
        return None
    raw = file.read_bytes()
    ext = file.suffix.lower()
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001 - without Pillow, small files go out as they are
        if size > MAX_RAW_BYTES:
            return None
        return _MIME_BY_EXT.get(ext, 'image/jpeg'), _b64(raw)
    try:
        picture = _open_first_frame(raw, Image)
        longest = max(picture.size)
        if longest <= MAX_SIDE and size <= MAX_RAW_BYTES and ext in _PASS_THROUGH_EXTS:
            return _MIME_BY_EXT[ext], _b64(raw)
        if longest > MAX_SIDE:
            picture = _scaled(picture, MAX_SIDE, Image)
        # Logos and screenshots often carry transparency.
        picture = _flatten_to_rgb(picture, Image)
        return 'image/jpeg', _jpeg_b64(picture, 85)
    except Exception:  # noqa: BLE001 - what Pillow cannot read is not an image we can show
        return None


def user_parts(text: str, paths):
    """OpenAI-shape content for one user turn: the text, then up to `MAX_IMAGES` images.

    None when no image loads, so the caller keeps sending plain text.
    """
    loaded = []
    for candidate in list(paths or [])[:MAX_IMAGES]:
        image = load(candidate)
        if image:
            loaded.append(image)
    if not loaded:
        return None
    parts: list = [{'type': 'text', 'text': str(text or '')}]
    parts += [
        {'type': 'image_url', 'image_url': {'url': f'data:{mime};base64,{data}'}}
        for mime, data in loaded
    ]
    return parts


def content_text(content) -> str:
    """Plain text of a content value, be it a string or a list of parts."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content or '')
    texts = [
        str(part.get('text') or '')
        for part in content
        if isinstance(part, dict) and part.get('type') in _TEXT_PART_TYPES
    ]
    return '\n'.join(texts).strip()


def _images_of(content) -> list[tuple[str, str]]:
    if not isinstance(content, list):
        return []
    found = []
    for part in content:
        if not _is_image_part(part):
            continue
        match = _data_url_match(part)
        if match:
            found.append((match.group(1), match.group(2)))
    return found


def has_images(messages) -> bool:
    for message in messages or []:
        if isinstance(message, dict) and _images_of(message.get('content')):
            return True
    return False


def split_last_images(messages) -> tuple[list, list[tuple[str, str]]]:
    """(messages with every content flattened to text, the turn's images).

    For engines that take one prompt string (Claude Code) and receive images alongside it.
    """
    images: list[tuple[str, str]] = []
    flattened = []
    for message in messages or []:
        content = message.get('content')
        if isinstance(content, list):
            images.extend(_images_of(content))
            message = dict(message, content=content_text(content))
        flattened.append(message)
    return flattened, images


def strip_images(messages) -> list:
    """The same messages without their images (text kept), for retrying after a model refuses them."""
    flattened, _ = split_last_images(messages)
    return flattened


def _anthropic_image(mime: str, data: str) -> dict:
    return {'type': 'image', 'source': {'type': 'base64', 'media_type': mime, 'data': data}}


def to_anthropic(content):
    """OpenAI-shape content to Anthropic Messages content; strings are returned untouched."""
    if not isinstance(content, list):
        return content
    images, texts = [], []
    for part in content:
        if not isinstance(part, dict):
            continue
        kind = part.get('type')
        if kind == 'text':
            texts.append({'type': 'text', 'text': str(part.get('text') or '')})
        elif kind == 'image_url':
            match = _data_url_match(part)
            if match:
                images.append(_anthropic_image(match.group(1), match.group(2)))
    # Anthropic reads images best when they come BEFORE the question.
    return images + texts


def anthropic_blocks(text: str, imgs: list[tuple[str, str]]) -> list:
    """Content blocks for a Claude Code turn: the images, then the prompt text."""
    blocks = [_anthropic_image(mime, data) for mime, data in imgs]
    blocks.append({'type': 'text', 'text': str(text or '')})
    return blocks


def to_responses(content, role: str = 'user') -> list:
    """OpenAI-shape content to Responses API items (ChatGPT plan, Codex backend)."""
    text_type = 'input_text' if role == 'user' else 'output_text'
    if not isinstance(content, list):
        return [{'type': text_type, 'text': str(content or '')}]
    converted = []
    for part in content:
        if not isinstance(part, dict):
            continue
        kind = part.get('type')
        if kind == 'text':
            converted.append({'type': text_type, 'text': str(part.get('text') or '')})
        elif kind == 'image_url' and role == 'user':
            url = str((part.get('image_url') or {}).get('url') or '')
            converted.append({'type': 'input_image', 'image_url': url})
    return converted


# Attachment markers written by the channel gateways
# Telegram, Zalo Bot, Slack and WhatsApp save a file and add one line to the text, such as
# "[Người dùng gửi ảnh qua Telegram, gateway đã tải về: <path>]". In the owner's own chat that line
# helps (a CLI engine opens the path). For a bot talking to a stranger it is wrong twice: the model has
# no tools to open it, and the line exposes a server path the model may repeat.
_MARKER = re.compile(
    r'\[(?:Người dùng|The user|User) (?:gửi|sent)[^\]\n]*?(?:đã tải về|downloaded(?: to)?):\s*([^\]\n]+?)\]'
)


def take_image_markers(text: str, root=None) -> tuple[str, list[str]]:
    """(text without the image download markers, the image paths).

    Only image files count, and with `root` only files inside it (a bot may never be shown a file
    outside its own brain). Markers for other files (a PDF...) stay in the text.
    """
    collected: list[str] = []
    boundary = Path(str(root)).resolve() if root else None

    def replace(match):
        candidate = Path(match.group(1).strip())
        if not is_image_path(candidate):
            return match.group(0)
        try:
            resolved = candidate.resolve()
            if boundary is not None and boundary not in resolved.parents:
                return match.group(0)
        except OSError:
            return match.group(0)
        collected.append(str(resolved))
        return ''

    cleaned = _MARKER.sub(replace, str(text or ''))
    return cleaned.strip(), collected


# Images the owner drops or pastes into the dashboard chat
# The dashboard puts uploads ahead of the typed text as
# "[File đính kèm để ĐỌC (đường dẫn):\n- <path>\n...]" (dashboard/app.js `tinDocFile`). A CLI engine
# opens those paths with its own tools. An API engine only had `naota_describe_image`, which looked
# through the signed-in ChatGPT plan and only inside the brain, while uploads live outside it, so on
# an API key a pasted screenshot was never seen. The customer-bot rule applies here as well: the image
# travels in the turn and the model running it looks.
_UPLOAD_BLOCK = re.compile(r'\[File đính kèm để ĐỌC \(đường dẫn\):\n((?:- [^\n]+\n?)+)')

# Read by the model, hence English (docs/quy-uoc-dev.md). The path stays in the text so a reply can
# still embed or save the file.
UPLOAD_IMAGE_NOTE = (
    '[The attached image(s) above are included in this message: look at them directly. No tool is '
    'needed to see them.]'
)
UPLOAD_IMAGE_DROPPED = (
    '[This model did not accept image input, so the attached image(s) were removed from this '
    'message. Tell the user plainly that this model cannot see images and suggest a model that can; '
    'never describe an image you have not seen.]'
)


def _permitted(allowed, path: str) -> bool:
    if allowed is None:
        return True
    try:
        return bool(allowed(path))
    except Exception:  # noqa: BLE001 - a failing check means the file is not sent
        return False


def upload_image_paths(text, allowed=None) -> list[str]:
    """Image paths from the dashboard upload block of `text`, in order, `MAX_IMAGES` at most.

    `allowed(path)` must accept each one; the caller passes the hub's own-upload check, so a turn
    only ever sends its own uploads.
    """
    picked: list[str] = []
    for block in _UPLOAD_BLOCK.finditer(str(text or '')):
        for line in block.group(1).splitlines():
            path = line[2:].strip() if line.startswith('- ') else ''
            if not path or not is_image_path(path) or not _permitted(allowed, path):
                continue
            if path not in picked:
                picked.append(path)
    return picked[:MAX_IMAGES]


def attach_upload_images(messages, allowed=None) -> tuple[list, bool]:
    """(messages, whether images were attached).

    When the LAST message is the user's plain text with an upload block, it becomes text plus image
    parts. Anything else, and the case where no image loads, comes back unchanged.
    """
    history = list(messages or [])
    if not history:
        return history, False
    last = history[-1]
    if not isinstance(last, dict) or last.get('role') != 'user':
        return history, False
    typed = last.get('content')
    if not isinstance(typed, str):
        return history, False
    paths = upload_image_paths(typed, allowed)
    if not paths:
        return history, False
    parts = user_parts(f'{typed}\n\n{UPLOAD_IMAGE_NOTE}', paths)
    if not parts:
        return history, False
    history[-1] = dict(last, content=parts)
    return history, True


def drop_upload_images(messages) -> list:
    """Retry after a model refused images: images removed and their note swapped for one saying so."""
    cleaned = strip_images(messages)
    if not cleaned:
        return cleaned
    last = cleaned[-1]
    if isinstance(last, dict) and isinstance(last.get('content'), str):
        swapped = last['content'].replace(UPLOAD_IMAGE_NOTE, UPLOAD_IMAGE_DROPPED)
        cleaned[-1] = dict(last, content=swapped)
    return cleaned


# An image too large for the provider: shrink it and resend the same turn
# The approach follows Hermes Agent (MIT, Nous Research), agent/conversation_compression_image_shrink.py
# (`parse_payload_limit_bytes`, `_water_fill_per_image_budget`, `compute_payload_image_target_bytes`).
# A provider that rejects a request for its SIZE (HTTP 413, "image too large", "payload exceeds 10 MB")
# can see images; the photo was just too heavy. That error used to be treated like a model without
# eyes: the owner's chat told the model to say it cannot see, and a customer bot paid another brain to
# look. Now one smaller copy goes to the same model first.
_SIZE_ERROR = re.compile(
    r'\b413\b|too[ _]large|too big|request_too_large|image_too_large|payload|'
    r'exceed\w*[^.\n]{0,60}?(?:\d+(?:\.\d+)?\s*(?:bytes?|kib|kb|mib|mb)\b|\bsize\b)',
    re.I,
)
_BYTE_SIZE = re.compile(r'\b(\d+(?:\.\d+)?)\s*(bytes?|kib|kb|mib|mb|gib|gb)\b', re.I)
_BYTES_PER_UNIT = {
    'byte': 1,
    'bytes': 1,
    'kb': 1024,
    'kib': 1024,
    'mb': 1024**2,
    'mib': 1024**2,
    'gb': 1024**3,
    'gib': 1024**3,
}
_SMALLEST_CAP = 64 * 1024
_LARGEST_CAP = 512 * 1024**2
# Base64 characters; any smaller and a photo stops being legible.
SHRINK_MIN_PER_IMAGE = 96 * 1024
# When the error names no cap, aim for images under half their current size.
SHRINK_DEFAULT_RATIO = 0.45
_RETRY_SIDES = (1280, 1024, 768, 512)
_RETRY_QUALITIES = (80, 65, 50)

# Classification follows Hermes Agent (MIT, Nous Research), agent/error_classifier.py (`_TOKEN_COUNT`,
# `_BYTE_QUANTITY`, the 413 handler). A 413 or "too large" names A limit, not which one. Groq answers a
# request over its tokens-per-minute budget with "413 Request too large ... on tokens per minute (TPM)"
# and a context overflow says "exceeds the available context size"; a smaller photo fixes neither and
# the shrink retry only burned another request against the same per-minute wall. A byte quantity or a
# body-too-large phrase still marks a byte cap even with token or throttle words around it
# ("Max body size is 20MB (about 1,000,000 tokens)").
_BYTE_QUANTITY = re.compile(r'\b\d+(?:\.\d+)?\s*(?:bytes?|kib|kb|mib|mb|gib|gb)\b', re.I)
_BODY_TOO_LARGE = re.compile(
    r'request entity too large|payload too large|request_too_large|image_too_large|request exceeds the maximum size|'
    r'(?:image|media|request body|body size|payload size|request size)(?: is)? (?:too large|too big)|'
    r'image (?:size |dimensions )?exceed|make sure your payload is below',
    re.I,
)
_TOKEN_CAP = re.compile(
    r'\(tpm\)|\b(?:\d[\d,]*[km]?\s*tokens?|tokens?\s*(?:per minute|/min|limit)|too many tokens|prompt is too long|'
    r'(?:maximum )?context (?:length|size|window)|maximum context)\b',
    re.I,
)
_THROTTLE = re.compile(
    r'rate[ _]limit|too many requests|requests per minute|\(rpm\)|try again in', re.I
)


def is_size_error(text) -> bool:
    """Whether a provider error says the request, or an image in it, was too BIG in bytes.

    Not the same as refusing images altogether, nor as a token or rate limit that a smaller photo
    would not cure.
    """
    message = str(text or '')
    if _SIZE_ERROR.search(message) is None:
        return False
    if _BYTE_QUANTITY.search(message) or _BODY_TOO_LARGE.search(message):
        return True
    return not (_TOKEN_CAP.search(message) or _THROTTLE.search(message))


def parse_payload_limit_bytes(text):
    """The byte cap a size error states, or None.

    With two sizes ("18.5 MB exceeds 10 MB") the smaller one is the cap, because the error only fires
    when what was sent exceeds it.
    """
    sizes = []
    for amount, unit in _BYTE_SIZE.findall(str(text or '')):
        size = int(float(amount) * _BYTES_PER_UNIT.get(unit.lower(), 0))
        if _SMALLEST_CAP <= size <= _LARGEST_CAP:
            sizes.append(size)
    return min(sizes) if sizes else None


def _per_image_ceiling(lengths: list[int], total_budget: int):
    """A single per-image ceiling that fits `lengths` under `total_budget`, sparing the small ones.

    None when no image is above it.
    """
    left = total_budget
    ordered = sorted(lengths)
    count = len(ordered)
    for position, size in enumerate(ordered):
        fair_share = left // (count - position)
        if size > fair_share:
            ceiling = max(SHRINK_MIN_PER_IMAGE, fair_share)
            return ceiling if ordered[-1] > ceiling else None
        left -= size
    return None


def _image_parts(messages):
    """Yield (message index, part index, mime, base64) for every inline image."""
    for message_index, message in enumerate(messages or []):
        content = message.get('content') if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for part_index, part in enumerate(content):
            if not _is_image_part(part):
                continue
            match = _data_url_match(part)
            if match:
                yield message_index, part_index, match.group(1), match.group(2)


def _serialized_len(messages) -> int:
    try:
        return len(json.dumps(messages, ensure_ascii=False))
    except (TypeError, ValueError):
        return 0


def shrink_target(messages, error_text: str = ''):
    """Per-image base64 ceiling for the retry, or None when smaller images cannot help.

    That is the case with no images, or when the text alone already exceeds the stated cap.
    """
    lengths = [len(data) for _, _, _, data in _image_parts(messages)]
    if not lengths:
        return None
    image_total = sum(lengths)
    cap = parse_payload_limit_bytes(error_text)
    if cap is None:
        return _per_image_ceiling(lengths, int(image_total * SHRINK_DEFAULT_RATIO))
    other_bytes = max(0, _serialized_len(messages) - image_total)
    if other_bytes >= cap:
        return None
    # Keep 30% of the cap for the system prompt, tool schemas and JSON framing.
    room = int(cap * 0.70) - other_bytes
    if room <= 0:
        room = int((cap - other_bytes) * 0.85)
    budget = min(max(room, SHRINK_MIN_PER_IMAGE * len(lengths)), int(image_total * 0.65))
    return _per_image_ceiling(lengths, budget)


def _smaller_jpeg(data: str, target: int):
    """A smaller JPEG of one base64 image: within `target` characters when possible, else the smallest
    attempt. None without Pillow, or for bytes Pillow cannot open."""
    try:
        from PIL import Image

        picture = _flatten_to_rgb(_open_first_frame(base64.b64decode(data), Image), Image)
    except Exception:  # noqa: BLE001 - no Pillow, or not an image: nothing to shrink
        return None
    smallest = None
    longest = max(picture.size)
    for side in _RETRY_SIDES:
        resized = _scaled(picture, side, Image) if side < longest else picture
        for quality in _RETRY_QUALITIES:
            attempt = _jpeg_b64(resized, quality)
            if smallest is None or len(attempt) < len(smallest):
                smallest = attempt
            if len(attempt) <= target:
                return attempt
    return smallest


def _with_image(messages: list, message_index: int, part_index: int, data: str) -> None:
    """Swap one image part for a JPEG copy, copying the message and its content list first."""
    content = list(messages[message_index]['content'])
    part = content[part_index]
    image_url = dict(part.get('image_url') or {}, url=f'data:image/jpeg;base64,{data}')
    content[part_index] = dict(part, image_url=image_url)
    messages[message_index] = dict(messages[message_index], content=content)


def shrink_images(messages, error_text: str = '') -> tuple[list, bool]:
    """(messages, whether the images became materially smaller), never changing the list passed in.

    False means a retry would just meet the same error, so the caller carries on as before (drop the
    images, or borrow another brain's eyes).
    """
    target = shrink_target(messages, error_text)
    if target is None:
        return list(messages or []), False
    updated = list(messages or [])
    size_before = 0
    size_after = 0
    for message_index, part_index, _mime, data in list(_image_parts(updated)):
        size_before += len(data)
        smaller = _smaller_jpeg(data, target) if len(data) > target else None
        if not smaller or len(smaller) >= len(data):
            size_after += len(data)
            continue
        size_after += len(smaller)
        _with_image(updated, message_index, part_index, smaller)
    # Less than 5% smaller is the same request again, and the same error.
    if not size_before or size_after > size_before * 0.95:
        return list(messages or []), False
    return updated, True
