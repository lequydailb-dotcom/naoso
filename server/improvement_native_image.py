"""Hold Windows/NTFS read-sharing handles on an executable and the bytes seen through them.

This is only a building block: the native guardian has to own it until the job has really drained
before it may attest a launch. Read sharing does not stop changes to metadata alone, and a fresh
snapshot detects drift it can observe without proving what image will be loaded later. Nothing from
account settings or model input reaches this module.
"""

from __future__ import annotations

import contextlib
import ctypes
from ctypes import wintypes
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import re
import threading

BOOL, DWORD, HANDLE, LONG, ULONG = (
    wintypes.BOOL,
    wintypes.DWORD,
    wintypes.HANDLE,
    wintypes.LONG,
    wintypes.ULONG,
)
LPCWSTR, LPWSTR, FILETIME = wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.FILETIME
VOIDP, LONGLONG = ctypes.c_void_p, ctypes.c_longlong
DWORD_P = ctypes.POINTER(DWORD)

GENERIC_READ = 0x80000000
SHARE_READ = 0x1
SHARE_ALL = 0x7  # read, write and delete
OPEN_EXISTING = 3
# Backup semantics (directories open too) plus open-reparse-point (a link is never followed).
OPEN_FLAGS = 0x02200000
REOPEN_FLAGS = 0x00200000  # open-reparse-point only: no OVERLAPPED, no NO_BUFFERING
ATTR_DIRECTORY = 0x10
ATTR_REPARSE = 0x400
FILE_TYPE_DISK = 1
FILE_ID_INFO_CLASS = 18
FILE_READ_DATA = 0x1
MAX_IMAGE_BYTES = 512 << 20
READ_CHUNK = 1 << 20
INVALID_HANDLE = ctypes.c_void_p(-1).value
_LONG_PATH_PREFIX = '\\\\?\\'


class _ByHandleInfo(ctypes.Structure):
    _fields_ = [
        (name, kind)
        for name, kind in (
            ('attributes', DWORD),
            ('creation', FILETIME),
            ('access', FILETIME),
            ('write', FILETIME),
            ('volume', DWORD),
            ('size_high', DWORD),
            ('size_low', DWORD),
            ('links', DWORD),
            ('index_high', DWORD),
            ('index_low', DWORD),
        )
    ]


class _IdInfo(ctypes.Structure):
    _fields_ = [
        (name, kind)
        for name, kind in (('volume', ctypes.c_ulonglong), ('identifier', ctypes.c_ubyte * 16))
    ]


class _BasicObjectInfo(ctypes.Structure):
    # PUBLIC_OBJECT_BASIC_INFORMATION with every one of its ten reserved ULONGs.
    _fields_ = [
        (name, kind)
        for name, kind in (
            ('attributes', ULONG),
            ('granted_access', ULONG),
            ('handle_count', ULONG),
            ('pointer_count', ULONG),
            ('reserved', ULONG * 10),
        )
    ]


# name -> (result type, argument types) for every kernel32 call used here.
_KERNEL32_CALLS = {
    'CreateFileW': (HANDLE, (LPCWSTR, DWORD, DWORD, VOIDP, DWORD, DWORD, HANDLE)),
    'CloseHandle': (BOOL, (HANDLE,)),
    'GetFileInformationByHandle': (BOOL, (HANDLE, ctypes.POINTER(_ByHandleInfo))),
    'GetFinalPathNameByHandleW': (DWORD, (HANDLE, LPWSTR, DWORD, DWORD)),
    'GetVolumeInformationByHandleW': (
        BOOL,
        (HANDLE, LPWSTR, DWORD, DWORD_P, DWORD_P, DWORD_P, LPWSTR, DWORD),
    ),
    'ReadFile': (BOOL, (HANDLE, VOIDP, DWORD, DWORD_P, VOIDP)),
    'GetFileType': (DWORD, (HANDLE,)),
    'GetFileInformationByHandleEx': (BOOL, (HANDLE, ctypes.c_int, VOIDP, DWORD)),
    'ReOpenFile': (HANDLE, (HANDLE, DWORD, DWORD, DWORD)),
    'SetFilePointerEx': (BOOL, (HANDLE, LONGLONG, ctypes.POINTER(LONGLONG), DWORD)),
}


def _refuse(code):
    raise ValueError(code)


def _unavailable(code):
    raise OSError(code)


def _load(name, **options):
    if os.name == 'nt':
        return ctypes.WinDLL(name, **options)
    _unavailable('native_image_windows_required')


@lru_cache(1)
def _objects():
    ntdll = _load('ntdll')
    query = ntdll.NtQueryObject
    query.argtypes = [HANDLE, ctypes.c_int, VOIDP, ULONG, ctypes.POINTER(ULONG)]
    query.restype = LONG
    return ntdll


@lru_cache(1)
def _kernel():
    kernel32 = _load('kernel32', use_last_error=True)
    for name, (result, arguments) in _KERNEL32_CALLS.items():
        function = getattr(kernel32, name)
        function.argtypes = list(arguments)
        function.restype = result
    return kernel32


def _last_error():
    return ctypes.WinError(ctypes.get_last_error())


def _open(target):
    # A real read open is needed: an open for metadata only skips the sharing checks.
    created = _kernel().CreateFileW(
        str(target), GENERIC_READ, SHARE_READ, None, OPEN_EXISTING, OPEN_FLAGS, None
    )
    if created == INVALID_HANDLE:
        raise _last_error()
    return created


def _close(raw_handle):
    if not _kernel().CloseHandle(raw_handle):
        raise _last_error()


def _info(raw_handle):
    record = _ByHandleInfo()
    if not _kernel().GetFileInformationByHandle(raw_handle, ctypes.byref(record)):
        raise _last_error()
    return record


def _node(record):
    """Volume and file index: which file system object a handle points at."""
    return record.volume, record.index_high, record.index_low


def _identity_of(record):
    written = record.write
    sizes = (record.size_high, record.size_low)
    return (
        *_node(record),
        *sizes,
        record.attributes,
        written.dwHighDateTime,
        written.dwLowDateTime,
    )


def _size_of(record):
    return record.size_high << 32 | record.size_low


def _check_size(size):
    if size <= 0 or size > MAX_IMAGE_BYTES:
        _refuse('native_image_size_invalid')


def _file_identifier(handle):
    record = _IdInfo()
    found = _kernel().GetFileInformationByHandleEx(
        handle, FILE_ID_INFO_CLASS, ctypes.byref(record), ctypes.sizeof(record)
    )
    if not found:
        raise _last_error()
    return {'volume_serial_64': record.volume, 'file_id_128': bytes(record.identifier).hex()}


def _observe_file(handle):
    """File id, size and the metadata that must not move, for a regular disk file handle."""
    # Checked before anything is read from the handle.
    if _kernel().GetFileType(handle) != FILE_TYPE_DISK:
        _refuse('native_image_file_kind_invalid')
    record = _info(handle)
    if record.attributes & (ATTR_DIRECTORY | ATTR_REPARSE):
        _refuse('native_image_file_kind_or_reparse_invalid')
    size = _size_of(record)
    _check_size(size)
    created = record.creation
    metadata = (*_identity_of(record), created.dwHighDateTime, created.dwLowDateTime, record.links)
    described = _file_identifier(handle)
    described['size'] = size
    return described, metadata


def _ensure_readable(handle):
    info, written = _BasicObjectInfo(), ULONG()
    # Querying object metadata issues no file I/O request and needs no IO_STATUS_BLOCK.
    status = _objects().NtQueryObject(
        handle, 0, ctypes.byref(info), ctypes.sizeof(info), ctypes.byref(written)
    )
    if status or written.value != ctypes.sizeof(info):
        _unavailable('native_image_read_access_unavailable')
    # FILE_READ_DATA itself, not merely FILE_READ_ATTRIBUTES.
    if not info.granted_access & FILE_READ_DATA:
        _refuse('native_image_file_not_readable')


def _stream_digest(handle, size, bounded):
    """SHA-256 of what ReadFile yields from the handle's position, plus the byte count.

    With `bounded`, never ask for more than one byte past the expected size. Reading past `size`
    raises at once.
    """
    digest, seen = hashlib.sha256(), 0
    chunk, got = ctypes.create_string_buffer(READ_CHUNK), DWORD()
    while True:
        want = min(len(chunk), size - seen + 1) if bounded else len(chunk)
        if not _kernel().ReadFile(handle, chunk, want, ctypes.byref(got), None):
            raise _last_error()
        if got.value > want:
            _refuse('native_image_size_changed')
        if got.value == 0:
            return digest.hexdigest(), seen
        seen += got.value
        if seen > size:
            _refuse('native_image_size_changed')
        digest.update(chunk.raw[: got.value])


def _rewound_digest(reader, size):
    if not _kernel().SetFilePointerEx(reader, 0, None, 0):
        raise _last_error()
    digest, seen = _stream_digest(reader, size, True)
    if seen != size:
        _refuse('native_image_size_changed')
    return digest


def _normal(text):
    return os.path.normcase(os.path.normpath(text))


def _resolved_path(handle):
    room = ctypes.create_unicode_buffer(32768)
    length = _kernel().GetFinalPathNameByHandleW(handle, room, len(room), 0)
    if length <= 0 or length >= len(room):
        _unavailable('native_image_path_unavailable')
    resolved = room.value
    if resolved.startswith(_LONG_PATH_PREFIX):
        resolved = resolved[len(_LONG_PATH_PREFIX) :]
    return _normal(resolved)


def _supported_path(path):
    """Absolute, on a drive letter, with no relative, trailing-dot or stream components."""
    if not path.is_absolute() or len(path.drive) != 2 or path.drive[1] != ':':
        return False
    for part in path.parts[1:]:
        if part in ('.', '..') or part.endswith((' ', '.')) or ':' in part:
            return False
    return True


def _filesystem(handle):
    name = ctypes.create_unicode_buffer(260)
    serial, longest, flags = DWORD(), DWORD(), DWORD()
    known = _kernel().GetVolumeInformationByHandleW(
        handle,
        None,
        0,
        ctypes.byref(serial),
        ctypes.byref(longest),
        ctypes.byref(flags),
        name,
        len(name),
    )
    if not known:
        raise _last_error()
    return name.value, serial.value


class ImageReadGuard:
    """Keep every ancestor directory and the exact hashed file open until close() succeeds."""

    def __init__(self, path, expected_hash):
        self._handles, self._reopened, self._held_nodes = [], [], []
        self._mutex = threading.RLock()
        self._closed = self._retiring = False
        if type(expected_hash) is not str or not re.fullmatch('[0-9a-f]{64}', expected_hash):
            _refuse('native_image_hash_invalid')
        target = Path(path)
        if not _supported_path(target):
            _refuse('native_image_path_unsupported')
        self._path = target
        try:
            self._snapshot = self._hold_and_hash(target, expected_hash)
        except BaseException as failure:
            self._abandon(failure)
            raise

    def _hold_and_hash(self, target, expected_hash):
        for component in [*reversed(target.parents), target]:
            opened = _open(component)
            self._handles.append(opened)
            record = _info(opened)
            if record.attributes & ATTR_REPARSE:
                _refuse('native_image_reparse_forbidden')
            is_directory = bool(record.attributes & ATTR_DIRECTORY)
            if is_directory == (component == target):
                _refuse('native_image_kind_invalid')
            if _normal(str(component)) != _resolved_path(opened):
                _refuse('native_image_namespace_changed')
            self._held_nodes.append((component, _node(record)))
        file_handle = self._handles[-1]
        filesystem, serial = _filesystem(file_handle)
        if filesystem != 'NTFS':
            _refuse('native_image_filesystem_unsupported')
        first = _info(file_handle)
        size = _size_of(first)
        _check_size(size)
        digest, seen = _stream_digest(file_handle, size, False)
        if seen != size or _identity_of(first) != _identity_of(_info(file_handle)):
            _refuse('native_image_identity_changed')
        if digest != expected_hash:
            _refuse('native_image_hash_mismatch')
        return {
            'sha256': expected_hash,
            'filesystem': filesystem,
            'volume_serial': serial,
            'identity': list(_identity_of(first)),
            'size': size,
            'path': str(target),
            'ancestor_count': len(self._handles) - 1,
            'proof_basis': 'retained_read_sharing_and_observed_identity',
            'metadata_mutation_exclusion': 'unknown',
            'loaded_image_identity': 'unknown',
        }

    @contextlib.contextmanager
    def _owning_failed_close(self, cause=None, retire=False):
        """Hang this guard on an OSError raised by a close, so the owner can retry the close."""
        try:
            yield
        except OSError as cleanup:
            if retire:
                self._retiring = True
            cleanup.guard = self
            if cause is None:
                raise
            raise cleanup from cause

    def _abandon(self, error):
        """Close after `error`; a failed close carries this guard so ownership is not lost."""
        with self._owning_failed_close(cause=error):
            self.close()

    def snapshot(self):
        with self._mutex:
            if self._retiring or self._closed:
                _refuse('native_image_guard_closed')
            for handle, (component, node) in zip(self._handles, self._held_nodes):
                record = _info(handle)
                moved = record.attributes & ATTR_REPARSE or _node(record) != node
                if moved or _normal(str(component)) != _resolved_path(handle):
                    _refuse('native_image_identity_changed')
            current = list(_identity_of(_info(self._handles[-1])))
            if current != self._snapshot['identity']:
                _refuse('native_image_identity_changed')
            copy = dict(self._snapshot)
            copy['identity'] = list(self._snapshot['identity'])
            return copy

    def compare_file_handle(self, handle):
        """Compare a borrowed file handle's identity, and its bytes read through a private reopen.

        The caller keeps the numeric HANDLE alive and serialises every use of it. This method never
        closes, reads or seeks it, overlapped handles included. The bytes are hashed through a
        synchronous ReOpenFile private_reader of the same observed file, so no path name is opened. The
        byte and size limits are not a deadline on I/O time, and neither the result nor the handle
        proves which debug event it came from.
        """
        with self._mutex:
            chosen = self.snapshot()
            if type(handle) is not int or handle <= 0 or handle >= INVALID_HANDLE:
                _refuse('native_image_handle_invalid')
            observed = _observe_file(handle)
            _ensure_readable(handle)
            chosen_id = _file_identifier(self._handles[-1])
            private_reader = _kernel().ReOpenFile(handle, GENERIC_READ, SHARE_ALL, REOPEN_FLAGS)
            if not private_reader or private_reader == INVALID_HANDLE:
                raise _last_error()
            self._reopened.append(private_reader)
            try:
                return self._compare_through(private_reader, handle, observed, chosen, chosen_id)
            finally:
                with self._owning_failed_close(retire=True):
                    _close(private_reader)
                self._reopened.pop()

    def _compare_through(self, reader, handle, observed, chosen, chosen_id):
        # The reopen flags leave out OVERLAPPED and NO_BUFFERING. The reopened file object is
        # checked before its byte buffer is allocated or read.
        if _observe_file(reader) != observed:
            _refuse('native_image_identity_changed')
        digest = _rewound_digest(reader, observed[0]['size'])
        unchanged = _observe_file(reader) == observed and _observe_file(handle) == observed
        if not unchanged:
            _refuse('native_image_identity_changed')
        self.snapshot()
        if chosen_id != _file_identifier(self._handles[-1]):
            _refuse('native_image_identity_changed')
        selected = dict(chosen_id, sha256=chosen['sha256'], size=chosen['size'])
        actual = dict(observed[0], sha256=digest)
        return {
            'matches': selected == actual,
            'selected': selected,
            'actual': actual,
            'proof_basis': 'observed_borrowed_file_identity_and_reopened_sha256',
            'metadata_mutation_exclusion': 'unknown',
            'debug_event_origin': 'unknown',
            'loaded_image_identity': 'unknown',
            'comprehension': 'unknown',
        }

    def close(self):
        with self._mutex:
            # Even a partial close ends attestation for good.
            self._retiring = True
            for owned in (self._reopened, self._handles):
                while owned:
                    _close(owned[-1])
                    # Popped only after a successful close, so a failure keeps ownership.
                    owned.pop()
            self._closed = True

    def __enter__(self):
        try:
            self.snapshot()
        except BaseException as failure:
            self._abandon(failure)
            raise
        return self

    def __exit__(self, *_):
        with self._owning_failed_close():
            self.close()
