"""Custom profile pictures that owners upload for their agents and their teams.

The request: besides Naota's built-in avatar, let people upload their own, for agents and for
teams alike. The Naota figure (shape, colour, eyes, in agent_avatar.py) stays the default; an upload
is just an extra option, and removing it brings the old Naota figure straight back.

Storage rules:
  - One shared folder, `STATE_DIR/avatars/`. A file is named by a hash of its bytes (20 hex chars)
    plus the extension of its real image type. The same picture uploaded twice is one file, and a
    file is never overwritten, so browsers may cache it for good (immutable).
  - An agent file records only the picture NAME (`avatar.image` in frontmatter); a team stores it
    in the `avatar_image` column. Nobody stores a path: every name passes `hop_le` before the disk
    is touched, so a strange value in frontmatter cannot open some other file.
  - PNG, JPEG, WEBP and GIF only, recognised from their first bytes, never from the file name or
    the Content-Type. SVG is refused because an SVG document can run scripts.
  - The browser already crops to a square and shrinks to 256px (agent-avatar.js), so the size cap
    here is only a safety net.
  - Large copy: the browser also sends the whole uncropped picture, at most 2048px on the long side
    and re-encoded (which drops EXIF location). It is kept in `avatars/full/` under the avatar's
    own hash, for the zoom view of the settings panel. It is optional: older avatars have none and
    the avatar itself never relies on it."""

import hashlib
import os
import re
import tempfile
from contextlib import suppress
from pathlib import Path

from config import STATE_DIR

DIR = Path(STATE_DIR) / 'avatars'
MAX_BYTES = 2 << 20
FULL_DIR = DIR / 'full'
FULL_MAX_BYTES = 8 << 20

_FULL_EXTS = ('webp', 'jpg', 'png', 'gif')
_STORED_NAME_RE = re.compile(r'[0-9a-f]{20}\.(png|jpg|webp|gif)')
_HASH_CHARS = 20
# (extension, byte offset, expected bytes); every rule of an extension must hold.
_SIGNATURES = (
    ('png', ((0, b'\x89PNG\r\n\x1a\n'),)),
    ('jpg', ((0, b'\xff\xd8\xff'),)),
    ('webp', ((0, b'RIFF'), (8, b'WEBP'))),
    ('gif', ((0, b'GIF87a'),)),
    ('gif', ((0, b'GIF89a'),)),
)


def loai_anh(head: bytes) -> str:
    """Extension matching what the bytes really are; "" when it is not an accepted picture."""
    for ext, rules in _SIGNATURES:
        if all(head[offset : offset + len(magic)] == magic for offset, magic in rules):
            return ext
    return ''


def _stem(name: str) -> str:
    return name.split('.', 1)[0]


def hop_le(name: object) -> bool:
    """True for a name shaped like the ones this store hands out AND still present on disk."""
    well_formed = isinstance(name, str) and _STORED_NAME_RE.fullmatch(name) is not None
    return well_formed and (DIR / name).is_file()


def duong_dan(name: object) -> Path | None:
    if hop_le(name):
        return DIR / name
    return None


def _refusal(picture: bytes) -> tuple[str, str]:
    """(error code, extension): exactly one of the two is empty."""
    if not picture:
        return 'avatar_empty', ''
    if len(picture) > MAX_BYTES:
        return 'avatar_too_big', ''
    kind = loai_anh(picture)
    return ('', kind) if kind else ('avatar_type', '')


def luu(picture: bytes) -> str:
    """Store a picture and return its name.

    Raises ValueError("avatar_empty" | "avatar_too_big" | "avatar_type") when it is refused."""
    problem, ext = _refusal(picture)
    if problem:
        raise ValueError(problem)
    stored = f'{hashlib.sha256(picture).hexdigest()[:_HASH_CHARS]}.{ext}'
    target = DIR / stored
    if not target.is_file():
        _write_atomic(target, picture)
    return stored


def _write_atomic(dest: Path, payload: bytes) -> None:
    # Temp file first, then a rename: parallel uploads or a power cut never leave half a picture.
    os.makedirs(dest.parent, exist_ok=True)
    handle, temp_path = tempfile.mkstemp(dir=str(dest.parent), prefix='.tai-')
    moved = False
    try:
        with os.fdopen(handle, 'wb') as out:
            out.write(payload)
        os.replace(temp_path, dest)
        moved = True
    finally:
        if not moved:
            with suppress(OSError):
                os.unlink(temp_path)


def full_path(name: object) -> Path | None:
    """Path of the large copy of avatar `name`; None for an unknown name or an avatar that predates
    large copies."""
    stem = _stem(name) if hop_le(name) else None
    candidates = (FULL_DIR / f'{stem}.{ext}' for ext in _FULL_EXTS) if stem else ()
    return next((path for path in candidates if path.is_file()), None)


def save_full(name: str, picture: bytes) -> bool:
    """Store the large copy belonging to avatar `name`, which was just saved.

    False when it is refused (unknown avatar, empty, larger than FULL_MAX_BYTES, or not a picture by
    its first bytes); the avatar itself is untouched either way. The first copy wins, like the avatar
    files themselves, so one avatar always opens the same large picture."""
    acceptable = hop_le(name) and bool(picture) and len(picture) <= FULL_MAX_BYTES
    ext = loai_anh(picture) if acceptable else ''
    if ext == '':
        return False
    if full_path(name) is not None:
        return True
    try:
        _write_atomic(FULL_DIR / f'{_stem(name)}.{ext}', picture)
        stored = True
    except OSError:
        # Disk full or a quota that still fit the small avatar: only the zoom view is missing.
        stored = False
    return stored
