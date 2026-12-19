"""What a hook does with an incoming event BEFORE anything runs (webhook platform, M2).

A hook may carry `rules`, a JSON object whose keys are all optional. Every part is plain data, never code:

    schema       {"fields": {"data.order.id": {"type": "string", "required": true},
                             "data.order.total": {"type": "number"}}}
    filter       {"all": [{"path": "status", "op": "eq", "value": 1},
                          {"path": "items[*].name", "op": "contains", "quantifier": "any",
                           "value": "TRỢ LÝ AI NAOTA", "case_sensitive": false,
                           "reason": "product_not_found"}]}
    mapping      {"order_id": "data.order.id",
                  "total": {"path": "data.order.total", "type": "number", "default": 0},
                  "email": {"path": "data.customer.email", "transform": ["trim", "lower"]},
                  "title": {"template": "Đơn {order_id} - {email}"}}
    dedup        {"policy_version": 1, "missing": "quarantine", "ttl_s": 604800,
                  "business_paths": ["shop_id", "id", "status"]}
    correlation  "id"

`evaluate` applies them in a fixed order, identical in the worker and in simulation:

  parse    the body becomes a document (JSON, a form, or plain text as {"_text": ...}). When the hook has
           rules, a body it cannot read (broken JSON, JSON that is not UTF-8, an unknown content type) is
           `invalid`, which the API reports as quarantined.
  schema   required fields and their types; a failure is `invalid`.
  filter   conditions over the document; no match is `filtered` (ignored, with reason codes).
  mapping  named fields picked out, typed and transformed, handed to the run as DATA.
  dedup    a business key: the typed tuple of `business_paths`, serialised and hashed (only the hash is
           kept), inside the hook's own key space (or a namespace shared on purpose), for `ttl_s`.

Types are strict (spec section 5). `1` and `"1"` differ; a missing field is missing, never null, 0 or "";
`contains` over an array needs a `quantifier` (any or all); an object is never flattened to text for a
comparison. A different reading must be asked for: `"as": "number"` on a condition first converts a
numeric string. The stored trace records which condition passed, the type it saw and the reason code,
never the value itself (the body already holds it once). Only simulation (`reveal=True`) adds values.

The older M2 `business_key` block (namespace, entity, path or field, typed normaliser) is still accepted
and produces the same kind of hashed key.

Safety: nothing is evaluated as code, payload values are never used as patterns, templates swap `{name}`
by a plain scan (no attribute access), and depth, size and work are all bounded. The payload cannot change
the hook's level, target or instruction: rules only read it. This module never touches the store, the
network or a model.
"""

from __future__ import annotations

import hashlib
import json
import math
import operator
import re
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Any, Optional
from urllib.parse import parse_qs

# ---- limits -------------------------------------------------------------------------------------

RULES_MAX_BYTES = 16 * 1024
PATH_MAX = 200
PATH_SEGMENTS_MAX = 12
NODES_MAX = 100  # groups plus conditions in one filter (spec section 5)
CONDITIONS_MAX = NODES_MAX  # older name, still read elsewhere
DEPTH_MAX = 8
FIELDS_MAX = 40
VALUE_MAX = 2000  # characters of a mapped value or of a compared string
LIST_MAX = 50  # entries in an `in` list
ARRAY_SCAN_MAX = 500  # array elements one condition looks at
TRACE_VALUE_MAX = 120  # characters of a value shown in a simulation trace
TTL_MIN_S = 60
TTL_MAX_S = 366 * 86400
TTL_DEFAULT_S = 7 * 86400  # spec 6.2; the older business_key block keeps its 30 days
LEGACY_TTL_DEFAULT_S = 30 * 86400
# Largest exponent we accept as a number: turning 1e999999 into an int would take seconds.
NUM_EXP_MAX = 100
NUM_DIGITS_MAX = 60  # digits of an integer literal still read as a number
DEPTH_PAYLOAD_MAX = 64  # payload nesting; anything deeper is refused as invalid
# Serialised size of ONE mapped field (an object or list mapped with type any), then of all of them.
FIELD_JSON_MAX = 4000
FIELDS_JSON_MAX = 32000
KEY_PATHS_MAX = 6
CORRELATION_MAX = 120

_ORDERING_OPS = ('gt', 'gte', 'lt', 'lte')
_TEXT_OPS = ('contains', 'starts_with', 'ends_with')
PRESENCE_OPS = ('exists', 'missing', 'empty', 'not_empty')
OPS = ('eq', 'ne', 'in', 'not_in', 'exists', 'missing') + _ORDERING_OPS + _TEXT_OPS
OPS += ('empty', 'not_empty')
TYPES = ('string', 'number', 'integer', 'boolean', 'object', 'array', 'any')
KEY_TYPES = ('string', 'integer', 'email', 'phone')
AS_TYPES = ('number', 'integer', 'string', 'boolean')
TRANSFORMS = ('trim', 'lower', 'upper', 'digits', 'string', 'number', 'integer', 'boolean')
TRANSFORMS += ('first', 'join', 'length')
COND_KEYS = {'path', 'op', 'value', 'quantifier', 'case_sensitive', 'case', 'as', 'reason'}
# Names of mapped fields, which are also what `{name}` refers to inside a template.
NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,39}$')
NS_RE = re.compile(r'^[a-z0-9][a-z0-9_.-]{0,39}$')
CODE_RE = re.compile(r'^[a-z][a-z0-9_]{0,39}$')
_PATH_PIECE = re.compile(r'^([^\[\]]*)((?:\[(?:\d{1,4}|\*)\])*)$')
_PATH_INDEX = re.compile(r'\[(\d{1,4}|\*)\]')
WILD = '*'
_MISSING = object()


class RuleError(ValueError):
    """The rules themselves are wrong; the message is shown to the owner when saving."""


class TemplateError(ValueError):
    """A `{{...}}` value cannot be filled (missing field, an object inside text), so the action is skipped."""


# ---- paths --------------------------------------------------------------------------------------


def parse_path(path: str, wild: bool = True) -> list:
    """Split a dotted path into keys and indexes.

    `data.items[0].sku` gives ['data', 'items', 0, 'sku'] and `items[*].name` gives ['items', '*', 'name'].
    A leading `$.` is accepted. Keys that themselves contain a dot cannot be reached, which keeps paths
    simple. With `wild=False` a `[*]` is refused.
    """
    text = str(path or '').strip()
    if text == '$':
        return []
    if text.startswith('$.'):
        text = text[2:]
    if not text or len(text) > PATH_MAX:
        raise RuleError(f'bad path: {path!r}')
    segments: list = []
    for piece in text.split('.'):
        found = _PATH_PIECE.match(piece)
        if found is None or not (found.group(1) or found.group(2)):
            raise RuleError(f'bad path: {path!r}')
        key, brackets = found.groups()
        if key:
            segments.append(key)
        segments.extend(
            WILD if index == '*' else int(index) for index in _PATH_INDEX.findall(brackets)
        )
    if len(segments) > PATH_SEGMENTS_MAX:
        raise RuleError(f'path too deep: {path!r}')
    if not wild and WILD in segments:
        raise RuleError(f'`[*]` is not allowed here: {path!r}')
    if segments.count(WILD) > 1:
        raise RuleError(f'at most one `[*]` in a path: {path!r}')
    return segments


def _child(node: Any, segment: Any) -> Any:
    if isinstance(segment, int):
        if isinstance(node, list) and 0 <= segment < len(node):
            return node[segment]
        return _MISSING
    if isinstance(node, dict) and segment in node:
        return node[segment]
    return _MISSING


def get_path(doc: Any, path) -> Any:
    """The value at `path`, or the _MISSING marker. The payload's shape never makes this raise.

    A path through `[*]` gives a list with what each element holds at the rest of the path (an element
    without it shows as _MISSING), or _MISSING when there is no array at that point.
    """
    segments = parse_path(path) if isinstance(path, str) else path
    node = doc
    for position, segment in enumerate(segments):
        if segment == WILD:
            if not isinstance(node, list):
                return _MISSING
            remainder = segments[position + 1 :]
            return [get_path(item, remainder) for item in node[:ARRAY_SCAN_MAX]]
        node = _child(node, segment)
        if node is _MISSING:
            return _MISSING
    return node


# ---- reading the body ---------------------------------------------------------------------------


def _bounded(d: Decimal) -> bool:
    if not d.is_finite():
        return False
    return d.is_zero() or abs(d.adjusted()) <= NUM_EXP_MAX


class _NumberOutOfRange(ValueError):
    """A JSON number no business value has (`1e999999`, a 400-digit integer, NaN, Infinity).

    Such a number is never kept as text, because then `eq "1e999"` could match a number and break the
    rule that 1 is not '1' (spec section 5). The payload is reported as `bad_number`.
    """


def _parse_float(s: str):
    """A JSON float as an exact Decimal, but only within sane size (a huge exponent is slow or overflows)."""
    try:
        exact = Decimal(s)
    except InvalidOperation:
        raise _NumberOutOfRange(s[:40])
    if _bounded(exact):
        return exact
    raise _NumberOutOfRange(s[:40])


def _parse_whole(s: str):
    if len(s.lstrip('-')) <= NUM_DIGITS_MAX:
        return int(s)
    raise _NumberOutOfRange(s[:40])


def _refuse_constant(name: str):
    raise _NumberOutOfRange(name)


def _held(text: str, kind: str) -> tuple:
    return {'_text': text[:VALUE_MAX]}, kind


def _decode_json(text: str) -> tuple:
    """(document, kind) for text already known to be UTF-8 and not too deep.

    A lone surrogate written as an escape (`\\ud800`) passes the parser but cannot be stored or forwarded
    as UTF-8, so such a payload counts as `bad_utf8`, like bytes that do not decode.
    """
    doc = json.loads(
        text, parse_float=_parse_float, parse_int=_parse_whole, parse_constant=_refuse_constant
    )
    if '\\u' not in text and '\\U' not in text:
        return doc, 'json'
    try:
        json.dumps(doc, ensure_ascii=False, default=str).encode('utf-8')
    except UnicodeEncodeError:
        return _held(text, 'bad_utf8')
    return doc, 'json'


def _too_deep(text: str) -> bool:
    """True when [ and { (outside strings) nest deeper than DEPTH_PAYLOAD_MAX, found in one pass; the
    parser itself would recurse on it."""
    level = 0
    inside_string = escaped = False
    for ch in text:
        if inside_string:
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == '"':
                inside_string = False
            continue
        if ch == '"':
            inside_string = True
        elif ch in '[{':
            level += 1
            if level > DEPTH_PAYLOAD_MAX:
                return True
        elif ch in ']}':
            level -= 1
    return False


SUPPORTED_CT = ('json', 'x-www-form-urlencoded', 'text/plain')


def _form_fields(text: str) -> Optional[dict]:
    try:
        pairs = parse_qs(text, keep_blank_values=True)
    except ValueError:
        return None
    return {key: values[0] if len(values) == 1 else values for key, values in pairs.items()}


def parse_payload(body: bytes, content_type: str) -> tuple:
    """(document, kind) of a request body. Never raises.

    A JSON object or array is used as is, a form becomes {key: value} (a repeated key gives a list), and
    anything else becomes {"_text": text}. kind is one of: json, form, text, too_deep (nested deeper than
    DEPTH_PAYLOAD_MAX), bad_json (declared JSON that did not parse), bad_utf8 (JSON that is not UTF-8,
    RFC 8259), bad_number, unsupported (a content type rules cannot read).
    """
    raw = bytes(body or b'')
    text = raw.decode('utf-8', 'replace')
    ctype = (content_type or '').lower()
    has_text = bool(text.strip())
    shaped_like_json = text.lstrip()[:1] in ('{', '[')
    declared_json = 'json' in ctype
    if has_text and (declared_json or (shaped_like_json and not ctype)):
        try:
            raw.decode('utf-8')
        except UnicodeDecodeError:
            return _held(text, 'bad_utf8')
        if _too_deep(text):
            return _held(text, 'too_deep')
        try:
            return _decode_json(text)
        except _NumberOutOfRange:
            return _held(text, 'bad_number')
        except (ValueError, RecursionError):
            return _held(text, 'bad_json' if declared_json else 'text')
    sent_as_form = 'x-www-form-urlencoded' in ctype or 'multipart' in ctype
    if has_text and shaped_like_json and not sent_as_form and not _too_deep(text):
        # Some senders put JSON under text/plain or another label: read it as JSON when it parses.
        try:
            raw.decode('utf-8')
            return _decode_json(text)
        except _NumberOutOfRange:
            return _held(text, 'bad_number')
        except (ValueError, RecursionError, UnicodeDecodeError):
            pass
    if 'x-www-form-urlencoded' in ctype:
        form = _form_fields(text)
        if form is not None:
            return form, 'form'
    readable = ctype.startswith('text/') or any(label in ctype for label in SUPPORTED_CT)
    if ctype and not readable:
        return {'_text': text}, 'unsupported'
    return {'_text': text}, 'text'


# ---- value types --------------------------------------------------------------------------------

# bool before int: True is an int to Python but a boolean to a payload.
_TYPE_NAMES = (
    (bool, 'boolean'),
    (int, 'integer'),
    ((float, Decimal), 'number'),
    (str, 'string'),
    (list, 'array'),
    (dict, 'object'),
)


def type_of(v: Any) -> str:
    if v is _MISSING:
        return 'missing'
    if v is None:
        return 'null'
    for python_types, name in _TYPE_NAMES:
        if isinstance(v, python_types):
            return name
    return 'unknown'


def _as_decimal(v: Any) -> Optional[Decimal]:
    """A Decimal from a JSON number or a numeric string ("150000", "1.5e3"), else None.

    Booleans are not numbers, NaN and Infinity are refused. Used by the mapping's typed conversions and
    by `as: number`, never by a plain comparison (spec section 5: 1 is not "1").
    """
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, Decimal):
        number = v
    elif isinstance(v, int):
        if abs(v) >= 10**NUM_DIGITS_MAX:
            return None
        number = Decimal(v)
    elif isinstance(v, float):
        if math.isinf(v) or math.isnan(v):
            return None
        number = Decimal(repr(v))
    elif isinstance(v, str):
        cleaned = v.strip().replace('_', '')
        if not cleaned or len(cleaned) > 60:
            return None
        try:
            number = Decimal(cleaned)
        except InvalidOperation:
            return None
    else:
        return None
    return number if _bounded(number) else None


def _is_numeric(v: Any) -> bool:
    if isinstance(v, bool):
        return False
    return isinstance(v, (int, float, Decimal))


def _real_number(v: Any) -> Optional[Decimal]:
    """Only a real JSON number, never a string that looks like one."""
    if not _is_numeric(v):
        return None
    return _as_decimal(v)


def _matches_type(v: Any, t: str) -> bool:
    if t == 'any':
        return True
    kind = type_of(v)
    if t == 'number':
        return kind in ('number', 'integer')
    if t != 'integer':
        return kind == t
    if kind != 'number':
        return kind == 'integer'
    whole = _as_decimal(v)
    return whole is not None and whole == whole.to_integral_value()


def _plain(v: Any, depth: int = 0) -> Any:
    """A JSON-safe copy for traces, fields and prompts.

    A Decimal becomes an int, or a float only when that is exact enough, otherwise its exact text. That
    avoids inf and NaN (JSON responses refuse them) and avoids a float that would make two different big
    numbers look equal.
    """
    if depth > DEPTH_PAYLOAD_MAX:
        return '…'
    if isinstance(v, dict):
        return {str(key): _plain(item, depth + 1) for key, item in v.items()}
    if isinstance(v, list):
        return [_plain(item, depth + 1) for item in v]
    if isinstance(v, float):
        return str(v) if math.isnan(v) or math.isinf(v) else v
    if not isinstance(v, Decimal):
        return v
    if not _bounded(v):
        return str(v)
    if v == v.to_integral_value() and abs(v) < Decimal(10) ** 15:
        return int(v)
    if abs(v.adjusted()) <= 15 and len(v.as_tuple().digits) <= 15:
        return float(v)
    return str(v)


def _clip_preview(text: str) -> str:
    return text[:TRACE_VALUE_MAX] + '…'


def _preview(v: Any) -> Any:
    """A value shortened for a simulation trace."""
    if v is _MISSING:
        return None
    shown = _plain(v)
    if isinstance(shown, str) and len(shown) > TRACE_VALUE_MAX:
        return _clip_preview(shown)
    if isinstance(shown, (dict, list)):
        serialised = json.dumps(shown, ensure_ascii=False)
        if len(serialised) > TRACE_VALUE_MAX:
            return _clip_preview(serialised)
    return shown


# ---- checking rules when the owner saves them ---------------------------------------------------

_RULE_PARTS = {'schema', 'filter', 'mapping', 'business_key', 'dedup', 'correlation'}


def validate(rules: Any) -> dict:
    """The rules normalised, or RuleError naming the faulty part. None, '' or {} means no rules."""
    if rules is None or rules == '' or rules == {}:
        return {}
    if isinstance(rules, str):
        try:
            rules = json.loads(rules)
        except ValueError as e:
            raise RuleError(f'rules are not valid JSON: {e}')
    if not isinstance(rules, dict):
        raise RuleError('rules must be an object')
    size = len(json.dumps(rules, ensure_ascii=False).encode('utf-8'))
    if size > RULES_MAX_BYTES:
        raise RuleError(f'rules larger than {RULES_MAX_BYTES} bytes')
    extra = set(rules) - _RULE_PARTS
    if extra:
        raise RuleError(f'unknown rule part: {sorted(extra)[0]}')
    if rules.get('business_key') and rules.get('dedup'):
        raise RuleError('use `dedup` or the older `business_key`, not both')
    clean: dict = {}
    if rules.get('schema'):
        clean['schema'] = _v_schema(rules['schema'])
    if rules.get('filter'):
        clean['filter'] = validate_condition(rules['filter'])
    if rules.get('mapping'):
        clean['mapping'] = _check_mapping(rules['mapping'])
    mapped = clean.get('mapping', {})
    if rules.get('dedup'):
        clean['dedup'] = _check_dedup(rules['dedup'], mapped)
    elif rules.get('business_key'):
        clean['dedup'] = _check_legacy_key(rules['business_key'], mapped)
    correlation = rules.get('correlation')
    if correlation:
        if not isinstance(correlation, str):
            raise RuleError('correlation is the path of one value (for example an order id)')
        parse_path(correlation, wild=False)
        clean['correlation'] = correlation
    return clean


def validate_condition(c: Any) -> dict:
    """A filter (or an action's `when`) normalised. Raises RuleError."""
    nodes_seen = 0

    def walk(node: Any, depth: int) -> dict:
        nonlocal nodes_seen
        if depth > DEPTH_MAX:
            raise RuleError(f'filter nested deeper than {DEPTH_MAX}')
        if not isinstance(node, dict):
            raise RuleError('a filter condition must be an object')
        nodes_seen += 1
        if nodes_seen > NODES_MAX:
            raise RuleError(f'filter has more than {NODES_MAX} nodes')
        for group in ('all', 'any'):
            if group not in node:
                continue
            if set(node) != {group}:
                raise RuleError(f'`{group}` stands alone in its object')
            members = node[group]
            if not isinstance(members, list) or not members:
                raise RuleError(f'`{group}` needs a non-empty list')
            return {group: [walk(member, depth + 1) for member in members]}
        if 'not' in node:
            if set(node) != {'not'}:
                raise RuleError('`not` stands alone in its object')
            return {'not': walk(node['not'], depth + 1)}
        return _check_leaf(node)

    return walk(c, 1)


def _check_leaf(c: dict) -> dict:
    unknown = set(c) - COND_KEYS
    if unknown:
        raise RuleError(f'unknown key in a filter condition: {sorted(unknown)[0]}')
    op = str(c.get('op') or 'eq')
    if op not in OPS:
        raise RuleError(f'unknown filter op: {op}')
    path = str(c.get('path') or '')
    segments = parse_path(path)
    leaf: dict = {'path': path, 'op': op}
    quantifier = c.get('quantifier')
    if quantifier is not None:
        if quantifier not in ('any', 'all'):
            raise RuleError(f'filter on {path}: quantifier is any or all')
        leaf['quantifier'] = quantifier
    elif WILD in segments and op not in ('exists', 'missing'):
        raise RuleError(f'filter on {path}: a `[*]` path needs quantifier any or all')
    if 'as' in c:
        if c['as'] not in AS_TYPES:
            raise RuleError(f'filter on {path}: `as` is one of {", ".join(AS_TYPES)}')
        leaf['as'] = c['as']
    reason = c.get('reason')
    if reason is not None:
        if not isinstance(reason, str) or not CODE_RE.match(reason):
            raise RuleError(f'filter on {path}: reason is a short code (a-z, 0-9, _)')
        leaf['reason'] = reason
    sensitive = c.get('case_sensitive')
    if sensitive is not None and not isinstance(sensitive, bool):
        raise RuleError(f'filter on {path}: case_sensitive is true or false')
    if sensitive is False or c.get('case') == 'insensitive':
        leaf['case_sensitive'] = False
    if op in PRESENCE_OPS:
        return leaf
    if 'value' not in c:
        raise RuleError(f'filter on {path}: `{op}` needs a value')
    wanted = c['value']
    if op in ('in', 'not_in'):
        if not isinstance(wanted, list) or not wanted or len(wanted) > LIST_MAX:
            raise RuleError(f'filter on {path}: `{op}` needs a list of 1 to {LIST_MAX} values')
        if any(isinstance(item, (dict, list)) for item in wanted):
            raise RuleError(f'filter on {path}: list values must be plain')
    elif isinstance(wanted, (dict, list)):
        raise RuleError(f'filter on {path}: the value must be plain')
    elif op in _ORDERING_OPS and _real_number(wanted) is None:
        raise RuleError(f'filter on {path}: `{op}` needs a number')
    elif op in _TEXT_OPS and not isinstance(wanted, str):
        raise RuleError(f'filter on {path}: `{op}` compares text: the value must be a string')
    if isinstance(wanted, str) and len(wanted) > VALUE_MAX:
        raise RuleError(f'filter on {path}: value too long')
    leaf['value'] = wanted
    return leaf


def _v_schema(s: Any) -> dict:
    if not isinstance(s, dict) or not isinstance(s.get('fields'), dict):
        raise RuleError('schema needs a `fields` object')
    declared = s['fields']
    if len(declared) > FIELDS_MAX:
        raise RuleError(f'schema has more than {FIELDS_MAX} fields')
    checked = {}
    for path, spec in declared.items():
        parse_path(path, wild=False)
        spec = {'type': spec} if isinstance(spec, str) else spec
        if not isinstance(spec, dict):
            raise RuleError(f'schema field {path}: expected an object')
        kind = str(spec.get('type') or 'any')
        if kind not in TYPES:
            raise RuleError(f'schema field {path}: unknown type {kind}')
        checked[path] = {'type': kind, 'required': bool(spec.get('required', False))}
    return {'fields': checked}


_TRANSFORM_LIST = ', '.join(TRANSFORMS)


def _check_mapping(m: Any) -> dict:
    if not isinstance(m, dict):
        raise RuleError('mapping must be an object of name -> path or spec')
    if len(m) > FIELDS_MAX:
        raise RuleError(f'mapping has more than {FIELDS_MAX} fields')
    checked: dict = {}
    for name, spec in m.items():
        if not NAME_RE.match(str(name)):
            raise RuleError(f'mapping name {name!r}: use letters, digits and _ (max 40)')
        spec = {'path': spec} if isinstance(spec, str) else spec
        if not isinstance(spec, dict):
            raise RuleError(f'mapping {name}: expected a path or an object')
        field_rule: dict = {}
        if 'template' in spec:
            template = str(spec['template'])
            if len(template) > VALUE_MAX:
                raise RuleError(f'mapping {name}: template too long')
            for ref in _brace_names(template):
                if ref not in checked:
                    raise RuleError(
                        f'mapping {name}: template uses {{{ref}}}, which is not a field mapped above it'
                    )
            field_rule['template'] = template
        elif 'path' in spec:
            parse_path(spec['path'])
            field_rule['path'] = str(spec['path'])
        elif 'value' in spec:
            if isinstance(spec['value'], (dict, list)):
                raise RuleError(f'mapping {name}: a constant must be plain')
            field_rule['value'] = spec['value']
        else:
            raise RuleError(f'mapping {name}: needs `path`, `template` or `value`')
        kind = str(spec.get('type') or 'any')
        if kind not in TYPES:
            raise RuleError(f'mapping {name}: unknown type {kind}')
        field_rule['type'] = kind
        steps = spec.get('transform') or []
        if isinstance(steps, str):
            steps = [steps]
        allowed = isinstance(steps, list) and len(steps) <= 6
        if not allowed or any(str(step) not in TRANSFORMS for step in steps):
            raise RuleError(f'mapping {name}: transforms are {_TRANSFORM_LIST} (at most 6)')
        field_rule['transform'] = [str(step) for step in steps]
        if 'default' in spec:
            if isinstance(spec['default'], (dict, list)):
                raise RuleError(f'mapping {name}: the default must be plain')
            field_rule['default'] = spec['default']
        field_rule['required'] = bool(spec.get('required', False))
        checked[str(name)] = field_rule
    return checked


def _ttl_seconds(raw, fallback: int) -> int:
    try:
        seconds = fallback if raw is None else int(raw)
    except (TypeError, ValueError):
        raise RuleError('dedup ttl_s must be a number of seconds')
    if seconds < TTL_MIN_S or seconds > TTL_MAX_S:
        raise RuleError(f'dedup ttl_s between {TTL_MIN_S} and {TTL_MAX_S}')
    return seconds


def _namespace(raw: Any, label: str) -> str:
    space = str(raw or '').strip().lower()
    if space and not NS_RE.match(space):
        raise RuleError(f'{label} namespace: lowercase letters, digits, . _ - (max 40)')
    return space


_DEDUP_KEYS = {'policy_version', 'business_paths', 'ttl_s', 'missing', 'namespace', 'fields'}


def _check_dedup(d: Any, mapping: dict) -> dict:
    """Spec 6.2: {"policy_version": 1, "business_paths": [...], "ttl_s": 604800, "missing": "quarantine",
    "namespace": "<optional, shares the key space with other hooks of the brain>"}."""
    if not isinstance(d, dict):
        raise RuleError('dedup must be an object')
    unknown = set(d) - _DEDUP_KEYS
    if unknown:
        raise RuleError(f'unknown key in dedup: {sorted(unknown)[0]}')
    paths = d.get('business_paths') or []
    named = d.get('fields') or []
    if not (isinstance(paths, list) and isinstance(named, list)) or not (paths or named):
        raise RuleError(
            'dedup needs business_paths (a list of paths) or fields (mapped field names)'
        )
    if len(paths) + len(named) > KEY_PATHS_MAX:
        raise RuleError(f'dedup: at most {KEY_PATHS_MAX} parts in a key')
    for path in paths:
        parse_path(path, wild=False)
    for name in named:
        if name not in mapping:
            raise RuleError(f'dedup field {name!r} is not a mapped field')
    version = d.get('policy_version', 1)
    if isinstance(version, bool) or not isinstance(version, int) or not 1 <= version <= 9999:
        raise RuleError('dedup policy_version is a whole number from 1')
    when_missing = str(d.get('missing') or 'quarantine')
    if when_missing not in ('quarantine', 'accept'):
        raise RuleError('dedup missing: quarantine or accept')
    space = _namespace(d.get('namespace'), 'dedup')
    parts = [{'path': str(path)} for path in paths]
    parts += [{'field': str(name)} for name in named]
    return {
        'parts': parts,
        'policy_version': version,
        'ttl_s': _ttl_seconds(d.get('ttl_s'), TTL_DEFAULT_S),
        'missing': when_missing,
        'namespace': space,
    }


def _check_legacy_key(b: Any, mapping: dict) -> dict:
    """The M2 `business_key` block, read into the same shape as `dedup` (one part with a typed
    normaliser, plus an entity)."""
    if not isinstance(b, dict):
        raise RuleError('business_key must be an object')
    space = _namespace(b.get('namespace'), 'business_key')
    entity = str(b.get('entity') or '').strip().lower()
    if not NS_RE.match(entity):
        raise RuleError('business_key needs an `entity` (for example order, contact, payment)')
    if b.get('field'):
        if str(b['field']) not in mapping:
            raise RuleError(f'business_key field {b["field"]!r} is not a mapped field')
        part = {'field': str(b['field'])}
    else:
        parse_path(b.get('path') or '', wild=False)
        part = {'path': str(b.get('path'))}
    kind = str(b.get('type') or 'string')
    if kind not in KEY_TYPES:
        raise RuleError(f'business_key type: one of {", ".join(KEY_TYPES)}')
    part['normalize'] = kind
    on_missing = str(b.get('on_missing') or 'accept')
    if on_missing not in ('accept', 'reject'):
        raise RuleError('business_key on_missing: accept or reject')
    return {
        'parts': [part],
        'policy_version': 1,
        'entity': entity,
        'ttl_s': _ttl_seconds(b.get('ttl_s'), LEGACY_TTL_DEFAULT_S),
        'missing': 'accept' if on_missing == 'accept' else 'quarantine',
        'namespace': space,
    }


# ---- evaluating conditions ----------------------------------------------------------------------


def _folded(v: str, case_sensitive: bool) -> str:
    """Text as compared: NFC first, so "ợ" typed as one code point or as o plus two marks is the same
    letter (spec section 15, Unicode rows), then case folding when asked."""
    composed = unicodedata.normalize('NFC', v[:VALUE_MAX])
    return composed if case_sensitive else composed.casefold()


def _equal(a: Any, b: Any, case_sensitive: bool) -> bool:
    """Strict equality: numbers with numbers (1 == 1.0), text with text, booleans with booleans, null
    with null. Anything across kinds is unequal."""
    if _is_numeric(a) and _is_numeric(b):
        left, right = _as_decimal(a), _as_decimal(b)
        return left is not None and right is not None and left == right
    if isinstance(a, str) and isinstance(b, str):
        return _folded(a, case_sensitive) == _folded(b, case_sensitive)
    if isinstance(a, bool) and isinstance(b, bool):
        return a == b
    return a is None and b is None


_TRUE_WORDS = ('1', 'true', 'yes', 'on')
_FALSE_WORDS = ('0', 'false', 'no', 'off')


def _coerce(v: Any, as_type: str) -> Any:
    """The explicit reading a condition asked for with `as`; _MISSING when the value cannot be read so."""
    if as_type in ('number', 'integer'):
        number = _as_decimal(v)
        if number is None:
            return _MISSING
        if as_type == 'number':
            return number
        return int(number) if number == number.to_integral_value() else _MISSING
    if as_type == 'string':
        if isinstance(v, str):
            return v
        if isinstance(v, bool):
            return 'true' if v else 'false'
        return str(_plain(v)) if _is_numeric(v) else _MISSING
    if as_type == 'boolean':
        if isinstance(v, bool):
            return v
        word = v.strip().casefold() if isinstance(v, str) else ''
        if word in _TRUE_WORDS:
            return True
        if word in _FALSE_WORDS:
            return False
        return _MISSING
    return v


_ORDERING = {'gt': operator.gt, 'gte': operator.ge, 'lt': operator.lt, 'lte': operator.le}


def _test_one(op: str, v: Any, want: Any, case_sensitive: bool) -> Optional[bool]:
    """One value against one condition. None means the types cannot be compared (type_mismatch)."""
    if op in ('eq', 'ne'):
        same = _equal(v, want, case_sensitive)
        return same if op == 'eq' else not same
    if op in ('in', 'not_in'):
        listed = any(_equal(v, option, case_sensitive) for option in want)
        return listed if op == 'in' else not listed
    if op in _ORDERING:
        left, right = _real_number(v), _real_number(want)
        if left is None or right is None:
            return None
        return _ORDERING[op](left, right)
    if op in _TEXT_OPS:
        # A number or an object is never turned into text to be compared (spec section 5).
        if not (isinstance(v, str) and isinstance(want, str)):
            return None
        haystack, needle = _folded(v, case_sensitive), _folded(want, case_sensitive)
        if op == 'contains':
            return needle in haystack
        if op == 'starts_with':
            return haystack.startswith(needle)
        return haystack.endswith(needle)
    return None


def _is_blank(v: Any) -> bool:
    if v is _MISSING or v is None:
        return True
    return isinstance(v, (str, list, dict)) and not v


def _failure_code(cond: dict, why: str) -> str:
    """Reason code of a failing condition: the owner's own label, else `why` (missing_field,
    type_mismatch, empty_array, quantifier_required), else `<field>_mismatch` (spec section 5:
    status_mismatch, missing_field...)."""
    if cond.get('reason'):
        return cond['reason']
    if why:
        return why
    keys = [seg for seg in parse_path(cond['path']) if isinstance(seg, str) and seg != WILD]
    base = keys[-1] if keys else 'value'
    stem = re.sub(r'[^a-z0-9_]', '_', base.lower())[:30].strip('_') or 'value'
    return f'{stem}_mismatch'


def _presence(cond: dict, op: str, v: Any, wild: bool) -> tuple:
    """`exists` / `missing`."""
    if not wild:
        present = v is not _MISSING
    elif v is _MISSING:
        present = False
    elif cond.get('quantifier') == 'all':
        present = bool(v) and all(item is not _MISSING for item in v)
    else:
        present = any(item is not _MISSING for item in v)
    passed = present if op == 'exists' else not present
    if passed:
        return passed, v, '', ''
    return passed, v, 'missing_field' if op == 'exists' else 'field_present', ''


def _blankness(cond: dict, op: str, v: Any, wild: bool) -> tuple:
    """`empty` / `not_empty`."""
    want_blank = op == 'empty'
    if not wild:
        return _is_blank(v) == want_blank, v, '', ''
    if v is _MISSING:
        return want_blank, v, '', ''
    if not cond.get('quantifier'):
        return False, v, '', 'quantifier_required'
    hits = [_is_blank(item) == want_blank for item in v]
    combine = all if cond['quantifier'] == 'all' else any
    passed = bool(hits) and combine(hits)
    if passed or v:
        return passed, v, '', ''
    return passed, v, 'empty_array', ''


def eval_leaf(cond: dict, doc: Any) -> tuple:
    """(passed, actual, why, error) for one condition.

    `why` is '' or the reason code of a failure. `error` is a fault of the rule against this payload
    (`quantifier_required`): the event is quarantined instead of counting as a match or a miss.
    """
    op = cond['op']
    segments = parse_path(cond['path'])
    actual = get_path(doc, segments)
    wild = WILD in segments
    if op in ('exists', 'missing'):
        return _presence(cond, op, actual, wild)
    if op in ('empty', 'not_empty'):
        return _blankness(cond, op, actual, wild)
    if actual is _MISSING:
        return False, actual, 'missing_field', ''
    quantifier = cond.get('quantifier')
    if wild or isinstance(actual, list):
        if not quantifier:
            return False, actual, '', 'quantifier_required'
        candidates = actual if wild else actual[:ARRAY_SCAN_MAX]
        if not candidates:
            return False, actual, 'empty_array', ''
    else:
        candidates = [actual]
    case_sensitive = cond.get('case_sensitive', True)
    as_type = cond.get('as')
    outcomes = []
    for item in candidates:
        if item is not _MISSING and as_type:
            item = _coerce(item, as_type)
        if item is _MISSING:
            outcomes.append(None)
        else:
            outcomes.append(_test_one(op, item, cond.get('value'), case_sensitive))
    if quantifier == 'all':
        passed = all(result is True for result in outcomes)
        settled = any(result is False for result in outcomes)
    else:
        passed = any(result is True for result in outcomes)
        settled = passed
    # Still open while an unreadable item could change the answer: `any` with no True and some unknown,
    # `all` with no False and some unknown. The leaf is then unknown (a `not` around it stays unknown),
    # never a plain False.
    why = ''
    if not passed and not settled and None in outcomes:
        unknown = [item for item, result in zip(candidates, outcomes) if result is None]
        why = 'missing_field' if all(item is _MISSING for item in unknown) else 'type_mismatch'
    return passed, actual, why, ''


# A leaf that failed because its field is missing or has another type is UNKNOWN rather than false, and
# `not` keeps it unknown: `not (status eq 4)` on a payload without `status` is filtered (missing_field),
# never a match (spec section 5, strict types). So there are three values, True, False and None
# (unknown), and a filter passes only on True.
_UNDECIDED_REASONS = ('missing_field', 'type_mismatch')


def _walk_condition(
    cond: dict, doc: Any, steps: list, errors: list, reveal: bool
) -> Optional[bool]:
    for group, stop_on in (('all', False), ('any', True)):
        if group not in cond:
            continue
        undecided = False
        for member in cond[group]:
            result = _walk_condition(member, doc, steps, errors, reveal)
            if result is stop_on:
                return stop_on
            undecided = undecided or result is None
        return None if undecided else not stop_on
    if 'not' in cond:
        inner = _walk_condition(cond['not'], doc, steps, errors, reveal)
        if inner is None:
            return None
        if inner:
            # The inner condition held, so `not` fails: record which one, or the reason would be empty.
            code = cond.get('reason') or 'excluded_by_not'
            steps.append({'path': '(not)', 'op': 'not', 'pass': False, 'type': '', 'code': code})
        return not inner
    passed, actual, why, fault = eval_leaf(cond, doc)
    step = {'path': cond['path'], 'op': cond['op'], 'pass': passed, 'type': type_of(actual)}
    if not passed:
        step['code'] = fault or _failure_code(cond, why)
    if fault:
        errors.append(f'{cond["path"]}: {fault}')
    if reveal:
        step['actual'] = _preview(actual)
        if 'value' in cond:
            step['value'] = _preview(cond['value'])
    steps.append(step)
    undecided = not passed and not fault and why in _UNDECIDED_REASONS
    if undecided and cond['op'] not in PRESENCE_OPS:
        return None
    return passed


def eval_condition(cond: dict, doc: Any) -> tuple:
    """(passed, reason_code, error) of an already validated condition (an action's `when`). Never raises."""
    trail: list = []
    faults: list = []
    try:
        passed = _walk_condition(cond, doc, trail, faults, False) is True
    except Exception as e:
        # Fail closed: an unexpected fault means the action does not run.
        return False, 'evaluation_error', type(e).__name__
    if faults:
        return False, 'quantifier_required', faults[0]
    if passed:
        return True, '', ''
    first_code = next((s.get('code') for s in trail if not s['pass'] and s.get('code')), '')
    return False, first_code or 'condition_failed', ''


# ---- transforms and text ------------------------------------------------------------------------


def _as_text(v: Any) -> str:
    """Text of a scalar for templates and transforms (callers refuse objects first)."""
    if v is None:
        return ''
    if isinstance(v, bool):
        return 'true' if v else 'false'
    if isinstance(v, str):
        return v[:VALUE_MAX]
    if isinstance(v, Decimal):
        return format(v, 'f') if _bounded(v) else str(v)
    return str(_plain(v))


def _as_json_text(v: Any) -> str:
    return json.dumps(_plain(v), ensure_ascii=False)


def _text_or_json(v: Any) -> str:
    return _as_json_text(v) if isinstance(v, (dict, list)) else _as_text(v)


_YES_WORDS = ('1', 'true', 'yes', 'on', 'y')
_NO_WORDS = ('0', 'false', 'no', 'off', 'n', '')


def _to_boolean(v: Any) -> Optional[bool]:
    if isinstance(v, bool):
        return v
    word = _as_text(v).strip().lower()
    if word in _YES_WORDS:
        return True
    if word in _NO_WORDS:
        return False
    return None


def _to_integer(v: Any) -> Optional[int]:
    number = _as_decimal(v)
    return None if number is None else int(number.to_integral_value())


def _first_item(v: Any) -> Any:
    if not isinstance(v, list):
        return v
    return v[0] if v else None


def _joined(v: Any) -> Any:
    if not isinstance(v, list):
        return v
    scalars = (item for item in v[:LIST_MAX] if not isinstance(item, (dict, list)))
    return ', '.join(_as_text(item) for item in scalars)


def _on_text(method: str):
    return lambda v: getattr(v, method)() if isinstance(v, str) else v


_TRANSFORM_STEPS = {
    'trim': _on_text('strip'),
    'lower': _on_text('lower'),
    'upper': _on_text('upper'),
    'digits': lambda v: ''.join(ch for ch in _as_text(v) if ch.isdigit()),
    'string': _text_or_json,
    'number': _as_decimal,
    'integer': _to_integer,
    'boolean': _to_boolean,
    'first': _first_item,
    'join': _joined,
    'length': lambda v: len(v) if isinstance(v, (str, list, dict)) else None,
}


def _apply_transform(v: Any, name: str) -> Any:
    if v is None:
        return None
    step = _TRANSFORM_STEPS.get(name)
    return v if step is None else step(v)


_BRACE_NAME = r'\{([A-Za-z_][A-Za-z0-9_]{0,39})\}'
_LONE_BRACE_NAME = re.compile(r'(?<!\{)' + _BRACE_NAME + r'(?!\})')


def _brace_names(template: str) -> list:
    return _LONE_BRACE_NAME.findall(template)


def render_template(tpl: str, fields: dict) -> str:
    """Each `{name}` becomes the mapped field's text. Nothing else is read: no attribute access, no
    format spec, no nesting. An unknown name stays as written."""

    def fill(found) -> str:
        name = found.group(1)
        if name not in fields:
            return found.group(0)
        value = fields[name]
        return '' if value is None else _text_or_json(value)

    return re.sub(_BRACE_NAME, fill, tpl)[:VALUE_MAX]


_EXPRESSION = re.compile(
    r'\{\{\s*([A-Za-z_][A-Za-z0-9_]{0,39})((?:\.[A-Za-z0-9_\-]+|\[(?:\d{1,4}|\*)\])*)\s*\}\}'
)
TEMPLATE_ROOTS = ('payload', 'fields', 'event', 'delivery')
DEPTH_TEMPLATE_MAX = 6


def template_refs(value: Any) -> list:
    """The `{{root.path}}` expressions in a value, as (root, rest) pairs (checked when an action is saved)."""
    if isinstance(value, str):
        return [found.groups() for found in _EXPRESSION.finditer(value)]
    return []


def validate_template(value: Any, where: str) -> None:
    roots = ', '.join(TEMPLATE_ROOTS)
    for root, rest in template_refs(value):
        if root not in TEMPLATE_ROOTS:
            raise RuleError(f'{where}: {{{{{root}...}}}} is not one of {roots}')
        if rest:
            parse_path(rest.lstrip('.'))


def _resolve(ctx: dict, root: str, rest: str) -> Any:
    base = ctx.get(root, _MISSING)
    if base is _MISSING:
        raise TemplateError(f'{{{{{root}}}}} is not available')
    found = get_path(base, parse_path(rest.lstrip('.'))) if rest else base
    absent = found is _MISSING or found is None
    if absent or (isinstance(found, list) and any(item is _MISSING for item in found)):
        raise TemplateError(f'{{{{{root}{rest}}}}} is missing in this event')
    return found


def render_value(value: Any, ctx: dict) -> Any:
    """Fill one tool argument (spec 8.3).

    `{{payload.bill_full_name}}` is a data path and nothing more: no function, no import, no secret. A
    value made of ONE expression keeps its type (a list stays a list); an object or list inside longer
    text is written as compact JSON. A missing field raises TemplateError, so a recipient, amount or id
    is never sent empty. The older `{name}` form reads a mapped field, and `{_delivery_id}`,
    `{_event_id}`, `{_hook_id}` read the run's ids.
    """
    if not isinstance(value, str):
        return value
    whole = _EXPRESSION.fullmatch(value) if value == value.strip() else None
    if whole:
        return _plain(_resolve(ctx, whole.group(1), whole.group(2)))

    event = ctx.get('event') or {}
    run_ids = {
        '_delivery_id': (ctx.get('delivery') or {}).get('id'),
        '_event_id': event.get('id'),
        '_hook_id': event.get('hook_id'),
    }
    mapped = ctx.get('fields') or {}

    def old_style(found) -> str:
        name = found.group(1)
        if run_ids.get(name):
            return str(run_ids[name])
        if name not in mapped:
            return found.group(0)  # not a field, so it is literal text
        field_value = mapped[name]
        if field_value is None:
            raise TemplateError(f'{{{name}}} is missing in this event')
        if isinstance(field_value, (dict, list)):
            raise TemplateError(f'{{{name}}} is an object or a list')
        return _as_text(field_value)

    def expression(found) -> str:
        resolved = _resolve(ctx, found.group(1), found.group(2))
        if isinstance(resolved, (dict, list)):
            return json.dumps(_plain(resolved), ensure_ascii=False, separators=(',', ':'))
        return _as_text(resolved)

    # The `{name}` form is only read in the template's own text, never inside a value just filled in, so
    # a field that holds "{phone}" stays exactly that text.
    pieces, cursor = [], 0
    for found in _EXPRESSION.finditer(value):
        pieces.append(_LONE_BRACE_NAME.sub(old_style, value[cursor : found.start()]))
        pieces.append(expression(found))
        cursor = found.end()
    pieces.append(_LONE_BRACE_NAME.sub(old_style, value[cursor:]))
    return ''.join(pieces)[:VALUE_MAX]


def render_tree(value: Any, ctx: dict, depth: int = 0) -> Any:
    """render_value over a JSON template made of objects and lists.

    The template is already parsed JSON before any value is filled in, so event text can only ever be a
    value: it cannot add a key or close a string.
    """
    if depth > DEPTH_TEMPLATE_MAX:
        raise TemplateError('the arguments are nested too deep')
    if isinstance(value, list):
        return [render_tree(item, ctx, depth + 1) for item in value]
    if isinstance(value, dict):
        return {key: render_tree(item, ctx, depth + 1) for key, item in value.items()}
    return render_value(value, ctx)


# ---- mapping ------------------------------------------------------------------------------------


def _source_value(spec: dict, doc: Any, fields: dict) -> Any:
    if 'template' in spec:
        return render_template(spec['template'], fields)
    if 'path' in spec:
        return get_path(doc, spec['path'])
    return spec.get('value')


def _typed(v: Any, kind: str) -> Any:
    """Bring a transformed value to the declared type where a safe conversion exists."""
    if kind in ('number', 'integer') and isinstance(v, str):
        number = _as_decimal(v)
        if number is not None:
            v = number
    if kind == 'integer' and isinstance(v, Decimal) and v == v.to_integral_value():
        v = int(v)
    if kind == 'string' and not isinstance(v, (dict, list)):
        v = _as_text(v)
    return v


def _map_fields(mapping: dict, doc: Any, trace: list, reveal: bool) -> tuple:
    """(fields, errors) for the mapping, appending one trace step per field."""
    fields: dict = {}
    errors: list = []
    for name, spec in mapping.items():
        value = _source_value(spec, doc, fields)
        origin = 'ok'
        if value is _MISSING:
            origin = 'missing'
            if 'default' in spec:
                value, origin = spec['default'], 'default'
        required = spec.get('required')
        if value is not _MISSING:
            for transform in spec.get('transform') or []:
                value = _apply_transform(value, transform)
            if isinstance(value, str) and len(value) > VALUE_MAX:
                value = value[:VALUE_MAX]
            kind = spec.get('type', 'any')
            if kind != 'any' and value is not None:
                value = _typed(value, kind)
                if not _matches_type(value, kind):
                    errors.append(f'{name}: expected {kind}, got {type_of(value)}')
                    origin = 'type_error'
        if value is _MISSING or (value is None and required):
            if required:
                errors.append(f'{name}: required field missing')
            value = None
        if isinstance(value, list) and any(item is _MISSING for item in value):
            value = [item for item in value if item is not _MISSING]
        safe = _plain(value)
        if (
            isinstance(safe, (dict, list))
            and len(json.dumps(safe, ensure_ascii=False)) > FIELD_JSON_MAX
        ):
            errors.append(
                f'{name}: value larger than {FIELD_JSON_MAX} characters (map a smaller part)'
            )
            origin = 'too_large'
            safe = None
        fields[name] = safe
        step = {'field': name, 'source': origin, 'type': type_of(safe)}
        if reveal:
            step['value'] = _preview(safe)
        trace.append(step)
    return fields, errors


# ---- business key -------------------------------------------------------------------------------


def _legacy_normalise(v: Any, kind: str) -> Any:
    """The older typed normalisers, so `"A-001 "` and `"a-001"` only merge where the type says so.
    _MISSING means there is no usable value."""
    if kind == 'integer':
        number = _as_decimal(v)
        if number is None or number != number.to_integral_value():
            return _MISSING
        return int(number)
    text = _as_text(v).strip()
    if kind == 'phone':
        digits = ''.join(ch for ch in text if ch.isdigit())
        # +84 912... and 0912... are the same Vietnamese number.
        if digits.startswith('84') and len(digits) >= 11:
            digits = '0' + digits[2:]
        return digits if 6 <= len(digits) <= 15 else _MISSING
    if kind == 'email':
        text = text.lower()
        return text if '@' in text and len(text) <= 254 else _MISSING
    return text or _MISSING


def _typed_part(v: Any) -> list:
    """[type, text] of one key part: the TYPED form that gets hashed (spec 6.2: `1+23` and `12+3`, or `1`
    and `"1"`, are different keys)."""
    if isinstance(v, bool):
        return ['boolean', 'true' if v else 'false']
    if isinstance(v, int):
        # 1 and 1.0 make one key, just as `eq` calls them equal.
        return ['number', str(v)]
    if not isinstance(v, (Decimal, float)):
        # One key whenever `eq` calls the texts equal.
        return ['string', unicodedata.normalize('NFC', str(v))]
    number = _as_decimal(v)
    if number is None:
        return ['number', str(v)]
    if number == number.to_integral_value():
        return ['number', str(int(number))]
    return ['number', format(number.normalize(), 'f')]


def business_key(spec: dict, doc: Any, fields: dict) -> tuple:
    """(key, why).

    key is {"shared": namespace or "", "policy": n, "hash": sha256 hex, "ttl_s": n, "parts": [...]} or
    None; why is '' or a reason code (missing_key_field, key_not_scalar). The values themselves are not
    returned, only `parts` (types and paths), so nothing but the hash is ever stored.
    """
    typed_parts, shape = [], []
    for part in spec['parts']:
        if 'field' in part:
            value = fields.get(part['field'], _MISSING)
        else:
            value = get_path(doc, part['path'])
        if value is _MISSING or value is None:
            return None, 'missing_key_field'
        if isinstance(value, (dict, list)):
            return None, 'key_not_scalar'
        if part.get('normalize'):
            value = _legacy_normalise(value, part['normalize'])
            if value is _MISSING:
                return None, 'missing_key_field'
        typed = _typed_part(value)
        typed_parts.append(typed)
        shape.append({'part': part.get('path') or part.get('field'), 'type': typed[0]})
    version = int(spec.get('policy_version') or 1)
    header = [spec.get('entity') or '', version]
    serialised = json.dumps([header, typed_parts], ensure_ascii=False, separators=(',', ':'))
    key = {
        'shared': spec.get('namespace') or '',
        'policy': version,
        'hash': hashlib.sha256(serialised.encode('utf-8')).hexdigest(),
        'ttl_s': int(spec['ttl_s']),
        'parts': shape,
    }
    return key, ''


# ---- the whole pipeline -------------------------------------------------------------------------

_UNREADABLE_BODY = {
    'too_deep': f'payload_too_deep (nested deeper than {DEPTH_PAYLOAD_MAX})',
    'bad_json': 'invalid_json',
    'bad_utf8': 'invalid_utf8',
    'bad_number': 'number_out_of_range',
    'unsupported': 'unsupported_content_type',
}


def _settle(result: dict, decision: str, reason: str, reasons: list) -> dict:
    result.update(decision=decision, reason=reason, reasons=reasons)
    return result


def _schema_problems(schema: dict, doc: Any, trace: dict) -> list:
    steps, problems = [], []
    for path, spec in schema['fields'].items():
        value = get_path(doc, path)
        if value is _MISSING:
            passed = not spec['required']
            why = 'absent' if passed else 'missing'
        else:
            passed = _matches_type(value, spec['type'])
            why = 'ok' if passed else f'expected {spec["type"]}, got {type_of(value)}'
        steps.append({'path': path, 'pass': passed, 'why': why})
        if not passed:
            problems.append(f'{path}: {why}')
    trace['schema'] = steps
    return problems


def evaluate(
    rules: dict, body: bytes, content_type: str, extra: Optional[dict] = None, reveal: bool = False
) -> dict:
    """parse, then schema, filter, mapping and the dedup key. Pure and deterministic.

    The result holds:
      decision      "run", "invalid" or "filtered"
      reason        a reason code (missing_field, status_mismatch...) or the schema or mapping problem
      reasons       the code of every failing condition
      fields        the mapped fields (JSON-safe), {} when there is no mapping
      business_key  None or {"shared", "policy", "hash", "ttl_s", "parts"}
      correlation   the value at rules.correlation (an order id to search the log by), else ""
      trace         {"parse": kind, "schema": [...], "filter": [...], "mapping": [...], "business_key": {...}}
    `reveal` (simulation only) adds the values seen to the trace; the stored trace never holds them.
    """
    rules = rules or {}
    doc, kind = parse_payload(body, content_type)
    if extra and isinstance(doc, dict):
        # For example `_event` from the provider adapter (M4); the payload itself cannot set it.
        doc = dict(doc, **extra)
    trace: dict = {'parse': kind}
    result = {
        'decision': 'run',
        'reason': '',
        'reasons': [],
        'fields': {},
        'business_key': None,
        'correlation': '',
        'trace': trace,
    }
    unreadable = _UNREADABLE_BODY.get(kind) if rules else None
    if unreadable:
        return _settle(result, 'invalid', unreadable, [unreadable.split(' ')[0]])
    if rules.get('schema'):
        problems = _schema_problems(rules['schema'], doc, trace)
        if problems:
            reason = 'schema: ' + '; '.join(problems[:5])
            return _settle(result, 'invalid', reason, ['schema_mismatch'])
    if rules.get('filter'):
        steps, faults = [], []
        matched = _walk_condition(rules['filter'], doc, steps, faults, reveal) is True
        trace['filter'] = steps
        if faults:
            # A rule that cannot apply to this payload (an array where one value was expected) is
            # neither a match nor a miss: the event is quarantined with the reason (spec section 5).
            reason = 'filter: ' + '; '.join(faults[:3])
            return _settle(result, 'invalid', reason, ['quantifier_required'])
        if not matched:
            codes = [s['code'] for s in steps if not s['pass'] and s.get('code')]
            distinct = list(dict.fromkeys(codes))[:10] or ['filter_mismatch']
            return _settle(result, 'filtered', codes[0] if codes else 'filter_mismatch', distinct)
    if rules.get('mapping'):
        steps = []
        fields, problems = _map_fields(rules['mapping'], doc, steps, reveal)
        trace['mapping'] = steps
        result['fields'] = fields
        if not problems and len(json.dumps(fields, ensure_ascii=False)) > FIELDS_JSON_MAX:
            problems.append(f'mapped fields larger than {FIELDS_JSON_MAX} characters together')
            result['fields'] = {}
        if problems:
            reason = 'mapping: ' + '; '.join(problems[:5])
            return _settle(result, 'invalid', reason, ['mapping_error'])
    if rules.get('correlation'):
        found = get_path(doc, rules['correlation'])
        if found is not _MISSING and found is not None and not isinstance(found, (dict, list)):
            result['correlation'] = _as_text(found)[:CORRELATION_MAX]
    dedup = rules.get('dedup')
    if not dedup:
        return result
    key, why = business_key(dedup, doc, result['fields'])
    if key is None:
        trace['business_key'] = {'value': None, 'missing': dedup['missing'], 'code': why}
        if dedup['missing'] == 'quarantine':
            return _settle(result, 'invalid', why, [why])
        return result
    result['business_key'] = key
    shown = {
        'policy': key['policy'],
        'hash': key['hash'][:16],
        'ttl_s': key['ttl_s'],
        'parts': key['parts'],
        'shared': key['shared'],
    }
    if reveal:
        shown['values'] = [_preview(fields_get(doc, result['fields'], p)) for p in dedup['parts']]
    trace['business_key'] = shown
    return result


def fields_get(doc: Any, fields: dict, part: dict) -> Any:
    if 'field' in part:
        return fields.get(part['field'])
    return get_path(doc, part['path'])


def fields_text(fields: dict) -> str:
    """One `name: value` line per mapped field, for the run's prompt (it stays inside the DATA block)."""
    rows = []
    for name, value in (fields or {}).items():
        shown = (
            json.dumps(value, ensure_ascii=False)
            if isinstance(value, (dict, list))
            else _as_text(value)
        )
        rows.append(f'{name}: {shown[:VALUE_MAX]}')
    return '\n'.join(rows)
