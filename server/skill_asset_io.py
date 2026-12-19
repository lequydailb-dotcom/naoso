"""Read a regular skill's resolved source file without being fooled by a parent folder swapped
underneath it.

`open_skill_source` opens the file first and only then checks what it really opened: a regular file
inside the skill root, within the size limit. On POSIX the path is walked one directory handle at a
time; on Windows the kernel is asked where the open handle actually points."""

import contextlib
import os
import stat
from pathlib import Path

# The OSError codes callers see (and log) when a source cannot be trusted.
_PATH_UNAVAILABLE = 'skill_descriptor_path_unavailable'
_NO_ANCHORED_OPEN = 'skill_anchored_open_unavailable'
_NO_PLATFORM = 'skill_descriptor_platform_unavailable'
_NOT_BOUNDED_FILE = 'skill_descriptor_not_bounded_regular_file'
_SOURCE_CHANGED = 'skill_descriptor_source_changed'
_NOT_ABSOLUTE = 'skill_absolute_source_required'
_MAX_WIDE_PATH = 32768
_UNC_PREFIX = '\\\\?\\UNC\\'
_LONG_PREFIX = '\\\\?\\'


def _strip_long_prefix(value: str) -> str:
    """\\\\?\\UNC\\server\\share -> \\\\server\\share, \\\\?\\C:\\x -> C:\\x."""
    if value.startswith(_UNC_PREFIX):
        return '\\\\' + value[len(_UNC_PREFIX) :]
    if value.startswith(_LONG_PREFIX):
        return value[len(_LONG_PREFIX) :]
    return value


def _windows_descriptor_path(descriptor: int) -> Path:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    get_final_path = kernel32.GetFinalPathNameByHandleW
    get_final_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    get_final_path.restype = wintypes.DWORD
    os_handle = msvcrt.get_osfhandle(descriptor)
    needed = get_final_path(os_handle, None, 0, 0)
    if needed <= 0 or needed >= _MAX_WIDE_PATH:
        raise OSError(_PATH_UNAVAILABLE)
    text = ctypes.create_unicode_buffer(needed + 1)
    capacity = len(text)
    copied = get_final_path(os_handle, text, capacity, 0)
    if copied <= 0 or copied >= capacity:
        raise OSError(_PATH_UNAVAILABLE)
    return Path(_strip_long_prefix(text.value))


def _anchored_open_supported() -> bool:
    flags_present = all(hasattr(os, name) for name in ('O_NOFOLLOW', 'O_DIRECTORY', 'O_NONBLOCK'))
    return flags_present and os.open in os.supports_dir_fd


def _open_walking_handles(path: Path) -> int:
    """POSIX: start at the filesystem root and open each folder relative to the handle of the one
    above it, so a parent renamed or replaced midway cannot redirect a later lookup."""
    if not _anchored_open_supported():
        raise OSError(_NO_ANCHORED_OPEN)
    close_on_exec = getattr(os, 'O_CLOEXEC', 0)
    folder_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | close_on_exec
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | close_on_exec
    # Every folder handle opened on the way is closed again, newest first, whatever happens.
    with contextlib.ExitStack() as opened:
        current = os.open(path.anchor, folder_flags)
        opened.callback(os.close, current)
        for part in path.parts[1:-1]:
            current = os.open(part, folder_flags, dir_fd=current)
            opened.callback(os.close, current)
        return os.open(path.name, file_flags, dir_fd=current)


def _open_on_windows(path: Path) -> int:
    return os.open(path, os.O_RDONLY | os.O_BINARY | getattr(os, 'O_NOINHERIT', 0))


_OPENERS = {'posix': _open_walking_handles, 'nt': _open_on_windows}


def _open_descriptor(path: Path) -> int:
    opener = _OPENERS.get(os.name)
    if opener is None:
        raise OSError(_NO_PLATFORM)
    return opener(path)


def _verify(descriptor: int, root: Path, path: Path, max_bytes: int) -> None:
    info = os.fstat(descriptor)
    bounded = 0 <= info.st_size <= max_bytes
    if not (stat.S_ISREG(info.st_mode) and bounded):
        raise OSError(_NOT_BOUNDED_FILE)
    if os.name != 'nt':
        return
    # The kernel's own path for the open handle, not a fresh lookup of the caller's pathname,
    # which might already have been put back.
    real = _windows_descriptor_path(descriptor)
    real.relative_to(root)
    if real != path:
        raise OSError(_SOURCE_CHANGED)


@contextlib.contextmanager
def open_skill_source(root: Path, path: Path, max_bytes: int):
    """Check the descriptor really opened is a bounded regular file before any of the body is read."""
    path.relative_to(root)
    if not (root.is_absolute() and path.is_absolute()):
        raise OSError(_NOT_ABSOLUTE)
    descriptor = _open_descriptor(path)
    with contextlib.ExitStack() as cleanup:
        cleanup.callback(os.close, descriptor)
        _verify(descriptor, root, path, max_bytes)
        source = os.fdopen(descriptor, 'rb')
        cleanup.pop_all()  # from here on the file object owns the descriptor
    with source:
        yield source
