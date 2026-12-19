"""Let a chat link open a file that sits OUTSIDE the brain, using the owner's own apps.

Naota often writes things outside the brain (a slide deck in ~/Documents, a report in ~/Downloads)
and then names the file in chat. Only brain paths become links there, and with login enabled the
file server only serves the brain, so the owner was left with a dead file name to hunt down by
hand in Finder (asked for on 2026-11-09).

Nothing is served over HTTP. The operating system is asked to open the file, exactly like a double
click, which only makes sense when the browser runs on this same machine; the main.py endpoint
checks that (no tunnel, no proxy) before calling in.

Guards that stop a click from turning into "run anything":
  - the path is absolute, exists, and lies inside the owner's home folder (or the brain);
  - only document and media types are OPENED (OPEN_EXTS); everything else, including every app
    bundle, installer or script, is just REVEALED in Finder / Explorer, which executes nothing;
  - no shell is involved: the launcher gets the path as a single argument that always begins with
    "/" or a drive letter, so it can never pass for an option."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from shutil import which
from typing import Iterable
from urllib.parse import unquote

import winproc

# A click OPENS these with the default app. Deliberately documents and media only: every type added
# here lets a chat link start whichever app is registered for it.
OPEN_EXTS = frozenset(
    (
        # text and data
        '.html .htm .md .markdown .txt .rtf .csv .tsv .json .xml .yaml .yml '
        # office documents and books
        '.pdf .doc .docx .xls .xlsx .ppt .pptx .odt .ods .odp .pages .numbers .key .epub '
        # pictures
        '.png .jpg .jpeg .gif .webp .svg .heic .bmp .tif .tiff '
        # video and sound
        '.mp4 .mov .m4v .webm .mkv .avi .mp3 .wav .m4a .aac .ogg .flac'
    ).split()
)

# macOS folders that are actually programs, plug-ins or installers: opening one runs it, so these
# are only ever revealed.
BUNDLE_EXTS = frozenset(
    (
        '.app .bundle .framework .pkg .mpkg .workflow .action .prefpane .kext .plugin .appex '
        '.saver .qlgenerator .mdimporter .xpc .terminal'
    ).split()
)

_QUOTES_AND_BRACKETS = '`\'"<>'


class LocalOpenError(ValueError):
    """Refusal with a short `code` (not_absolute, missing or outside) that main.py words."""

    @property
    def code(self) -> str:
        return self.args[0]


def _from_file_url(url_path: str) -> str:
    """The local path inside the part of a file: URL that follows the scheme."""
    path = unquote(url_path)
    if path.startswith('//'):
        # file://host/path keeps only /path; a bare host leaves nothing.
        slash = path.find('/', 2)
        path = '' if slash < 0 else path[slash:]
    # file:///C:/x arrives as /C:/x; drop the leading slash before the drive letter.
    if len(path) > 2 and path.startswith('/') and path[2] == ':':
        path = path[1:]
    return path


def _path_from_link(raw: str) -> str:
    text = str(raw or '').strip().strip(_QUOTES_AND_BRACKETS)
    if text.lower().startswith('file:'):
        text = _from_file_url(text[5:])
    return os.path.expanduser(text)


def _inside(path: Path, root: Path) -> bool:
    return root == path or root in path.parents


def resolve_target(raw: str, roots: Iterable | None = None) -> Path:
    """The real file or folder that `raw` names; raises LocalOpenError when it may not be used.

    `roots` lists the folders a click may reach (the owner's home when omitted). Symlinks are
    followed before the check, so a link in home pointing at /etc is refused just like /etc."""
    cleaned = _path_from_link(raw)
    if not cleaned or not os.path.isabs(cleaned):
        raise LocalOpenError('not_absolute')
    target = Path(cleaned).resolve()
    allowed_roots = [Path(root).resolve() for root in roots or [Path.home()] if root]
    if not any(_inside(target, root) for root in allowed_roots):
        raise LocalOpenError('outside')
    if target.exists():
        return target
    raise LocalOpenError('missing')


def plan(target: Path) -> str:
    """'open' to use the default app, or 'reveal' to show it selected in Finder / Explorer."""
    suffix = target.suffix.lower()
    safe = suffix not in BUNDLE_EXTS if target.is_dir() else suffix in OPEN_EXTS
    return 'open' if safe else 'reveal'


def _is_windows() -> bool:
    return sys.platform.startswith('win')


def can_launch() -> bool:
    """Whether anything here can open a file for a person sitting at this machine.

    macOS and Windows always can. Linux needs `xdg-open` plus a running desktop session; a server
    reached over SSH has neither, and a link there would open nothing."""
    built_in = sys.platform == 'darwin' or _is_windows()
    has_desktop = bool(os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'))
    return built_in or (has_desktop and which('xdg-open') is not None)


def _launcher_argv(action: str, target: Path) -> list:
    path = str(target)
    reveal = action == 'reveal'
    if sys.platform == 'darwin':
        return ['open', '-R', path] if reveal else ['open', path]
    if _is_windows():
        return ['explorer', f'/select,{path}']
    return ['xdg-open', path if action == 'open' else str(target.parent)]


def launch(action: str, target: Path) -> None:
    """Pass the path to the operating system and return straight away; the app opens by itself."""
    if _is_windows() and action == 'open':
        # plan() has already limited this to document and media types.
        os.startfile(str(target))  # noqa: S606
    else:
        # Naota runs without a console on Windows; the no-window flag keeps a child from
        # flashing a black console (see winproc.py).
        subprocess.Popen(
            _launcher_argv(action, target),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=winproc.no_window(),
        )
