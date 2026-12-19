"""Pictures a dedicated bot attaches to its reply, and the gates they must pass.

History: bot turns used to return `"files": []` (`main._bot_ket`), so no bot on any channel could
send a picture although the Telegram, Slack and WhatsApp transports could already deliver `files`.
Naota still refuses to attach whatever files a turn happened to produce
(`main._bot_tra_loi_co_tool`): when a stranger is steering the model, that is how data leaks.

A bot therefore sends a picture only when its Agent explicitly embeds one as `![caption](target)`
in the reply, and only when the target passes these gates:

  - a file path must resolve INSIDE the bot's own brain, symlinks followed; another brain or the
    rest of the machine is out of reach;
  - it must be an existing image file (`IMAGE_EXTS`). Documents are excluded: a bot allowed to
    quote a document still must not hand out the raw file, and that is a separate decision;
  - each image is at most `MAX_BYTES`, and a reply carries at most `MAX_IMAGES`.

A target that fails is left in the text untouched, so the owner sees in the inbox what the Agent
tried to send.

Web pictures: a shop's POS gives a product photo as a URL, never as a file in the brain, so a bot
limited to files could only answer "I have no picture". A URL is accepted when a read tool of this
same chat's bot turn returned it (`note_tool_result`, called by the hub and the plugin host) or the
documents looked up for the turn contain it, and when no customer ever wrote it. A history read
returns customers' own words as a tool result, which is why the inbox is checked too. A URL the
model invented is never fetched. Downloads go only to a vetted public address on port 80 or 443,
pinned so a DNS answer cannot change between the check and the connection, with every redirect
vetted again. The answer must be an image of at most `MAX_BYTES` arriving within `PICK_DEADLINE_S`,
and it is saved in a pruned cache under the state folder, never in the brain.
"""

from __future__ import annotations

import hashlib
import html
import ipaddress
import json
import os
import re
import secrets
import socket
import threading
import time
from collections import deque
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import channel_context
import ip_safety
import channels

IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.webp', '.gif')
# Pictures per reply: 4, or NAOTA_BOT_MAX_IMAGES when the machine sets it (a room rental may need
# more shots of one room). Kept within 1..MAX_IMAGES_CEILING because each picture is one more
# message under the owner's name, and personal Zalo only remembers the last 20 picture echoes of a
# chat (`zalo_personal_channel.ghi_da_gui_anh`).
DEFAULT_MAX_IMAGES = 4
MAX_IMAGES_CEILING = 20


def max_images_from_env(raw: object = None) -> int:
    """The per-reply cap read from NAOTA_BOT_MAX_IMAGES, or from `raw` when given. Missing or
    not an integer: the default."""
    if raw is None:
        raw = os.environ.get('NAOTA_BOT_MAX_IMAGES', '')
    with suppress(TypeError, ValueError):
        return max(1, min(int(str(raw).strip()), MAX_IMAGES_CEILING))
    return DEFAULT_MAX_IMAGES


MAX_IMAGES = max_images_from_env()
MAX_BYTES = 10 << 20  # 10 MiB, for a file in the brain and for a download alike

# Told to the Agent so it knows it can send pictures and where a picture may come from.
PROMPT_HINT = ''.join(
    (
        '\nSENDING IMAGES: to send a picture to the person you are talking to, put ',
        '![short caption](image) in your answer, at most ',
        str(MAX_IMAGES),
        ' per answer. Where a picture may come from, in this order: a file in your documents ',
        '(path from their root, e.g. attachments/product.jpg); a web image link written in the ',
        'documents shown to you for this question; a web image link a tool of yours returned in ',
        'this turn (a POS or product catalogue: search the product there and use its image link ',
        'as returned). When asked for a picture and a tool could have one, look it up before ',
        'answering. Never make up a path or a link, and never use a link the customer typed. If ',
        'no source has a picture, say plainly that you cannot send one right now; never promise ',
        'to send it later.',
    )
)


REMOTE_TTL_S = 1800  # how long a URL returned by a tool stays sendable; a bot turn is much shorter
REMOTE_MAX = 4000  # remembered URLs across every chat
REMOTE_PER_RESULT = 200  # URLs taken from a single tool result
REMOTE_SCAN_CHARS = 400_000  # how much of one tool result is scanned for URLs
FETCH_TIMEOUT_S = 15  # per connect or read
PICK_DEADLINE_S = 20  # for all web pictures of one reply; a customer is waiting
FETCH_REDIRECTS = 3  # redirects followed before a download gives up
# Default port, 80 or 443 and nothing else, so a URL cannot reach a service listening elsewhere.
FETCH_PORTS = (None, 80, 443)
CACHE_MAX_FILES = 300  # downloaded pictures kept on disk
CACHE_MAX_AGE_S = 7 * 24 * 3600
CACHE_KEEP_YOUNG_S = 600  # newer files are never pruned; a reply may be about to send one
_FETCH_AGENT = 'Mozilla/5.0 (Naota bot image)'
_LINK_PATTERN = re.compile(r"https?://[^\s\"'<>()\[\]{}\\|^`]+", re.IGNORECASE)
_TRAILING_PUNCT = '.,;:!?*_~'
_WEB_TARGET = re.compile(r'^https?://', re.IGNORECASE)
# Some JSON encoders escape URL characters (PHP writes `\/`, Go writes `\u0026`); undo that so a
# URL is seen the way the model will write it back.
_ESCAPED_IN_JSON = {
    '\\/': '/',
    '\\u0026': '&',
    '\\u003d': '=',
    '\\u003D': '=',
    '\\u003f': '?',
    '\\u003F': '?',
}
_EXT_FOR_TYPE = {
    'image/jpeg': '.jpg',
    'image/jpg': '.jpg',
    'image/png': '.png',
    'image/webp': '.webp',
    'image/gif': '.gif',
}
_REDIRECT_CODES = (301, 302, 303, 307, 308)
_remote_guard = threading.Lock()
# Entries are (chat keys, url, time noted).
_remote: deque = deque(maxlen=REMOTE_MAX)


# ---------------------------------------------------------------------------------------------
# URLs a read tool handed to this chat's bot turn
# ---------------------------------------------------------------------------------------------


def _keys_for_chat(chat) -> frozenset:
    from delivery_ledger import chat_keys

    return chat_keys(chat)


def links_in(text: object, limit: int = REMOTE_PER_RESULT) -> list[str]:
    """Distinct http(s) URLs found in `text`, in order of appearance, trailing punctuation removed."""
    scanned = str(text or '')[:REMOTE_SCAN_CHARS]
    for escaped, plain in _ESCAPED_IN_JSON.items():
        scanned = scanned.replace(escaped, plain)
    found: dict[str, None] = {}
    for match in _LINK_PATTERN.finditer(scanned):
        link = match.group(0).rstrip(_TRAILING_PUNCT)
        if len(link) <= 2000:
            found.setdefault(link)
            if len(found) >= limit:
                break
    return list(found)


def _arguments_as_text(args) -> str:
    with suppress(Exception):
        return json.dumps(args, default=str, ensure_ascii=False)
    return str(args)


def _echoes_arguments(link: str, from_args: set) -> bool:
    return link in from_args or any(given and given in link for given in from_args)


def _current_turn():
    import turn_context

    return turn_context.current()


def _remember_links(result, args, turn) -> None:
    active = _current_turn() if turn is None else turn
    if not active or active.get('la_chu') or not active.get('bot_id'):
        return
    keys = _keys_for_chat(active.get('chat_id'))
    shown = result if isinstance(result, str) else repr(result)
    if not keys or shown.startswith('ERROR:'):
        return
    asked_for = set(links_in(_arguments_as_text(args))) if args else set()
    returned = [link for link in links_in(shown) if not _echoes_arguments(link, asked_for)]
    if returned:
        noted_at = time.time()
        with _remote_guard:
            _remote.extend((keys, link, noted_at) for link in returned)


def note_tool_result(result, args=None, turn: dict | None = None) -> None:
    """Record, for the current chat, the URLs a READ tool returned during a dedicated bot's turn.
    The hub and the plugin host call this after each successful read; it never raises.

    Skipped on purpose, since a customer could have planted them:
      - URLs that also appear in the call's arguments (a search repeating its own query);
      - anything outside a bot turn. Only the host sets `bot_id`, and only for bot turns; the
        owner's turns and jobs may surface private URLs a bot talking to strangers must not reach.
    URLs from customers' own messages, which a history or inbox read returns, are refused later in
    `pick` (`_written_by_customer`) wherever they were recorded."""
    # Remembering a link is a side job: it must never fail the tool call that produced it.
    with suppress(Exception):
        _remember_links(result, args, turn)


def remote_allowed(url: str, chat_id: object, extra: Iterable[str] = ()) -> bool:
    """Whether `url` may be sent in this chat: a read tool of its bot turn returned it within
    REMOTE_TTL_S, or it is among `extra` (URLs of the documents looked up for the turn)."""
    link = str(url or '').strip()
    if not link or link in set(extra or ()):
        return bool(link)
    chat = _keys_for_chat(chat_id)
    if not chat:
        return False
    oldest = time.time() - REMOTE_TTL_S
    with _remote_guard:
        return any(
            seen_link == link and seen_at >= oldest and bool(seen_keys & chat)
            for seen_keys, seen_link, seen_at in _remote
        )


def forget_remote() -> None:
    """For tests: forget every recorded URL."""
    with _remote_guard:
        _remote.clear()


def _spellings_of(url: str) -> list[str]:
    """Every spelling a stored copy of the URL may use: verbatim, HTML-unescaped, percent-decoded,
    and with scheme and host lower-cased, since a read tool may return a customer's URL in any."""
    unescaped = html.unescape(url)
    variants = [url, unescaped, unquote(url), unquote(unescaped)]
    parts = None
    with suppress(ValueError):
        parts = urlsplit(url)
    if parts is not None and parts.scheme and parts.netloc:
        lowered = parts._replace(scheme=parts.scheme.lower(), netloc=parts.netloc.lower())
        variants.append(lowered.geturl())
    return [form for form in dict.fromkeys(variants) if form]


def _written_by_customer(url: str, turn_text: str = '') -> bool:
    """True when a customer wrote or sent this URL: in the message being answered, or anywhere in a
    customer message of the inbox (text or metadata; a history read returns those as a tool
    result). Any failure counts as True."""
    spellings = _spellings_of(url)
    message = str(turn_text or '')
    decoded = unquote(message)
    if any(form in message for form in spellings) or any(form in decoded for form in spellings):
        return True
    verdict = True  # an inbox that cannot be asked is treated as "yes, a customer wrote it"
    with suppress(Exception):
        import conversations

        verdict = conversations.customer_wrote(*spellings)
    return verdict


# ---------------------------------------------------------------------------------------------
# Downloading one web picture
# ---------------------------------------------------------------------------------------------


def _without_zone(address) -> str:
    return str(address).split('%', 1)[0]


def _is_public_address(text: str) -> bool:
    parsed = None
    with suppress(ValueError):
        parsed = ipaddress.ip_address(text)
    # is_public_ip judges NAT64 and 6to4 forms by the IPv4 address inside them.
    return parsed is not None and bool(ip_safety.is_public_ip(parsed))


def _public_ip(host: str, port: int) -> str:
    """The address to connect to, provided EVERY address `host` resolves to is public; else ''.
    `fetch_remote` connects to exactly this address, so a short-lived DNS answer cannot slip in
    between the check and the connection."""
    answers = []
    with suppress(OSError, UnicodeError):
        answers = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    addresses = [_without_zone(answer[4][0]) for answer in answers]
    if addresses and all(_is_public_address(address) for address in addresses):
        return addresses[0]
    return ''


def _vet(url: str) -> str:
    """The checked address to connect to for `url`, or '' when it may not be fetched. Allowed:
    http or https, port 80 or 443, no user or password, a public address."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return ''
    web_scheme = parts.scheme in ('http', 'https') and bool(parts.hostname)
    no_login = parts.username is None and parts.password is None
    if not (web_scheme and no_login and port in FETCH_PORTS):
        return ''
    usual_port = 443 if parts.scheme == 'https' else 80
    return _public_ip(parts.hostname, port or usual_port)


def cache_dir() -> Path:
    import config

    return Path(config.STATE_DIR) / 'bot-image-cache'


def _trim_cache(folder: Path) -> None:
    """Hold the cache to CACHE_MAX_FILES files no older than CACHE_MAX_AGE_S. Stale partial
    downloads are removed too, but nothing younger than CACHE_KEEP_YOUNG_S is touched: another
    reply may be writing or sending it."""
    with suppress(OSError):
        checked_at = time.time()
        by_age = sorted(
            (
                (item, checked_at - item.stat().st_mtime)
                for item in folder.iterdir()
                if item.is_file()
            ),
            key=lambda pair: pair[1],
        )
        for rank, (item, age) in enumerate(by_age):
            expendable = (
                age > CACHE_MAX_AGE_S or rank >= CACHE_MAX_FILES or item.name.endswith('.part')
            )
            if expendable and age >= CACHE_KEEP_YOUNG_S:
                item.unlink(missing_ok=True)


def _cached_copy(folder: Path, stem: str) -> str:
    """A previous download of the same URL, touched so the next prune keeps it; '' if none."""
    for ext in dict.fromkeys(_EXT_FOR_TYPE.values()):
        earlier = folder / f'{stem}{ext}'
        if earlier.is_file() and earlier.stat().st_size > 0:
            with suppress(OSError):
                os.utime(earlier)
            return str(earlier)
    return ''


def _declared_length(response) -> int:
    header = response.headers.get('content-length') or 0
    with suppress(ValueError):
        return int(header)
    return 0


def _read_image_body(response, deadline: float) -> bytes | None:
    """The whole body, or None once it passes MAX_BYTES or the deadline."""
    received = bytearray()
    for piece in response.iter_bytes():
        received.extend(piece)
        if len(received) > MAX_BYTES or time.monotonic() > deadline:
            return None
    return bytes(received)


def _save_into_cache(folder: Path, stem: str, ext: str, payload: bytes) -> str:
    folder.mkdir(parents=True, exist_ok=True)
    _trim_cache(folder)
    final = folder / f'{stem}{ext}'
    # Each writer gets its own temporary name, then moves it into place in one step.
    scratch = final.with_name(f'{final.name}.{secrets.token_hex(6)}.part')
    try:
        scratch.write_bytes(payload)
        os.replace(scratch, final)
    finally:
        scratch.unlink(missing_ok=True)
    return str(final)


def _request_once(session, pin, location: str, deadline: float) -> tuple:
    """One GET of a download: ('redirect', next url), ('image', (ext, body)) or ('refused', None)."""
    address = _vet(location)
    remaining = deadline - time.monotonic()
    if not address or remaining <= 0:
        return 'refused', None
    target, pinned_headers, extensions = pin(location, address)
    headers = {**pinned_headers, 'User-Agent': _FETCH_AGENT}
    wait = min(FETCH_TIMEOUT_S, max(0.5, remaining))
    with session.stream(
        'GET', target, headers=headers, extensions=extensions, timeout=wait
    ) as response:
        moved_to = response.headers.get('location')
        if response.status_code in _REDIRECT_CODES and moved_to:
            return 'redirect', urljoin(location, moved_to)
        if response.status_code != 200:
            return 'refused', None
        mime = str(response.headers.get('content-type') or '').split(';', 1)[0]
        ext = _EXT_FOR_TYPE.get(mime.strip().lower())
        if not ext or _declared_length(response) > MAX_BYTES:
            return 'refused', None
        body = _read_image_body(response, deadline)
    return ('image', (ext, body)) if body else ('refused', None)


def fetch_remote(url: str, deadline: float | None = None) -> str:
    """Download one web picture into the cache and return its path. '' when it is not a public
    image within MAX_BYTES or time runs out (`deadline` is a `time.monotonic()` value). A URL that
    was downloaded before is served from the cache."""
    import httpx
    import web_watch

    if deadline is None:
        deadline = PICK_DEADLINE_S + time.monotonic()
    folder = cache_dir()
    stem = hashlib.sha256(url.encode('utf-8')).hexdigest()[:32]
    earlier = _cached_copy(folder, stem)
    if earlier:
        return earlier
    location = url
    try:
        with httpx.Client(follow_redirects=False, timeout=FETCH_TIMEOUT_S) as session:
            for _attempt in range(FETCH_REDIRECTS + 1):
                kind, value = _request_once(session, web_watch.pinned, location, deadline)
                if kind == 'image':
                    return _save_into_cache(folder, stem, *value)
                if kind != 'redirect':
                    return ''
                location = value
    except Exception:  # noqa: BLE001 - a picture that cannot be downloaded is simply not sent
        return ''
    return ''


# ---------------------------------------------------------------------------------------------
# Taking the pictures out of a reply
# ---------------------------------------------------------------------------------------------


def _is_web_target(target) -> bool:
    return bool(_WEB_TARGET.match(str(target or '').strip()))


def has_web_image(text: str) -> bool:
    """Whether the reply embeds at least one web picture, i.e. whether `pick` might download and is
    worth a worker thread. It uses the same parser as `pick`, so a quoted or bracketed target cannot
    sneak a download onto the event loop."""
    body = str(text or '')
    return (
        '![' in body
        and '://' in body
        and any(
            found.group(1) == '!' and _is_web_target(channel_context._md_link_target(found))
            for found in channel_context._MD_LINK_RE.finditer(body)
        )
    )


def channel_sends_files(channel: str) -> bool:
    """Whether this channel's transport delivers a reply's `files` (`nang_luc.gui_file`)."""
    transport = channels.spec(str(channel or ''))
    return bool(transport) and bool(transport.nl('gui_file'))


def _strip_file_scheme(target: str) -> str:
    if not target.lower().startswith('file:'):
        return target
    path = re.sub(r'^file:(//[^/]*)?', '', target, flags=re.IGNORECASE)
    # file:///C:/x arrives as /C:/x; drop the slash in front of the drive letter.
    if re.match(r'^/[A-Za-z]:[\\/]', path):
        path = path[1:]
    return path


def _usable_image(candidate: str, root: Path) -> Path | None:
    inside = None
    with suppress(OSError, ValueError):
        resolved = Path(candidate).resolve()
        resolved.relative_to(root)  # raises for a symlink that leads out of the brain
        inside = resolved
    if inside is None or inside.suffix.lower() not in IMAGE_EXTS or not inside.is_file():
        return None
    size = None
    with suppress(OSError):
        size = inside.stat().st_size
    return inside if size is not None and size <= MAX_BYTES else None


def _local_image_path(raw: str, brain_root: str) -> str:
    """Absolute path of a permitted image for one Markdown target, otherwise ''."""
    target = str(raw or '').strip()
    if not target:
        return ''
    target = _strip_file_scheme(target)
    brain = None
    with suppress(OSError, ValueError):
        brain = Path(brain_root).resolve()
    if brain is None:
        return ''
    for spelling in dict.fromkeys((target, unquote(target))):
        candidate = channel_context._vault_markdown_candidate(spelling, str(brain))
        usable = _usable_image(candidate, brain) if candidate else None
        if usable is not None:
            return str(usable)
    return ''


def pick(
    text: str, brain_root: str, chat_id=None, doc_links: Iterable[str] = (), turn_text: str = ''
) -> tuple[str, list[dict]]:
    """Take the pictures the Agent asked to send out of `text`.

    Returns `(text minus those pictures, [{"path": absolute path, "caption": alt text}])`. A web
    picture is used only if `remote_allowed` says so (a read tool of this chat's turn returned it,
    or `doc_links` has it), no customer wrote it (`turn_text` is the message being answered), and it
    downloads as an image. Pictures that fail a gate, and links that are not pictures, stay in the
    text as they were. Web pictures are downloaded here, so call this off the event loop."""
    if not (text and brain_root and '![' in text):
        return text or '', []
    attached: list[dict] = []
    seen_paths: set[str] = set()
    known_links = set(doc_links or ())
    deadline = PICK_DEADLINE_S + time.monotonic()

    def locate(target) -> str:
        if _is_web_target(target):
            link = str(target).strip()
            sendable = remote_allowed(link, chat_id, known_links)
            if sendable and not _written_by_customer(link, turn_text):
                return fetch_remote(link, deadline)
            return ''
        return _local_image_path(target, brain_root)

    def take(match):
        original = match.group(0)
        if match.group(1) != '!' or len(attached) >= MAX_IMAGES:
            return original
        image_path = locate(channel_context._md_link_target(match))
        if not image_path:
            return original
        identity = os.path.normcase(image_path)
        if identity not in seen_paths:
            seen_paths.add(identity)
            attached.append({'path': image_path, 'caption': (match.group(2) or '').strip()[:200]})
        return ''

    remaining = channel_context._MD_LINK_RE.sub(take, text)
    if not attached:
        return text, attached
    remaining = re.sub(r'\n{3,}', '\n\n', re.sub(r'[ \t]+\n', '\n', remaining))
    return remaining.strip(), attached
