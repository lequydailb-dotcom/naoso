"""Bring pictures that Codex draws on its own into the brain, so the chat can show them.

Codex CLI ships its own `imagegen` skill. Asked to draw (the owner wanted 9:16 recipe cards), the
model tends to use that skill instead of `naota_generate_image`, and Codex saves the result under
`$CODEX_HOME/generated_images/<thread_id>/`, outside the brain. The answer then links
`/home/naota/.codex/generated_images/...png`; the dashboard only serves brain files, so the link
is dead, the picture never shows, and the link checker adds a "not found in the brain" line. The
owner had to fetch the files by hand.

Fixed in code, not in the prompt: after each Codex turn the new pictures of that very thread
(the ones the answer points at) are copied into the brain's `attachments/`, and the answer is
rewritten to `![...](attachments/...)`. A fresh picture the answer forgot to mention is embedded
at the end.

Only IMAGE files INSIDE Codex's generated_images folder are ever copied, so the model cannot use
this path to pull an arbitrary file (say /etc/passwd) into the brain."""

from __future__ import annotations

import os
import re
from contextlib import suppress
from pathlib import Path
from urllib.parse import unquote

import image_gen

IMAGE_SUFFIXES = ('.png', '.jpg', '.jpeg', '.webp', '.gif')
# More pictures than this in one turn is odd; better to miss some than flood the brain.
MAX_IMAGES_PER_TURN = 12
MAX_IMAGE_BYTES = 40 * 1024 * 1024
# Files whose mtime is up to this many seconds before the turn started still count as new.
_CLOCK_SLACK_S = 2

# Markdown link or image target. Same shape as channel_context._MD_LINK_RE, repeated here so this
# module does not depend on main or channel_context.
_MD_TARGET = r'\(\s*(?:<([^>\n]+)>|((?:[^\n()]|\([^\n()]*\))*?))\s*\)'
_MD_RE = re.compile(r'(!?)\[([^\]\n]*)\]' + _MD_TARGET)
# A bare path through generated_images (POSIX, Windows, ~, file://). It ends at whitespace,
# brackets, backticks or quotes, none of which appear in the paths Codex picks itself.
_BARE_PREFIX = r'(?:file:(?://[^/\s`]*)?)?(?:[A-Za-z]:)?[~\w./\\:-]*'
_BARE_NAME = r"""generated_images[\\/][^\s`"'()\[\]<>]+?\.(?:png|jpe?g|webp|gif)(?![\w.])"""
_BARE_RE = re.compile(_BARE_PREFIX + _BARE_NAME, re.IGNORECASE)
_LINK_TITLE = re.compile(r"""\s+(?:"[^"\n]*"|'[^'\n]*')\s*$""")
_FILE_SCHEME = re.compile(r'^file:(?://[^/]*)?', re.IGNORECASE)
_DRIVE_AFTER_SLASH = re.compile(r'^/[A-Za-z]:/')


def _images_root() -> Path:
    """`$CODEX_HOME/generated_images`, by default `~/.codex/generated_images`, as Codex reads it."""
    codex_home = os.getenv('CODEX_HOME')
    base = Path(codex_home) if codex_home else Path.home() / '.codex'
    return base / 'generated_images'


def _normalized_path_text(raw) -> str:
    """Path text from an answer with quotes, brackets, file: scheme and %-escapes removed."""
    text = str(raw or '').strip().strip('<>').strip('\'"')
    if text.lower().startswith('file:'):
        text = _FILE_SCHEME.sub('', text)
    if '%' in text:
        with suppress(Exception):
            text = unquote(text)
    text = text.replace('\\', '/')
    if _DRIVE_AFTER_SLASH.match(text):
        text = text[1:]
    return text


def _codex_image(raw: str) -> Path | None:
    """The REAL image file inside generated_images that `raw` names, or None."""
    text = _normalized_path_text(raw)
    if not text or not text.lower().endswith(IMAGE_SUFFIXES):
        return None
    found = None
    with suppress(Exception):
        root = _images_root().resolve()
        candidate = Path(text).expanduser()
        if candidate.is_absolute():
            resolved = candidate.resolve()
            if resolved.is_relative_to(root) and resolved.is_file():
                found = resolved
    return found


def _safe_thread_id(thread_id) -> str:
    tid = str(thread_id or '').strip()
    if tid in ('', '.', '..') or '/' in tid or '\\' in tid:
        return ''
    return tid


def anh_moi_cua_thread(thread_id: str, t0: float) -> list:
    """Pictures Codex drew this turn: image files in `generated_images/<thread_id>/` with mtime >= t0.

    Only that thread's folder is read, never the whole tree, so with two Codex sessions running at
    once one session's pictures never end up in the other's chat."""
    fresh = []
    tid = _safe_thread_id(thread_id)
    # An unreadable folder (or a bad t0) means no pictures, never an error.
    with suppress(Exception):
        if tid:
            since = float(t0) - _CLOCK_SLACK_S
            fresh = [
                item
                for item in (_images_root() / tid).iterdir()
                if item.is_file()
                and item.suffix.lower() in IMAGE_SUFFIXES
                and item.stat().st_mtime >= since
            ]
    fresh.sort(key=lambda item: item.stat().st_mtime)
    return fresh[:MAX_IMAGES_PER_TURN]


def _target_name(src: Path) -> str:
    raw_name = f'codex-{src.parent.name[:8]}-{src.stem}{src.suffix.lower()}'
    return re.sub(r'[^\w.-]', '-', raw_name)


def _prepared_bytes(src: Path) -> bytes:
    """The picture's bytes; a PNG goes through the same labelling as Naota's own pictures."""
    data = src.read_bytes()
    if src.suffix.lower() != '.png':
        return data
    if image_gen._strip_c2pa_on():
        data = image_gen.strip_c2pa_png(data)
    return image_gen.brand_png(data)


def _copy_into_brain(src: Path, vault_root: str) -> str | None:
    """Copy ONE picture into the brain's attachments/ and return its path relative to the brain.

    The target name follows the source (`codex-<first 8 of thread>-<name>`), so a rerun or a resumed
    turn never makes a second copy."""
    rel = None
    with suppress(Exception):
        brain = Path(vault_root).resolve()
        target = image_gen._attachments_dir(brain) / _target_name(src)
        fits = target.exists() or src.stat().st_size <= MAX_IMAGE_BYTES
        if fits and not target.exists():
            target.write_bytes(_prepared_bytes(src))
        if fits:
            rel = os.path.relpath(target, brain).replace(os.sep, '/')
    return rel


def _is_embedded(answer: str, rel: str) -> bool:
    return re.search(r'!\[[^\]\n]*\]\(' + re.escape(rel) + r'\)', answer) is not None


def dua_anh_ve_brain(text: str, thread_id: str, t0: float, vault_root: str):
    """Rewrite a Codex answer so the pictures it drew show up right in the chat.

    Returns (new text, [absolute paths of the pictures now in the brain]); with no picture the
    text comes back unchanged with an empty list."""
    if not vault_root:
        return text or '', []
    copied: dict = {}  # resolved source path -> path relative to the brain

    def bring(src: Path) -> str | None:
        rel = copied.get(src) or _copy_into_brain(src, vault_root)
        if rel:
            copied[src] = rel
        return rel

    def embed_link(match):
        # A plain link `[Result](/.../x.png)` becomes an image too: the owner asked to SEE it.
        _bang, label, angled, plain = match.groups()
        target = _LINK_TITLE.sub('', (angled if angled is not None else plain or '').strip())
        src = _codex_image(target)
        rel = bring(src) if src is not None else None
        if not rel:
            return match.group(0)
        return f'![{label or src.stem}]({rel})'

    def swap_bare_path(match):
        # Bare or backticked path: point it into the brain (backticks stay). It is not an
        # embedded image yet, so the closing step adds one.
        src = _codex_image(match.group(0))
        rel = bring(src) if src is not None else None
        return rel or match.group(0)

    answer = _BARE_RE.sub(swap_bare_path, _MD_RE.sub(embed_link, text or ''))

    # Fresh pictures of this thread that the answer never mentioned still go into the brain.
    for src in anh_moi_cua_thread(thread_id, t0):
        with suppress(Exception):
            bring(src.resolve())

    rels = list(dict.fromkeys(copied.values()))
    missing = [rel for rel in rels if not _is_embedded(answer, rel)]
    if missing:
        tail = '\n\n'.join(f'![]({rel})' for rel in missing)
        answer = f'{answer.rstrip()}\n\n{tail}'
    vault = Path(vault_root).resolve()
    return answer, [str(vault / rel) for rel in rels]
