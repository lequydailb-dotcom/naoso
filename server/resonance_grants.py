"""Pure permission rules of Resonance A4 (design resonance-a4-handoff-grants).

Nothing here reads the store or calls a model. The store (`resonance_store`) and the submit
contract (`resonance`) call these inside their own transactions:
- `path_key`: the normalised path key of ONE deliverable target (section 4.3 step 2, D15). A `.` or
  `..` segment is refused before resolving and no alias is opened. The key is a relative POSIX
  path, lower case on Windows.
- `narrow`: a child grant is only the INTERSECTION of the parent grant and what the child asks
  for (section 5.4). An unknown or missing field intersects to nothing.
- `allows`: whether a grant permits an action on exactly that target.
- `fingerprint`: the fingerprint of ONE submission (section 4.3 step 5).
- `ENGINE_CAPS`: what each engine can really do, as declared by the host (section 6.1).

A4 never grants anything from chat words (D1): no function here reads what the user wrote."""

from __future__ import annotations

import os
from contextlib import suppress
from hashlib import sha256 as _sha256
from json import dumps
from pathlib import Path
from typing import Any

POLICY_VERSION = 'grants.v1'
ACTIONS = ('read_deliverable', 'submit', 'publish')
# Actions of an A4 root grant. A4 has no `communicate` (D8): nothing in the contract hands work to
# another assistant.
ROOT_ACTIONS = ('read_deliverable', 'submit', 'publish')
SOURCES = ('owner_approved', 'legacy_frozen')


def _plainly_relative(raw: str) -> bool:
    """No drive, no leading slash, no control character, no empty, `.` or `..` segment."""
    rooted = raw.startswith(('/', '\\')) or Path(raw).is_absolute() or raw[1:2] == ':'
    return not (any(ord(ch) < 32 for ch in raw) or rooted) and all(
        segment not in ('', '.', '..') for segment in raw.replace('\\', '/').split('/')
    )


def path_key(brain_root: str, rel: Any) -> str | None:
    """The path key of a deliverable target, or None when the path is not accepted.

    Refused before resolving: empty, absolute, starting with a slash, holding a control character,
    or with a `.` or `..` segment (even `a/../a/x.md`, which `_brain_file` would take because it
    still resolves inside the brain). Then `_brain_file` (real resolve, symlinks pointing outside
    blocked), the `.md`/`.txt` suffix and the forbidden folders. The key is the relative POSIX
    path of the resolved file, lower case on Windows."""
    import resonance

    raw = str('' if rel is None else rel).strip()
    if raw and brain_root and _plainly_relative(raw):
        target = resonance._brain_file(brain_root, raw)
        accepted = (
            target is not None
            and target.suffix.lower() in resonance.PUBLISH_SUFFIXES
            and resonance._publish_allowed(brain_root, target)
        )
        if accepted:
            return _key_of(target, brain_root)
    return None


def _key_of(target: Path, brain_root: str) -> str | None:
    """The resolved file relative to the brain root, as POSIX (lower case on Windows)."""
    with suppress(Exception):
        relative = target.relative_to(Path(brain_root).resolve()).as_posix()
        return relative.lower() if os.name == 'nt' else relative


def _first_artifact_path(criteria):
    """The `path` of the first `artifact_contract` criterion that has one, else None."""
    for item in criteria or ():
        is_contract = isinstance(item, dict) and item.get('evaluator') == 'artifact_contract'
        if is_contract and (item.get('params') or {}).get('path'):
            return item['params']['path']
    return None


def deliverable_raw(criteria) -> str:
    """The revision's RAW deliverable path (the first `artifact_contract` path), not normalised.
    A raw path without a path key means the target was refused: the goal still NEEDS a scope and
    is blocked, it does not become "no scope needed"."""
    found = _first_artifact_path(criteria)
    return '' if found is None else str(found)


def deliverable_key(brain_root: str, criteria) -> str:
    """The path key of the ONE deliverable a revision needs: the first `artifact_contract` path
    (`_deliverable_rel`). Empty when there is no path or it is refused."""
    found = _first_artifact_path(criteria)
    return '' if found is None else (path_key(brain_root, found) or '')


def _set(value) -> list:
    """Sorted, de-duplicated non-empty strings of a list or tuple; [] for anything else."""
    items = value if isinstance(value, (list, tuple)) else ()
    return sorted({str(entry) for entry in items if isinstance(entry, str) and entry})


def _same(parent: dict, request: dict, field: str) -> bool:
    return str(parent.get(field) or '') == str(request.get(field) or '')


def narrow(parent: dict, request: dict) -> tuple:
    """The child grant = the intersection of the parent and the child's request. Returns
    (grant dict, "") or (None, reason).

    `goal_id` and `brain_id` must match. An unknown action, or a field that is not a list, gives
    an empty intersection for that field. `recipients` (communicate) exists only when the parent
    has it; A4 never grants it, so it is always empty."""
    if not (isinstance(parent, dict) and isinstance(request, dict)):
        return None, 'invalid'
    if not (_same(parent, request, 'goal_id') and _same(parent, request, 'brain_id')):
        return None, 'scope_mismatch'

    def shared(field: str) -> list:
        allowed = _set(parent.get(field))
        return [entry for entry in _set(request.get(field)) if entry in allowed]

    asked = _set(request.get('actions'))
    # Asking for any action outside ACTIONS voids the whole action list.
    unknown = isinstance(request.get('actions'), (list, tuple)) and not set(asked) <= set(ACTIONS)
    actions = [] if unknown else [name for name in shared('actions') if name in ACTIONS]
    grant = dict(
        goal_id=str(parent.get('goal_id') or ''),
        brain_id=str(parent.get('brain_id') or ''),
        actions=actions,
        write_paths=shared('write_paths'),
        read_paths=shared('read_paths'),
        recipients=shared('recipients'),
    )
    return grant, ''


def allows(grant: dict | None, action: str, key: str) -> bool:
    """Whether `grant` permits `action` on the target `key` (a path key); anything missing is no."""
    if not (grant and key and action in ACTIONS and action in _set(grant.get('actions'))):
        return False
    field = 'read_paths' if action == 'read_deliverable' else 'write_paths'
    return key in _set(grant.get(field))


def fingerprint(binding_id: str, key: str, sha256: str, source: str) -> str:
    """The whole-operation fingerprint of a submission: binding, target, content, source."""
    fields = [str(binding_id), str(key), str(sha256), str(source)]
    return _sha256(dumps(fields, ensure_ascii=False).encode('utf-8')).hexdigest()


def _caps(turn_key: bool, submit_tool: bool, observed_write: bool) -> dict:
    return {'turn_key': turn_key, 'submit_tool': submit_tool, 'observed_write': observed_write}


# What each engine really supports (section 6.1). `turn_key`: can carry the turn key to the hub;
# `submit_tool`: submits through `naota_submit_deliverable`; `observed_write`: Write receipts with
# an id (Claude Code only). Background work keeps the A1 to A3 lists (D5). Grok and Antigravity do
# not pass the turn key, so they take no chat handoff (D4).
ENGINE_CAPS = {
    engine: _caps(*flags)
    for engine, flags in (
        ('anthropic-cli', (True, True, True)),
        ('openai-oauth', (True, True, False)),
        ('grok-cli', (False, False, False)),
        ('antigravity-cli', (False, False, False)),
    )
}
API_PROVIDERS = tuple(
    'openrouter anthropic-api openai gemini groq deepseek ollama ollama-local openai-compat '
    'anthropic-compat'.split()
)


def engine_caps(provider: str) -> dict:
    name = str(provider or '').strip()
    known = ENGINE_CAPS.get(name)
    if known is not None:
        return dict(known)
    by_api = name in API_PROVIDERS
    return _caps(by_api, by_api, False)
