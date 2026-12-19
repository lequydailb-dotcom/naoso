"""Encrypted raw-byte revisions that outlive the short-lived evidence clean-up."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Callable

MAX_ASSET_BYTES = 1024 * 1024
# a stored file is base64 plus encryption overhead, so anything past this size cannot be a valid revision
_MAX_STORED_BYTES = MAX_ASSET_BYTES * 3
_SHA256_HEX = re.compile(r'[0-9a-f]{64}')
_PLAIN_PREFIX = 'revision-v1:'
_CIPHER_PREFIX = 'enc:'
_REPARSE_POINT = 0x400


class AssetUnavailable(RuntimeError):
    """An immutable blob that is needed is missing, damaged or cannot be decrypted."""


def is_link(path: Path) -> bool:
    """True for a symlink, and on Windows also for a junction or any other reparse point."""
    details = path.lstat()
    if stat.S_ISLNK(details.st_mode):
        return True
    return bool(getattr(details, 'st_file_attributes', 0) & _REPARSE_POINT)


def check_ancestry(path: Path) -> None:
    """Refuse a path if it, or any folder above it, is a link of some kind (checked from the root down)."""
    for step in [*reversed(path.parents), path]:
        present = step.exists() or step.is_symlink()
        if present and is_link(step):
            raise AssetUnavailable('linked_asset_path')


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class RevisionBlobs:
    """Bytes stored under their SHA-256, one folder per brain, decrypted and verified on every read."""

    def __init__(
        self,
        root: Path,
        encrypt: Callable[[str], str] | None = None,
        decrypt: Callable[[str], str] | None = None,
    ):
        self.root = Path(root).absolute()
        self.encrypt = encrypt
        self.decrypt = decrypt

    def _path(self, brain: str, digest: str) -> Path:
        if not _SHA256_HEX.fullmatch(digest):
            raise AssetUnavailable('invalid_asset_hash')
        target = self.root.joinpath(_sha256(brain.encode('utf-8')), f'{digest}.enc')
        check_ancestry(target)
        return target

    def _encrypter(self) -> Callable[[str], str]:
        if self.encrypt is not None:
            return self.encrypt
        from secrets_store import encrypt_required

        return encrypt_required

    def _decrypter(self) -> Callable[[str], str]:
        if self.decrypt is not None:
            return self.decrypt
        from secrets_store import decrypt

        return decrypt

    def _require_same(self, brain: str, digest: str, content: bytes) -> None:
        if self.read(brain, digest) != content:
            raise AssetUnavailable('asset_hash_collision')

    def write(self, brain: str, content: bytes) -> str:
        if not isinstance(content, bytes) or len(content) > MAX_ASSET_BYTES:
            raise ValueError('invalid_asset_size')
        digest = _sha256(content)
        target = self._path(brain, digest)
        if target.exists():
            self._require_same(brain, digest, content)
            return digest
        sealed = self._encrypter()(_PLAIN_PREFIX + base64.b64encode(content).decode('ascii'))
        if not isinstance(sealed, str) or not sealed.startswith(_CIPHER_PREFIX):
            raise AssetUnavailable('asset_encryption_unavailable')
        folder = target.parent
        folder.mkdir(parents=True, exist_ok=True)
        check_ancestry(folder)
        self._publish(brain, digest, content, target, sealed)
        # read back once so a write that cannot be decrypted fails here, not later
        self.read(brain, digest)
        return digest

    def _publish(self, brain: str, digest: str, content: bytes, target: Path, sealed: str) -> None:
        """Write `sealed` to a temp file in the target folder and move it into place, never leaving the temp file."""
        handle, staging = tempfile.mkstemp(prefix='.write-', dir=target.parent)
        try:
            with os.fdopen(handle, 'w', encoding='ascii', newline='\n') as out:
                out.write(sealed)
                out.flush()
                os.fsync(out.fileno())
            try:
                os.replace(staging, target)
            except PermissionError:
                # Windows may refuse the replace while another writer or reader holds the winning file open.
                # That winner is accepted only once verified identical; with no winner it is a genuine failure.
                if not target.exists():
                    raise
                self._require_same(brain, digest, content)
        finally:
            if os.path.exists(staging):
                os.unlink(staging)

    def read(self, brain: str, digest: str) -> bytes:
        target = self._path(brain, digest)
        try:
            return self._open(target, digest)
        except (OSError, ValueError, UnicodeError) as error:
            raise AssetUnavailable('asset_unavailable') from error

    def _open(self, target: Path, digest: str) -> bytes:
        if not target.is_file() or target.stat().st_size > _MAX_STORED_BYTES:
            raise AssetUnavailable('asset_missing_or_oversized')
        sealed = target.read_text(encoding='ascii')
        if not sealed.startswith(_CIPHER_PREFIX):
            raise AssetUnavailable('asset_not_encrypted')
        opened = self._decrypter()(sealed)
        if not isinstance(opened, str) or not opened.startswith(_PLAIN_PREFIX):
            raise AssetUnavailable('asset_decryption_failed')
        content = base64.b64decode(opened[len(_PLAIN_PREFIX) :], validate=True)
        if len(content) > MAX_ASSET_BYTES or _sha256(content) != digest:
            raise AssetUnavailable('asset_integrity_failed')
        return content
