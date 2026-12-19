"""Compare brain identifiers by the folder they point at, however they are spelled.

The same brain shows up in several shapes. The dashboard sends the short alias "brain" for the
default brain and "<dir>" (taken from "path:<dir>") for others; Telegram `/brain`, chat tools
and older records keep an absolute path such as "/brains/Brain Default". Comparing those
strings as they are would hide a bot from the brain it belongs to.

`same_brain` resolves both sides to absolute paths before comparing. It is deliberately strict:
an unknown or deleted path is NOT treated as the default brain (unlike `main._brain_root`,
which falls back to the default for a chat turn), so a filter can never list another brain's
records under Brain Default."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import default_brain

DEFAULT_ALIAS = 'brain'
_PATH_PREFIX = 'path:'
_default_dir_source: Callable[[], Any] | None = None


def set_default_dir(provider: Callable[[], Any]) -> None:
    """Let main.py share its `_default_brain_dir`, so both modules agree on the default brain."""
    global _default_dir_source
    _default_dir_source = provider


def default_dir() -> Path:
    provider = _default_dir_source
    if provider is not None:
        return Path(provider())
    from_env = default_brain.brains_dir_from_env()
    return default_brain.path(from_env)


def _clean(value: Any) -> str:
    return str(value or '').strip()


def canonical(identifier: Any) -> str:
    """The resolved absolute path a brain identifier names, or "" when it names none."""
    text = _clean(identifier)
    if text.startswith(_PATH_PREFIX):
        text = text[len(_PATH_PREFIX) :].strip()
    if not text:
        return ''
    folder = default_dir() if text == DEFAULT_ALIAS else Path(text).expanduser()
    try:
        folder = folder.resolve()
    except OSError:
        pass  # keep the unresolved path; it still compares sensibly
    return str(folder)


def _resolve_to_same(left: str, right: str) -> bool:
    resolved = canonical(left)
    return resolved != '' and resolved == canonical(right)


def same_brain(first: Any, second: Any) -> bool:
    """Whether two identifiers name one brain. An empty identifier matches nothing."""
    left, right = _clean(first), _clean(second)
    return bool(left and right) and (left == right or _resolve_to_same(left, right))
