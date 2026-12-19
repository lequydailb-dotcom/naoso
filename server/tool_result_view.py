"""Explicit JSON views of a tool result, applied after the normal authorized run of the tool.

Nothing here caches, writes source files, replays a result or runs a tool again. A shape that is
not recognised, and any result that carries an error, is handed back exactly as it was."""

from __future__ import annotations

import contextlib
import json
from hashlib import sha256

# Keys kept as context on the way down a pointer, and kept in every record whatever `fields` says.
_META = frozenset(
    """id url source sources source_refs citations status status_code success successful isError
    error errors request_id trace_id next_cursor has_more path file_path record_id timestamp
    created_at updated_at verified_at source_read_at compiled_at total_count total next_page
    operation action affected_count
    """.split()
)
_FAILED_STATUSES = ('error', 'failed', 'failure')
_MAX_DEPTH = 50
_DEFAULT_LIMIT = 20
_MAX_LIMIT = 200
# Anything that goes wrong while reading or slicing means the original result is returned as is.
_GIVE_UP = (
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    RecursionError,
    OverflowError,
    UnicodeError,
)
_NOTE = (
    'Explicit view only. Omitted fields are not evidence of absence. '
    'Use an authorized read to retrieve more; never repeat a write for pagination.'
)


class _Unusable(Exception):
    """The view cannot be applied; the caller returns the original result."""


def _reports_failure(node: dict) -> bool:
    """Whether this one object says the call failed (not looking at its children)."""
    flagged = (
        node.get('isError') is True
        or node.get('success') is False
        or node.get('successful') is False
        or bool(node.get('error') or node.get('errors'))
    )
    code = node.get('status_code')
    return (
        flagged
        or str(node.get('status', '')).lower() in _FAILED_STATUSES
        or (isinstance(code, int) and code >= 400)
    )


def _children(value):
    if isinstance(value, dict):
        return value.values()
    return value if isinstance(value, list) else ()


def _has_error(value, depth=0):
    """True when any object in `value` reports a failure, or the nesting is suspiciously deep."""
    if depth > _MAX_DEPTH:
        return True
    failed_here = isinstance(value, dict) and _reports_failure(value)
    return failed_here or any(_has_error(child, depth + 1) for child in _children(value))


def _walk(data, pointer: str):
    """Follow a JSON pointer, gathering the metadata keys of every object passed on the way."""
    current, trail = data, []
    steps = pointer.split('/')[1:] if pointer else []
    for step in steps:
        if isinstance(current, dict):
            context = {key: val for key, val in current.items() if key in _META}
            if context:
                trail.append(context)
        name = step.replace('~1', '/').replace('~0', '~')
        in_list = isinstance(current, list)
        if in_list and not name.isdigit():
            raise _Unusable
        current = current[int(name)] if in_list else current[name]
    return current, trail


def _valid_fields(fields) -> bool:
    return fields is None or (isinstance(fields, list) and all(isinstance(f, str) for f in fields))


def _render(original, view: dict, tool_name: str) -> str:
    """The JSON text of the view; raises _Unusable or one of _GIVE_UP when it cannot be built."""
    text = original if isinstance(original, str) else json.dumps(original, ensure_ascii=False)
    if text.lstrip().startswith('ERROR:'):
        raise _Unusable
    parsed = json.loads(text)
    path = view.get('pointer', '')
    bad_path = not isinstance(path, str) or (path and not path.startswith('/'))
    if _has_error(parsed) or bad_path:
        raise _Unusable
    target, trail = _walk(parsed, path)
    wanted = view.get('fields')
    if not _valid_fields(wanted):
        raise _Unusable

    def trimmed(item):
        keep = wanted and isinstance(item, dict)
        return (
            {key: val for key, val in item.items() if key in wanted or key in _META}
            if keep
            else item
        )

    start = int(view.get('offset', 0))
    limit = int(view.get('limit', _DEFAULT_LIMIT))
    if start < 0 or not 1 <= limit <= _MAX_LIMIT:
        raise _Unusable
    if isinstance(target, list):
        count = len(target)
        shown = [trimmed(item) for item in target[start : start + limit]]
        reached = start + len(shown)
        following = reached if reached < count else None
    elif start:
        raise _Unusable
    else:
        count, shown, following = None, trimmed(target), None
    header = {
        'tool': tool_name,
        'pointer': path,
        'fields': wanted,
        'offset': start,
        'total_items': count,
        'next_offset': following,
        'original_chars': len(text),
        'original_sha256': sha256(text.encode()).hexdigest(),
        'note': _NOTE,
    }
    payload = {'result_view': header, 'source_metadata': trail, 'data': shown}
    return json.dumps(payload, ensure_ascii=False)


def project_result(original, view, *, tool_name=''):
    """Apply an explicit JSON pointer, field list and page; a response shape is never guessed."""
    if isinstance(view, dict) and view:
        with contextlib.suppress(_Unusable, *_GIVE_UP):
            return _render(original, view, tool_name)
    return original
