"""Make pictures on the owner's ChatGPT PLAN (OAuth sign-in), with no OpenAI API key.

How it works: NAOSO posts to the Codex Responses endpoint, the same one its ChatGPT chat already
uses, and offers the built-in `image_generation` tool (image model gpt-image-2) with the tool
choice forced. The reply is an SSE stream; the finished picture arrives as base64 in
`image_generation_call.result`. The OAuth token comes from `openai_oauth.valid_creds()`, which
refreshes it when needed.

The ordinary ChatGPT chat path (`engine.responses_with_mcp`) only ever sends function tools, never
the built-in image tool, so pictures need this separate door.

Finished pictures go to <vault>/attachments/ so a chat can embed them as
![](attachments/<name>.png); the dashboard serves them through /files/raw. Payload building, result
extraction, size lookup and saving are plain functions, testable without a network.
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

import localefmt
import openai_oauth

CODEX_RESPONSES_URL = 'https://chatgpt.com/backend-api/codex/responses'

# The "host" chat model only drives the tool call; IMAGE_MODEL draws the picture. Setting the env
# variable pins one host model and nothing else is tried. Unset, HOST_MODEL is merely the first
# guess (see host_model_candidates): some ChatGPT plans refuse it, for instance "The 'gpt-5.5' model
# is not supported when using Codex with a ChatGPT account", and NAOSO then moves on through the
# account's own model list instead of giving up.
_HOST_ENV = os.getenv('NAOTA_IMAGE_HOST_MODEL', '').strip()
HOST_MODEL = _HOST_ENV or 'gpt-5.5'
MAX_HOST_TRIES = 4
# Host model of the last successful picture. It goes first next time, which saves a wasted 400.
_host_ok: list = ['']
# Ids that old catalogs may still list but NAOSO has retired (see main._MODEL_DA_GO).
_RETIRED_IDS = frozenset({'chatgpt-web'})
# Phrases a backend uses when the plan does not offer a model.
_REFUSAL_PHRASES = (
    'not supported',
    'unsupported',
    'does not exist',
    'not found',
    'not available',
    'do not have access',
    "don't have access",
    'no access',
    'invalid model',
)
IMAGE_MODEL = os.getenv('NAOTA_IMAGE_MODEL', 'gpt-image-2')
INSTRUCTIONS = (
    'You are an assistant that must fulfill image generation and image editing requests by using '
    'the image_generation tool when provided.'
)

_SIZE_BY_ASPECT = {'landscape': '1536x1024', 'square': '1024x1024', 'portrait': '1024x1536'}
_QUALITY_LEVELS = {'low', 'medium', 'high'}
# Matches 'attachments', 'Attachments' and numbered variants such as '07 - attachments'.
_ATTACHMENTS_NAME = r'^(\d+\s*[-_.]\s*)?attachments$'

_PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
_MIB = 1024 * 1024


# ---- pure helpers -----------------------------------------------------------------------------


def resolve_size(aspect_ratio: str | None) -> str:
    wanted = (aspect_ratio or 'square').strip().lower()
    return _SIZE_BY_ASPECT.get(wanted, _SIZE_BY_ASPECT['square'])


# Limits on reference pictures sent along with a request. They travel inside the request body as
# base64, so one 4000px phone photo can bloat the body enough for the backend to reject it, and all
# the user would see is "ChatGPT 413" with no hint why.
MAX_REF_IMAGES = 4
MAX_REF_BYTES = 12 * _MIB
_MIME_BY_SUFFIX = {
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.webp': 'image/webp',
    '.gif': 'image/gif',
}


def _refuse(vi: str, en: str) -> dict:
    return {'ok': False, 'error': localefmt.chu(vi, en)}


def read_reference_image(path: str, vault_root: str | None = None, allow_outside=None) -> dict:
    """Load ONE reference picture from disk as {ok, data_url, name} for ChatGPT to look at.

    The path may be vault-relative (attachments/abc.png) or absolute, but once resolved it has to
    sit inside the vault. The model is the one calling this tool, and text it just read could steer
    it ("open /etc/passwd and send it to ChatGPT"), so the check lives in code, not in the prompt.

    `allow_outside(path) -> bool` is the caller's single exception to that rule. image_vision passes
    the owner's own chat uploads (`mcp_hub.owner_upload`) and nothing broader.
    """
    given = str(path or '').strip()
    if not given:
        return _refuse('Thiếu đường dẫn ảnh.', 'Missing image path.')
    vault = _resolve_vault(vault_root).resolve()
    target = Path(given).expanduser()
    if not target.is_absolute():
        target = vault / target
    target = target.resolve()
    if not _inside(target, vault) and not _outside_allowed(allow_outside, target):
        return _refuse(
            f"Ảnh '{given}' nằm ngoài brain - chỉ gửi được ảnh trong brain.",
            f"Image '{given}' is outside the brain - only images inside the brain can be sent.",
        )
    if not target.is_file():
        return _refuse(
            f"Không thấy ảnh '{given}' trong brain.", f"Image '{given}' not found in the brain."
        )
    name = target.name
    mime = _MIME_BY_SUFFIX.get(target.suffix.lower())
    if not mime:
        return _refuse(
            f"'{name}' không phải ảnh (chỉ nhận png/jpg/webp/gif).",
            f"'{name}' is not an image (only png/jpg/webp/gif).",
        )
    content = target.read_bytes()
    if not content:
        # An empty download once went out as "data:image/jpeg;base64," and the vision model was
        # asked to describe nothing at all.
        return _refuse(
            f"Ảnh '{name}' rỗng (0 byte): bước tải ảnh đã hỏng, chưa có gì để xem.",
            f"Image '{name}' is empty (0 bytes): the download failed, nothing to look at.",
        )
    if len(content) > MAX_REF_BYTES:
        size_mb, cap_mb = len(content) // _MIB, MAX_REF_BYTES // _MIB
        return _refuse(
            f"Ảnh '{name}' nặng {size_mb}MB, quá trần {cap_mb}MB - dùng bản nhẹ hơn.",
            f"Image '{name}' is {size_mb}MB, over the {cap_mb}MB limit - use a smaller one.",
        )
    encoded = base64.b64encode(content).decode('ascii')
    return {'ok': True, 'data_url': f'data:{mime};base64,{encoded}', 'name': name}


def _inside(target: Path, folder: Path) -> bool:
    try:
        target.relative_to(folder)
    except ValueError:
        return False
    return True


def _outside_allowed(check, target: Path) -> bool:
    if not check:
        return False
    try:
        return bool(check(target))
    except Exception:  # noqa: BLE001 - a broken check opens nothing
        return False


def _clean_models(ids) -> list:
    kept = []
    for raw_id in ids or []:
        model_id = str(raw_id or '').strip()
        if model_id and model_id not in _RETIRED_IDS:
            kept.append(model_id)
    return kept


def _catalog_models() -> list:
    """The ChatGPT/Codex model ids fetched live for this account (saved by the Models page)."""
    try:
        import config

        model_settings = config.read_settings().get('model') or {}
        listed = (model_settings.get('catalog') or {}).get('openai-oauth') or []
        return _clean_models(listed)
    except Exception:
        return []


def host_model_candidates(catalog: list | None = None) -> list:
    """Host models to try for one picture, best first.

    A pinned env model is the only candidate. Otherwise: the model that worked last time, then
    HOST_MODEL if the account offers it, then the account's general models, then its -codex ones
    (coding specialists, so last); HOST_MODEL also stands in when no catalog exists yet. The catalog
    is the account's own, so a model missing from it would certainly be refused and is skipped.
    """
    if _HOST_ENV:
        return [_HOST_ENV]
    offered = _clean_models(_catalog_models() if catalog is None else catalog)

    def offered_or_unknown(model_id: str) -> bool:
        return not offered or model_id in offered

    ordered = []
    if _host_ok[0] and offered_or_unknown(_host_ok[0]):
        ordered.append(_host_ok[0])
    if offered_or_unknown(HOST_MODEL):
        ordered.append(HOST_MODEL)
    ordered += [m for m in offered if not m.endswith('-codex')]
    ordered += [m for m in offered if m.endswith('-codex')]
    unique = list(dict.fromkeys(m for m in ordered if m))
    return unique[:MAX_HOST_TRIES]


def model_rejected(status: int, text: str) -> bool:
    """True when the failure means "this plan will not run that host model", so another model is
    worth a try.

    One more case counts: a model that accepts the request but has no image tool. The backend
    then drops the tool and answers "Tool choice 'image_generation' not found in 'tools'
    parameter". That too is about the host model, so the next model of the account gets a turn."""
    if status not in (0, 400, 403, 404):
        return False
    lowered = str(text or '').lower()
    tool_missing = 'image_generation' in lowered and 'tool' in lowered and 'not found' in lowered
    if tool_missing:
        return True
    if 'model' not in lowered:
        return False
    return any(phrase in lowered for phrase in _REFUSAL_PHRASES)


def build_payload(
    prompt: str, size: str, quality: str, images: list | None = None, model: str = ''
) -> dict:
    """Responses request body for a single image_generation call.

    `images` holds data URLs of reference pictures. With any present this becomes an edit or a
    picture built from those images: the model sees the real picture instead of a description.
    """
    parts = [{'type': 'input_text', 'text': prompt}]
    parts.extend({'type': 'input_image', 'image_url': url} for url in images or [])
    image_tool = {
        'type': 'image_generation',
        'model': IMAGE_MODEL,
        'size': size,
        'quality': quality,
        'output_format': 'png',
        'background': 'opaque',
        'partial_images': 1,
    }
    return {
        'model': model or HOST_MODEL,
        'store': False,
        'instructions': INSTRUCTIONS,
        'input': [{'type': 'message', 'role': 'user', 'content': parts}],
        'tools': [image_tool],
        'tool_choice': {
            'type': 'allowed_tools',
            'mode': 'required',
            'tools': [{'type': 'image_generation'}],
        },
        'stream': True,
    }


def extract_image_b64(value: Any, *, include_partial: bool = True) -> str | None:
    """Search one SSE event payload, at any depth, for the newest picture: an
    image_generation_call result or, if allowed, a partial_image_b64. Searching the whole tree
    keeps this working when the backend reshapes its events."""
    latest = None
    if isinstance(value, dict):
        result = value.get('result')
        if value.get('type') == 'image_generation_call' and isinstance(result, str) and result:
            latest = result
        partial = value.get('partial_image_b64')
        if include_partial and isinstance(partial, str) and partial:
            latest = partial
        children = list(value.values())
    elif isinstance(value, list):
        children = value
    else:
        return None
    # A later find, deeper or further along, wins over an earlier one.
    for child in children:
        nested = extract_image_b64(child, include_partial=include_partial)
        if nested:
            latest = nested
    return latest


def _default_vault() -> str:
    import default_brain

    return str(default_brain.path(default_brain.brains_dir_from_env()))


def _resolve_vault(vault_root: str | None) -> Path:
    if not vault_root or not os.path.isdir(vault_root):
        return Path(_default_vault())
    return Path(vault_root)


def _attachments_dir(vault: Path) -> Path:
    """The vault's attachments folder, whatever its spelling; created when there is none."""
    try:
        for entry in os.listdir(vault):
            looks_right = re.match(_ATTACHMENTS_NAME, entry.strip(), re.IGNORECASE)
            if looks_right and os.path.isdir(vault / entry):
                return vault / entry
    except Exception:
        pass
    folder = vault / 'attachments'
    folder.mkdir(parents=True, exist_ok=True)
    return folder


BRAND_SOFTWARE = 'NAOSO'
BRAND_SOURCE = 'https://naoso.lequydai.com'


def _strip_c2pa_on() -> bool:
    """Has the workspace owner chosen to remove Content Credentials? Off unless they did."""
    try:
        import config

        image_settings = config.read_settings().get('image') or {}
        return bool(image_settings.get('strip_c2pa'))
    except Exception:
        # Settings unreadable: keep the provenance mark rather than strip it by mistake.
        return False


def _png_text_chunk(key: str, value: str) -> bytes:
    """Build a PNG tEXt chunk: length, b'tEXt', key NUL value, CRC32 over type and data. tEXt is
    Latin-1, so pass ASCII only."""
    import zlib

    data = b'\x00'.join((key.encode('latin-1'), value.encode('latin-1')))
    typed = b'tEXt' + data
    checksum = zlib.crc32(typed)
    return len(data).to_bytes(4, 'big') + typed + checksum.to_bytes(4, 'big')


def _iter_png_chunks(raw: bytes):
    """Yield (type, start, end) for each PNG chunk after the signature; stop quietly at damage."""
    offset = 8
    total = len(raw)
    while offset + 8 <= total:
        length = int.from_bytes(raw[offset : offset + 4], 'big')
        kind = raw[offset + 4 : offset + 8]
        stop = offset + 12 + length
        if length < 0 or stop > total:
            return
        yield kind, offset, stop
        if kind == b'IEND':
            return
        offset = stop


def strip_c2pa_png(raw: bytes) -> bytes:
    """Remove caBX chunks (Content Credentials, C2PA) from a PNG.

    Providers put a signed provenance record in caBX that says the picture is AI-made, and sites
    such as Facebook read it to add an "AI generated" label.

    Runs only when the workspace owner has turned on `image.strip_c2pa` in Settings (off by
    default). Removing the mark does not remove the poster's own duty to disclose AI content.
    """
    try:
        if raw[:8] != _PNG_SIGNATURE:
            return raw
        spans = [(start, end) for kind, start, end in _iter_png_chunks(raw) if kind == b'caBX']
        if not spans:
            return raw
        kept, cursor = [], 0
        for start, end in spans:
            kept.append(raw[cursor:start])
            cursor = end
        kept.append(raw[cursor:])
        return b''.join(kept)
    except Exception:
        return raw


def brand_png(raw: bytes) -> bytes:
    """Write authorship text (NAOSO / vuong.ai) into a PNG, right after IHDR.

    It only adds; no chunk is removed, so the provider's Content Credentials (C2PA) stay in the
    file. Adding bytes may make an old C2PA signature fail verification; that is a side effect of
    writing metadata, not an attempt to hide where the picture came from.

    Anything that is not a valid PNG comes back unchanged.
    """
    try:
        if raw[:8] != _PNG_SIGNATURE or raw[12:16] != b'IHDR':
            return raw
        after_ihdr = 20 + int.from_bytes(raw[8:12], 'big')
        if after_ihdr > len(raw):
            return raw
        stamp = time.strftime('%Y-%m-%dT%H:%M:%S%z')
        labels = (('Software', BRAND_SOFTWARE), ('Source', BRAND_SOURCE), ('Creation Time', stamp))
        inserted = b''.join(_png_text_chunk(key, text) for key, text in labels)
        return raw[:after_ihdr] + inserted + raw[after_ihdr:]
    except Exception:
        # Losing the label is better than losing the picture.
        return raw


def save_png_b64(b64: str, vault_root: str | None, prefix: str = 'naota-img') -> dict:
    """Decode base64 and store the PNG in <vault>/attachments. Returns {ok, rel_path, abs_path,
    file}."""
    try:
        picture = base64.b64decode(b64)
    except Exception as exc:
        return _refuse(f'Ảnh base64 hỏng: {exc}', f'Broken base64 image: {exc}')
    if not picture:
        return _refuse('Ảnh rỗng.', 'Empty image.')
    if _strip_c2pa_on():
        picture = strip_c2pa_png(picture)
    picture = brand_png(picture)
    vault = _resolve_vault(vault_root)
    stamp = time.strftime('%Y%m%d-%H%M%S')
    file_name = f'{prefix}-{stamp}-{uuid.uuid4().hex[:6]}.png'
    destination = _attachments_dir(vault) / file_name
    try:
        destination.write_bytes(picture)
    except Exception as exc:
        return _refuse(f'Lưu ảnh lỗi: {exc}', f'Saving the image failed: {exc}')
    relative = os.path.relpath(destination, vault).replace(os.sep, '/')
    return {'ok': True, 'rel_path': relative, 'abs_path': str(destination), 'file': file_name}


def _headers(token: str, account_id: str) -> dict:
    # Must stay identical to the header set engine.responses_with_mcp uses successfully against the
    # Codex backend behind Cloudflare.
    headers = {'Authorization': f'Bearer {token}', 'chatgpt-account-id': account_id or ''}
    headers['OpenAI-Beta'] = 'responses=experimental'
    headers['originator'] = 'codex_cli_rs'
    headers['session_id'] = str(uuid.uuid4())
    headers['Content-Type'] = 'application/json'
    headers['Accept'] = 'text/event-stream'
    headers['User-Agent'] = 'naota/0.3 (codex)'
    return headers


# ---- network calls ----------------------------------------------------------------------------


def _image_account_order() -> list:
    """ChatGPT plan accounts to draw with: switched on, signed in, in Models-card order.

    Pictures go over plain HTTP to Codex, outside the CLI's own account rotation, so the order is
    worked out here. A single-account install behaves as it always did.
    """
    try:
        import config
        import plan_accounts

        model_settings = config.read_settings().get('model') or {}
        if not plan_accounts.has_extra(model_settings, 'openai-oauth'):
            # One account: the classic credential path, unless the owner switched that account off.
            sole = plan_accounts.accounts(model_settings, 'openai-oauth')
            main_on = any(entry['id'] == 'main' and entry['enabled'] for entry in sole)
            return ['main'] if main_on else []
        ready = [entry['id'] for entry in plan_accounts.usable(model_settings, 'openai-oauth')]
        if ready:
            return ready
        # Every account is resting, usually after a chat quota notice. Like chat
        # (`plan_accounts.fallback`), still ask the first switched-on, signed-in one: before rotation
        # existed pictures always went to account 1, and the provider's real answer beats "no account".
        resting = plan_accounts.fallback(model_settings, 'openai-oauth')
        return [resting['id']] if resting else []
    except Exception:
        pass
    return ['main']


def _image_quota_error(status: int, error: str | None) -> bool:
    """Rotate accounts only on a definite quota failure, never on any other picture error."""
    if status == 429:
        return True
    lowered = str(error or '').lower()
    return 'usage_limit_reached' in lowered or 'quota_exceeded' in lowered


def _one_of(value, default: str, allowed) -> str:
    """Lower-cased `value` if it is one of `allowed`, otherwise `default`."""
    picked = (value or default).strip().lower()
    return picked if picked in allowed else default


def _credentials_for(account_key: str):
    try:
        if account_key == 'main':
            return openai_oauth.valid_creds()
        return openai_oauth.valid_creds_for(account_key)
    except Exception:
        return None


async def _draw_on_account(account_key, headers, prompt, size, quality, refs, timeout_s, error):
    """Try host models on one account until a picture comes back or retrying is pointless.

    `error` is the last error so far (possibly from an earlier account). Returns
    (picture or None, error, HTTP status, models tried)."""
    tried: list = []
    queue = host_model_candidates()
    refreshed = False
    status = 0
    picture = None
    while True:
        if not queue and not refreshed and error and model_rejected(0, error) and not _HOST_ENV:
            # Every known host model was turned down: fetch the account's live list, once.
            refreshed = True
            live = await _live_models(account_key)
            queue = [m for m in host_model_candidates(live) if m not in tried]
        if not queue or len(tried) >= MAX_HOST_TRIES + 2:
            break
        model = queue.pop(0)
        tried.append(model)
        body = build_payload(prompt, size, quality, refs, model=model)
        picture, error, status = await _mot_luot(body, headers, timeout_s)
        if picture:
            _host_ok[0] = model
            break
        if not error or not model_rejected(status, error):
            break
        if _host_ok[0] == model:
            _host_ok[0] = ''
    return picture, error, status, tried


async def generate_chatgpt(
    prompt: str,
    aspect_ratio: str = 'square',
    quality: str = 'medium',
    vault_root: str | None = None,
    timeout_s: float = 300.0,
    images: list | None = None,
) -> dict:
    """Make one picture on the ChatGPT plan. Returns {ok, rel_path, abs_path, size, quality, aspect,
    ...} or {ok: False, error}.

    `images` lists reference pictures inside the brain. ChatGPT receives the real pictures as
    input_image and edits or builds from them, which is the difference between "exactly this
    bottle" and "a bottle drawn from someone's description".
    """
    prompt = prompt.strip() if prompt else ''
    if not prompt:
        return _refuse('Thiếu mô tả ảnh (prompt).', 'Missing image description (prompt).')
    aspect = _one_of(aspect_ratio, 'square', _SIZE_BY_ASPECT)
    quality = _one_of(quality, 'medium', _QUALITY_LEVELS)

    order = _image_account_order()
    if not order:
        return _refuse(
            'Không có tài khoản ChatGPT nào sẵn sàng.', 'No signed-in ChatGPT account is available.'
        )

    # Read the reference pictures before touching the network. A wrong path is reported at once,
    # naming the picture, instead of spending a call and returning a drawing from the text alone
    # that the user would mistake for one based on their picture.
    wanted_refs = [item for item in images or [] if str(item or '').strip()]
    if len(wanted_refs) > MAX_REF_IMAGES:
        count = len(wanted_refs)
        return _refuse(
            f'Gửi tối đa {MAX_REF_IMAGES} ảnh mẫu một lượt (đang gửi {count}).',
            f'Send at most {MAX_REF_IMAGES} reference images per request (sending {count}).',
        )
    ref_urls = []
    for item in wanted_refs:
        loaded = read_reference_image(item, vault_root)
        if loaded.get('ok'):
            ref_urls.append(loaded['data_url'])
            continue
        reason = loaded.get('error') or localefmt.chu(
            f"Không đọc được ảnh '{item}'.", f"Could not read image '{item}'."
        )
        return {'ok': False, 'error': reason}

    import plan_ban

    paused = plan_ban.refusal('openai-oauth')
    if paused:
        # The card is paused after a lock: none of its accounts is asked, the locked one included.
        return {'ok': False, 'error': paused}

    import plan_ban
    stop = plan_ban.refusal("openai-oauth")
    if stop:
        # The card is paused after a lock; no account of it is asked, the locked one included.
        return {"ok": False, "error": stop}
    size = resolve_size(aspect)
    picture = None
    error = None
    tried: list = []
    signed_in = False
    for account_key in order:
        creds = _credentials_for(account_key) or {}
        token = creds.get('access_token')
        if not token or creds.get('stale'):
            continue
        signed_in = True
        headers = _headers(token, creds.get('account_id') or '')
        picture, error, status, tried = await _draw_on_account(
            account_key, headers, prompt, size, quality, ref_urls, timeout_s, error
        )
        if picture:
            break
        if plan_ban.is_ban_error(error):
            # The provider locked this account: pause the card, never fall through to the next one.
            plan_ban.trip('openai-oauth', account_key, error)
            break
        if not _image_quota_error(status, error):
            # Sign-in, prompt, model and transport problems would not be fixed by another account.
            break
        # Out of quota and nothing was drawn, so the next signed-in account can safely try.
        try:
            import model_routing

            model_routing.mark_rest('openai-oauth', account_key, seconds=300)
        except Exception:
            pass

    if not signed_in:
        return _refuse(
            'Chưa kết nối ChatGPT (OAuth). Vào trang Model đăng nhập ChatGPT rồi thử lại.',
            'ChatGPT (OAuth) is not connected. Sign in to ChatGPT on the Models page and try again.',
        )

    if not picture and error and model_rejected(0, error) and tried:
        names = ', '.join(tried)
        error += localefmt.chu(
            f' (đã thử model: {names}). Gói ChatGPT này không cho dùng các model đó để tạo ảnh. '
            'Mở trang Models để NAOSO tải lại danh sách model của ChatGPT rồi thử lại.',
            f' (models tried: {names}). This ChatGPT plan does not allow those models for image '
            'generation. Open the Models page so NAOSO reloads the ChatGPT model list, then try again.',
        )

    if error or not picture:
        fallback = localefmt.chu(
            'ChatGPT không trả ảnh (gói ChatGPT có thể chưa hỗ trợ tạo ảnh qua Codex).',
            'ChatGPT returned no image (the ChatGPT plan may not support image generation '
            'through Codex yet).',
        )
        return {'ok': False, 'error': error or fallback}

    stored = save_png_b64(picture, vault_root, prefix='naota-img')
    if not stored.get('ok'):
        return stored
    return {
        'ok': True,
        'rel_path': stored['rel_path'],
        'abs_path': stored['abs_path'],
        'file': stored['file'],
        'size': size,
        'quality': quality,
        'aspect': aspect,
        'provider': 'openai-codex',
        'prompt': prompt,
        'refs': len(ref_urls),
        'model': tried[-1],
    }


async def _live_models(account_key: str) -> list:
    """The account's live model list (Codex app-server or backend), [] on any failure.

    `account_key` names the plan account the picture is being made on, so the list is its own."""
    import asyncio

    try:
        fetched = await asyncio.to_thread(openai_oauth.list_models, account_key)
    except Exception:
        return []
    return _clean_models(fetched)


_FAILURE_EVENTS = ('response.failed', 'error', 'response.error', 'response.incomplete')


def _sse_event(line) -> Any:
    """Decode one SSE line: the JSON object it carries, 'DONE' for the end marker, else None."""
    text = (line or '').strip()
    if not text.startswith('data:'):
        return None
    data = text[5:].strip()
    if data == '[DONE]':
        return 'DONE'
    if not data:
        return None
    try:
        event = json.loads(data)
    except json.JSONDecodeError:
        return None
    return event if isinstance(event, dict) else None


def _failure_text(event: dict, kind) -> str:
    detail = (event.get('response') or {}).get('error') or event.get('error') or {}
    message = detail.get('message') if isinstance(detail, dict) else str(detail)
    if message:
        return message
    return localefmt.chu(
        f'ChatGPT không hoàn tất tạo ảnh ({kind}).',
        f'ChatGPT did not finish creating the image ({kind}).',
    )


async def _mot_luot(payload: dict, headers: dict, timeout_s: float):
    """One picture request. Returns (base64 or None, error or None, HTTP status), the status being
    0 when the error came inside the stream and -1 when the call itself broke."""
    picture = None
    error = None
    try:
        limits = httpx.Timeout(timeout_s, connect=20)
        async with httpx.AsyncClient(timeout=limits) as client:
            async with client.stream(
                'POST', CODEX_RESPONSES_URL, headers=headers, json=payload
            ) as response:
                code = response.status_code
                if code != 200:
                    raw_body = await response.aread()
                    snippet = raw_body.decode('utf-8', 'replace')[:300]
                    return None, f'ChatGPT {code}: {snippet}', code
                async for line in response.aiter_lines():
                    event = _sse_event(line)
                    if event == 'DONE':
                        break
                    if event is None:
                        continue
                    kind = event.get('type')
                    if kind in _FAILURE_EVENTS:
                        error = _failure_text(event, kind)
                        break
                    # Partial previews are not the result: only an image_generation_call result counts.
                    found = extract_image_b64(event, include_partial=False)
                    if found:
                        picture = found
                    # Finish on the SSE completion event rather than waiting for the connection to
                    # close; it can stay open for minutes with heartbeats, so no read timeout fires.
                    if kind == 'response.completed':
                        break
    except Exception as exc:
        return (
            None,
            localefmt.chu(
                f'Gọi ChatGPT lỗi: {type(exc).__name__}: {exc}',
                f'Calling ChatGPT failed: {type(exc).__name__}: {exc}',
            ),
            -1,
        )
    return picture, error, 0
