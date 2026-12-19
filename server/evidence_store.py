"""Encrypted evidence store of the Adaptive Runtime (phase 6).

A tool result worth keeping is redacted, encrypted and written under `<state>/evidence/`, and
its metadata (with an encrypted excerpt) goes to the runtime's database. Later steps refer to it
by an `evidence://` reference and reuse it only while it is unexpired and its hash still holds.
"""

import contextlib
import dataclasses
import hashlib
import json
import re
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import config
import context_runtime
import secrets_store

EVIDENCE_STORE_VERSION = 'evidence-store-v1'

# Field names whose value is always hidden, whatever it holds.
_HIDDEN_FIELDS = frozenset(
    (
        'password passwd secret token access_token refresh_token api_key apikey authorization '
        'cookie set-cookie client_secret private_key session_token id_token auth credentials'
    ).split()
)
_JOINED_HIDDEN = frozenset(('apikey', 'setcookie'))
# "x-api-key", "openai_api_key", "token_value": a hidden word as prefix or suffix.
_HIDDEN_AFFIXES = ('password', 'secret', 'token', 'api_key', 'apikey')

_KEY_PREFIXES = (
    r'(?:sk|gsk|rk)[_-]',
    r'xox[baprs]-',
    r'gh[pousr]_',
    r'AKIA[0-9A-Z]{16}',
    r'ASIA[0-9A-Z]{16}',
    r'AIza[0-9A-Za-z_-]{30,}',
    r'ya29\.[0-9A-Za-z_-]{20,}',
)
_B64URL_PART = r'[A-Za-z0-9_-]{8,}'
_QUERY_SECRET_NAMES = r'token|access_token|api_?key|key|secret|signature|sig|auth'

# Applied in this order; each is (pattern, replacement).
_TEXT_RULES = (
    (re.compile(r'(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}'), 'Bearer [REDACTED]'),
    (re.compile(r'\b(?:' + '|'.join(_KEY_PREFIXES) + r')[A-Za-z0-9_-]*\b'), '[REDACTED_KEY]'),
    # A JWT: three base64url parts, the header always starting with eyJ.
    (
        re.compile(r'\beyJ' + _B64URL_PART + r'\.' + _B64URL_PART + r'\.' + _B64URL_PART + r'\b'),
        '[REDACTED_JWT]',
    ),
    # A secret carried in a query string: ?token=..., &api_key=..., ?key=...
    (
        re.compile(r'(?i)([?&](?:' + _QUERY_SECRET_NAMES + r')=)[^&\s"\']{8,}'),
        r'\1[REDACTED]',
    ),
)


# Error codes callers and logs match on.
_NO_ENCRYPTION = 'evidence_encryption_unavailable'
_TOO_LARGE = 'evidence_artifact_too_large'
_NOT_RECORDED = 'evidence_metadata_persist_failed'
_UNKNOWN = 'evidence_not_found'
_ESCAPES_STORE = 'evidence_path_outside_store'

_UNSAFE_NAME = re.compile(r'[^a-zA-Z0-9_.-]')
_TextFn = Callable[[str], str]
_PathLike = str | Path


def _is_hidden_field(field_name: str) -> bool:
    normal = field_name.casefold().replace('-', '_')
    return (
        normal in _HIDDEN_FIELDS
        or normal.replace('_', '') in _JOINED_HIDDEN
        or any(normal.startswith(w + '_') or normal.endswith('_' + w) for w in _HIDDEN_AFFIXES)
    )


@dataclasses.dataclass(frozen=True)
class Evidence:
    id: str
    ref: str
    task_id: str
    step_id: str
    source_type: str
    content_type: str
    artifact_path: str
    inline_excerpt: str
    content_hash: str
    trust: str
    created_at: float
    expires_at: float | None
    metadata: dict[str, Any]


def _scrub(text: Any) -> str:
    cleaned = str(text or '')
    for pattern, replacement in _TEXT_RULES:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def redact(data: Any) -> Any:
    """A copy of `data` with secrets masked: hidden field names lose their value, strings lose
    anything shaped like a key, token or JWT. Tuples come back as lists."""
    match data:
        case str():
            return _scrub(data)
        case list() | tuple():
            return [redact(item) for item in data]
        case dict():
            masked = {}
            for raw_key, item in data.items():
                field_name = str(raw_key)
                masked[field_name] = '[REDACTED]' if _is_hidden_field(field_name) else redact(item)
            return masked
        case _:
            return data


def _to_text(result: Any) -> tuple[str, str]:
    """(text, content type) of a redacted result: canonical JSON for dicts and lists."""
    masked = redact(result)
    if not isinstance(masked, (dict, list)):
        return _scrub(str(masked)), 'text/plain'
    as_json = json.dumps(
        masked, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str
    )
    return as_json, 'application/json'


def _omission_note(count: int) -> str:
    return f'\n… [evidence excerpt omitted {count} chars] …\n'


def _head_tail(cap: int, note: str) -> tuple[int, int]:
    room = max(2, cap - len(note))
    head = int(room * 0.7)
    return head, room - head


def _clip(full: str, max_chars: int) -> str:
    """`full` cut to `max_chars` (at least 200): 70% from the start, the rest from the end."""
    cap = max(200, int(max_chars or 4000))
    size = len(full)
    if size > cap:
        head, tail = _head_tail(cap, _omission_note(size - cap))
        note = _omission_note(size - head - tail)
        # The count's digits may change the note's length, so the split is sized once more.
        head, tail = _head_tail(cap, note)
        full = full[:head] + note + full[-tail:]
    return full


def _safe_name(value: Any) -> str:
    return _UNSAFE_NAME.sub('_', str(value or 'unknown'))[:120]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _evidence_ref(task_id, step_id, evidence_id) -> str:
    return f'evidence://task/{task_id}/step/{step_id}/{evidence_id}'


def _remove_quietly(doomed: Path) -> None:
    with contextlib.suppress(OSError):
        doomed.unlink()


def _unlink_if_older(artifact: Path, cutoff: float) -> int:
    """1 when the file was older than `cutoff` and is now gone, else 0 (errors count as 0)."""
    with contextlib.suppress(OSError):
        if artifact.stat().st_mtime < cutoff:
            artifact.unlink()
            return 1
    return 0


# Metadata columns that map one to one onto Evidence fields.
_SAME_NAME_COLUMNS = (
    'id',
    'task_id',
    'step_id',
    'source_type',
    'content_type',
    'artifact_path',
    'content_hash',
    'trust',
    'created_at',
    'expires_at',
)


def _from_row(row: dict, excerpt: str) -> Evidence:
    copied = {column: row[column] for column in _SAME_NAME_COLUMNS}
    link = _evidence_ref(row['task_id'], row['step_id'], row['id'])
    extra = row.get('metadata') or {}
    return Evidence(ref=link, inline_excerpt=excerpt, metadata=extra, **copied)


class EvidenceStore:
    def __init__(
        self,
        runtime: context_runtime.ObserveRuntime,
        state_dir: _PathLike | None = None,
        encryptor: _TextFn | None = None,
        decryptor: _TextFn | None = None,
        ready_check: Callable[[], bool] | None = None,
    ):
        self._runtime = runtime
        self.state_dir = Path(state_dir) if state_dir else Path(config.STATE_DIR)
        self._folder = self.state_dir / 'evidence'
        self._seal = encryptor if encryptor else secrets_store.encrypt_required
        self._unseal = decryptor if decryptor else secrets_store.decrypt
        self._can_seal = ready_check if ready_check else secrets_store.encryption_available

    def ready(self) -> bool:
        """True when encryption works and the store folder exists (created on demand)."""
        usable = False
        with contextlib.suppress(Exception):
            if self._can_seal():
                self._folder.mkdir(parents=True, exist_ok=True)
                usable = True
        return usable

    def _write_artifact(self, task_id: str, evidence_id: str, sealed: str) -> Path:
        """Write the encrypted artifact atomically (temp file, then rename); returns its path."""
        folder = self._folder / _safe_name(task_id)
        folder.mkdir(parents=True, exist_ok=True)
        stem = _safe_name(evidence_id)
        final = folder / f'{stem}.enc'
        scratch = folder / f'.{stem}.{uuid.uuid4().hex}.tmp'
        scratch.write_text(sealed, encoding='utf-8')
        with contextlib.suppress(OSError):
            scratch.chmod(0o600)
        scratch.replace(final)
        return final

    def _inside_store(self, target: Path, allow_root: bool) -> bool:
        store = self._folder.resolve()
        return store in target.parents or (allow_root and target == store)

    def put(
        self,
        trace: context_runtime.TurnTrace,
        source_type: str,
        source_ref: str,
        result: Any,
        trust: str = 'tool_result',
        metadata: dict | None = None,
        excerpt_chars: int = 4000,
        max_artifact_bytes: int = 5_000_000,
        retention_seconds: int = 14 * 86400,
    ) -> Evidence:
        """Redact, encrypt and store one result for the step in `trace`."""
        if not (trace and self.ready()):
            raise RuntimeError(_NO_ENCRYPTION)
        full_text, content_type = _to_text(result)
        encoded = full_text.encode('utf-8', errors='replace')
        if len(encoded) > max(1024, int(max_artifact_bytes or 5_000_000)):
            raise ValueError(_TOO_LARGE)
        evidence_id = f'ev_{uuid.uuid4().hex}'
        created_at = time.time()
        expires_at = created_at + max(60, int(retention_seconds or 14 * 86400))
        digest = _sha256(encoded)
        preview = _clip(full_text, excerpt_chars)
        sealed_artifact = self._seal(full_text)
        sealed_preview = self._seal(preview)
        artifact = self._write_artifact(trace.task_id, evidence_id, sealed_artifact)
        stored_path = artifact.relative_to(self.state_dir).as_posix()
        extra = dict(metadata or {})
        recorded = self._runtime.persist_evidence_metadata(
            trace,
            evidence_id,
            source_type,
            source_ref,
            content_type,
            stored_path,
            sealed_preview,
            digest,
            trust,
            metadata={
                **extra,
                'store_version': EVIDENCE_STORE_VERSION,
                'artifact_bytes': len(encoded),
            },
            expires_at=expires_at,
        )
        if not recorded:
            _remove_quietly(artifact)
            raise RuntimeError(_NOT_RECORDED)
        stored = Evidence(
            id=evidence_id,
            ref=_evidence_ref(trace.task_id, trace.step_id, evidence_id),
            task_id=trace.task_id,
            step_id=trace.step_id,
            source_type=source_type,
            content_type=content_type,
            artifact_path=stored_path,
            inline_excerpt=preview,
            content_hash=digest,
            trust=trust,
            created_at=created_at,
            expires_at=expires_at,
            metadata=extra,
        )
        return stored

    def get(self, evidence_id: str) -> Evidence | None:
        """The evidence with its decrypted excerpt, or None when unknown or unreadable."""
        row = self._runtime.get_evidence_metadata(evidence_id)
        found = None
        if row:
            with contextlib.suppress(Exception):
                found = _from_row(row, self._unseal(row['excerpt_encrypted']))
        return found

    def get_valid(self, evidence_id: str, now: float | None = None) -> Evidence | None:
        """Evidence fit for reuse: its metadata exists, it has not expired, and the artifact
        still decrypts to content matching the stored hash."""
        found = self.get(evidence_id)
        moment = float(now or time.time())
        fresh = found is not None and (found.expires_at is None or moment < found.expires_at)
        intact = fresh and self._stored_digest(evidence_id) == found.content_hash
        return found if intact else None

    def _stored_digest(self, evidence_id: str):
        """Hash of the decrypted artifact, or None when it cannot be read."""
        digest = None
        with contextlib.suppress(Exception):
            plain = self.read_artifact(evidence_id)
            digest = _sha256(plain.encode('utf-8', errors='replace'))
        return digest

    def read_artifact(self, evidence_id: str) -> str:
        """Decrypted content of one artifact; refuses a stored path that leaves the store."""
        row = self._runtime.get_evidence_metadata(evidence_id)
        if not row:
            raise FileNotFoundError(_UNKNOWN)
        target = (self.state_dir / row['artifact_path']).resolve()
        if not self._inside_store(target, allow_root=True):
            raise ValueError(_ESCAPES_STORE)
        return self._unseal(target.read_text(encoding='utf-8'))

    def _drop_expired(self, rows) -> list:
        dropped = []
        for row in rows:
            target = (self.state_dir / row['artifact_path']).resolve()
            if self._inside_store(target, allow_root=False):
                _remove_quietly(target)
            dropped.append(row['id'])
        self._runtime.delete_evidence_metadata(dropped)
        return dropped

    def _drop_orphans(self, active: set, grace_seconds: int) -> int:
        """Delete artifacts no metadata points to, once older than the grace period, so a file
        written a moment before its database row is left alone."""
        cutoff = time.time() - max(60, int(grace_seconds or 3600))
        removed = 0
        for artifact in self._folder.glob('**/*.enc'):
            if artifact.relative_to(self.state_dir).as_posix() not in active:
                removed += _unlink_if_older(artifact, cutoff)
        return removed

    def cleanup(self, orphan_grace_seconds: int = 3600) -> dict[str, int]:
        """Delete expired evidence and old orphan artifacts."""
        if not self._folder.exists():
            return dict(expired=0, orphans=0)
        retention = self._runtime.evidence_retention_snapshot()
        expired = self._drop_expired(retention.get('expired') or [])
        active = set(retention.get('active_paths') or set())
        orphans = self._drop_orphans(active, orphan_grace_seconds)
        return {'expired': len(expired), 'orphans': orphans}
