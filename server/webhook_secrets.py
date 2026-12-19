"""Encrypted storage for webhook secrets, with key rotation (webhook platform, milestone M4).

Stored here: API keys that an action sends as headers, and provider signing secrets (Stripe,
GitHub, Shopify, Systeme.io, generic HMAC). `webhooks.json` only keeps a pointer of the form
`{"$secret": "<name>"}`. The value itself sits in `STATE_DIR/webhook_secrets.json`, sealed with
AES-256-GCM, and the secret's name is the associated data: a ciphertext copied under another name
fails to decrypt.

Keys live in `STATE_DIR/webhook_keys.json` (mode 600) as `{"active": kid, "keys": {kid: base64}}`.
`rotate()` adds a fresh key, makes it active, re-seals every secret, and only then drops the old
keys; a crash halfway leaves both keys on disk, so nothing becomes unreadable. Setting
`NAOTA_WH_MASTER_KEY` (base64 of 32 bytes) replaces the key file, for machines whose state folder
is synced or backed up elsewhere.

Threat model, plainly: a leaked `webhooks.json` (backup, export, pasted file) no longer exposes
keys, and the secrets file is useless without the key file. Anyone who can read the whole state
folder can still read both, as with any local app that must use a secret unattended. Back the key
file up together with the secrets file; lose it and every secret must be entered again.
"""

from __future__ import annotations

import base64
import contextlib
import functools
import json
import os
import re
import secrets as _rand
import threading
import time
from pathlib import Path

try:  # POSIX only; on Windows the vault falls back to the in-process lock
    import fcntl
except ImportError:
    fcntl = None

NAME_RE = re.compile(r'^[A-Za-z0-9_.:/-]{1,160}$')

_ENV_KEY = 'NAOTA_WH_MASTER_KEY'
_KEY_BYTES = 32
_NONCE_BYTES = 12
_PRIVATE_MODE = 0o600
# In-process guard; _VaultLock adds the cross-process part on top of it.
_process_lock = threading.RLock()


class SecretError(Exception):
    pass


class _VaultLock:
    """Serialise read-modify-write of the vault files across threads and processes.

    Several Naota processes may share one state folder, so on POSIX an advisory `flock` on a lock
    file is taken as well. Where `fcntl` does not exist (Windows) only the in-process lock applies.
    """

    def __init__(self, lock_path: Path):
        self.lock_path = lock_path
        self.handle = None

    def __enter__(self):
        _process_lock.acquire()
        try:
            self.handle = self._take_file_lock()
        except BaseException:
            _process_lock.release()
            raise
        return self

    def _take_file_lock(self):
        if fcntl is None:
            return None
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, _PRIVATE_MODE)
        fcntl.flock(handle, fcntl.LOCK_EX)
        return handle

    def __exit__(self, *exc):
        handle, self.handle = self.handle, None
        try:
            if handle is not None:
                fcntl.flock(handle, fcntl.LOCK_UN)
                os.close(handle)
        finally:
            _process_lock.release()


def _locked(method):
    """Run a Vault method while holding the vault lock."""

    @functools.wraps(method)
    def guarded(self, *args, **kwargs):
        with self.lock:
            return method(self, *args, **kwargs)

    return guarded


def _encode(raw: bytes) -> str:
    return base64.b64encode(raw).decode('ascii')


def _decode(text: str) -> bytes:
    return base64.b64decode(text.encode('ascii'))


def _new_key_id() -> str:
    return f'k{time.strftime("%Y%m%d%H%M%S")}{_rand.token_hex(2)}'


def _write_private(target: Path, text: str) -> None:
    """Replace `target` atomically with `text`; the file is mode 600 from its very first byte."""
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.with_name(f'{target.name}.tmp{os.getpid()}')
    flags = os.O_CREAT | os.O_WRONLY | os.O_TRUNC
    handle = os.open(str(staging), flags, _PRIVATE_MODE)
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            staging.unlink()
        raise
    os.replace(staging, target)
    with contextlib.suppress(OSError):
        os.chmod(target, _PRIVATE_MODE)


def _read_json(path: Path, label: str):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise SecretError(f'{label} is unreadable: {type(exc).__name__}')


def _env_keyring() -> dict | None:
    """The keyring built from NAOTA_WH_MASTER_KEY, or None when the variable is unset."""
    encoded = os.environ.get(_ENV_KEY, '').strip()
    if not encoded:
        return None
    try:
        size = len(_decode(encoded))
    except (ValueError, TypeError):
        raise SecretError(f'{_ENV_KEY} is not valid base64')
    if size != _KEY_BYTES:
        raise SecretError(f'{_ENV_KEY} must be base64 of 32 bytes')
    return {'active': 'env', 'keys': {'env': encoded}}


def _cipher(key_b64: str):
    """AES-GCM over one stored key. `cryptography` is imported only when a secret is touched."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    return AESGCM(_decode(key_b64))


def _seal_value(key_b64: str, kid: str, name: str, value: str) -> dict:
    nonce = _rand.token_bytes(_NONCE_BYTES)
    cipher = _cipher(key_b64)
    sealed = cipher.encrypt(nonce, value.encode('utf-8'), name.encode('utf-8'))
    return {'kid': kid, 'n': _encode(nonce), 'c': _encode(sealed), 'at': int(time.time())}


def _unseal(keyring: dict, name: str, item: dict) -> str:
    from cryptography.exceptions import InvalidTag

    key_b64 = (keyring.get('keys') or {}).get(item.get('kid'))
    if not key_b64:
        raise SecretError(f'the key that encrypted secret {name} is missing')
    try:
        cipher = _cipher(key_b64)
        plain = cipher.decrypt(_decode(item['n']), _decode(item['c']), name.encode('utf-8'))
        return plain.decode('utf-8')
    except (InvalidTag, ValueError, KeyError, TypeError):
        raise SecretError(f'secret {name} does not decrypt (wrong key or damaged)')


class Vault:
    """The secrets of one state folder. Every public method takes the vault lock."""

    def __init__(self, state_dir: Path):
        self.dir = Path(state_dir)
        self.keys_path = self.dir / 'webhook_keys.json'
        self.path = self.dir / 'webhook_secrets.json'
        self.lock = _VaultLock(self.dir / 'webhook_secrets.lock')

    # ---- keyring and secrets file ----

    def _keyring(self, create: bool = True) -> dict:
        from_env = _env_keyring()
        if from_env is not None:
            return from_env
        if self.keys_path.exists():
            stored = _read_json(self.keys_path, 'webhook key file')
            ring = stored.get('keys') if isinstance(stored, dict) else None
            if isinstance(stored, dict) and stored.get('active') in (ring or {}):
                return stored
            raise SecretError('webhook key file has no active key')
        if create:
            kid = _new_key_id()
            fresh = {'active': kid, 'keys': {kid: _encode(_rand.token_bytes(_KEY_BYTES))}}
            _write_private(self.keys_path, json.dumps(fresh))
            return fresh
        raise SecretError('no webhook key file')

    def _read_store(self) -> dict:
        if self.path.exists():
            data = _read_json(self.path, 'webhook secrets file')
            if isinstance(data, dict) and isinstance(data.get('items'), dict):
                return data
            raise SecretError('webhook secrets file is damaged')
        return {'v': 1, 'items': {}}

    def _write_store(self, data: dict) -> None:
        _write_private(self.path, json.dumps(data, indent=1))

    # ---- public API ----

    def put(self, name: str, value: str) -> None:
        if NAME_RE.match(name or '') is None:
            raise SecretError(f'bad secret name: {name!r}')
        self._store_sealed(name, str(value))

    @_locked
    def _store_sealed(self, name: str, value: str) -> None:
        keyring = self._keyring()
        data = self._read_store()
        active = keyring['active']
        data['items'][name] = _seal_value(keyring['keys'][active], active, name, value)
        self._write_store(data)

    @_locked
    def get(self, name: str) -> str:
        item = self._read_store()['items'].get(name)
        if item is None:
            raise SecretError(f'secret {name} is not set')
        return _unseal(self._keyring(create=False), name, item)

    @_locked
    def has(self, name: str) -> bool:
        return name in self._read_store()['items']

    @_locked
    def delete_prefix(self, prefix: str) -> int:
        """Remove the secret `prefix` and everything stored under `prefix/`; returns the count."""
        data = self._read_store()
        nested = prefix + '/'
        doomed = [key for key in data['items'] if key == prefix or key.startswith(nested)]
        for key in doomed:
            data['items'].pop(key)
        if doomed:
            self._write_store(data)
        return len(doomed)

    @_locked
    def names(self) -> list:
        return sorted(self._read_store()['items'])

    def rotate(self) -> dict:
        """Switch to a new key and re-seal every secret with it.

        Order on disk: (1) the key file holds old and new keys, (2) secrets are re-sealed with the new
        key, (3) the old keys are dropped. Stopping after any step leaves every secret readable.
        Returns {'active', 'rewrapped', 'dropped'}.
        """
        if os.environ.get(_ENV_KEY, '').strip():
            raise SecretError(f'the key comes from {_ENV_KEY}: rotate it there')
        return self._rewrap_all()

    @_locked
    def _rewrap_all(self) -> dict:
        keyring = self._keyring()
        data = self._read_store()
        plain = {key: _unseal(keyring, key, item) for key, item in data['items'].items()}
        kid = _new_key_id()
        key_b64 = _encode(_rand.token_bytes(_KEY_BYTES))
        overlap = {'active': kid, 'keys': {**keyring['keys'], kid: key_b64}}
        _write_private(self.keys_path, json.dumps(overlap))
        data['items'] = {key: _seal_value(key_b64, kid, key, text) for key, text in plain.items()}
        self._write_store(data)
        retired = sum(1 for old in keyring['keys'] if old != kid)
        _write_private(self.keys_path, json.dumps({'active': kid, 'keys': {kid: key_b64}}))
        return {'active': kid, 'rewrapped': len(plain), 'dropped': retired}


def is_ref(v) -> bool:
    """True for a well-formed secret pointer `{"$secret": "<name>"}`."""
    if not isinstance(v, dict) or set(v) != {'$secret'}:
        return False
    target = v['$secret']
    return isinstance(target, str) and NAME_RE.match(target) is not None
