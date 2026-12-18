"""Deliveries of an accepted webhook event: where Naota sends it once the rules let it through.

Spec references below (section numbers) point at the webhook platform spec, milestone M3.

A hook can carry a list of `actions`. Each entry becomes its own delivery of the same event, and
the deliveries succeed or fail independently of one another. Example:

    [{"id": "erp", "kind": "http", "url": "https://erp.example.com/in", "body": "fields",
      "headers": {"Authorization": "Bearer ..."}, "retry_safety": "idempotent"},
     {"id": "log", "kind": "apps_script", "body": "raw", "delivery_ref": "query",
      "url": "https://script.google.com/macros/s/<deployment>/exec"},
     {"id": "notify", "kind": "plugin", "plugin": "<slug>", "handler": "<function>",
      "depends_on": ["log"], "when": {"path": "total", "op": "gt", "value": 0}},
     {"id": "order", "kind": "tool", "tool": "<hub tool name>", "approve": true,
      "args": {"customer": "{{fields.name}}"}},
     {"id": "think", "kind": "ai"}]

`ai` stands for the hook's own task or workflow and is the only kind that ever reaches a model. A
hook with no `actions` behaves as if it had exactly `{"id": "main", "kind": "ai"}`. The spec's own
field names are accepted as aliases: `type` (with `http_forward`, plus `redirect_profile:
google_apps_script` for Apps Script), `body_mode` and `retry_safety`.

Delivery id: `dlv_<hash>`, fixed for one (event, action, generation), so every retry repeats it.
It travels as the `Idempotency-Key` and `X-Naota-Delivery` headers next to `X-Naota-Event-Id`, and
inside the JSON body. An Apps Script doPost(e) cannot see request headers, so for that receiver the
owner may pick `delivery_ref: query` and the ids ride in the query string instead. There is no
exactly-once promise: Naota writes down what it learned and never fires a blind second copy.

What a runner reports (`Outcome.status`):
    completed  the receiver says the work is done (any 2xx, an ok Apps Script receipt, a plugin
               answering "completed")
    accepted   taken now, finished later by the receiver (HTTP 202, or a plugin answering
               "accepted" with its own job id); the plugin schedules its own follow-up
    retry      definitely not done: nothing left the machine (DNS or connect failure), the
               receiver said so (429), or the owner marked the receiver as safe to repeat and the
               answer was unclear
    unknown    might have been done (timeout after sending, 5xx, dropped connection, hung plugin)
    blocked    a configuration problem rather than an event problem (401/403, a missing key, a
               plugin turned off); it waits for the owner and is never retried in a loop
    failed     definitely refused for this particular event (other 4xx, bad receipt, refused
               address, schema mismatch); the spec calls this `dead`

Guard rails:
  - headers of the incoming request (cookies, tokens) are never passed on, only the action's own;
  - the target name is resolved and checked, and the socket then connects to that very address,
    so a second DNS answer cannot swap in a private host; loopback, private, link-local, CGNAT,
    multicast and reserved ranges are refused unless the action sets `allow_private`;
  - redirects are never followed, except the single Apps Script GET to Google's echo host, whose
    address goes through the same check;
  - http, apps_script and plugin handlers declaring `min_mode: full` only run on a `full` hook;
  - no model is called from this module; with `NAOTA_WH_NO_NETWORK=1` the default transport
    refuses every request (used by tests).
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import inspect
import ipaddress
import json
import os
import re
import socket
import threading
from typing import Any, Callable, Optional
from urllib.parse import urlencode, urlsplit, urlunsplit

import ip_safety

ACTIONS_MAX = 10  # spec 8.5
KINDS = ('http', 'apps_script', 'plugin', 'tool', 'ai')
# Longer than the MCP transport's own 120 s limit, so that one fires first and reads as unknown.
TOOL_TIMEOUT_S = 150.0
ARGS_MAX = 30
ARGS_JSON_MAX = 8000  # size limit for the serialised argument template of a tool action
OUTSIDE = ('http', 'apps_script')  # kinds that push data off the server, so the hook must be full
MAX_BRANCH_TRIES = 4  # spec 7: total calls per delivery, counting the first one
TIMEOUT_DEFAULT_S = 15.0
TIMEOUT_MAX_S = 60.0
PLUGIN_TIMEOUT_S = 60.0
RESPONSE_KEEP = 600
HEADERS_MAX = 10
RETRY_SAFETY = ('manual_on_ambiguous', 'idempotent', 'at_least_once')
STATES = ('completed', 'accepted', 'retry', 'unknown', 'failed', 'blocked', 'waiting')
APPS_SCRIPT_HOSTS = ('script.google.com',)
APPS_SCRIPT_ECHO_HOSTS = ('script.googleusercontent.com',)

# Plugin answer -> delivery state.
PLUGIN_RESULTS = {
    'completed': 'completed',
    'accepted': 'accepted',
    'retryable_error': 'retry',
    'permanent_error': 'failed',
    'unknown': 'unknown',
    'waiting_approval': 'waiting',
}

MASKED = '••••'  # what the dashboard shows (and sends back) in place of a header value
USER_AGENT = 'Naota-Webhook/1'
RESPONSE_READ_MAX = 64 * 1024

_ACTION_ID = re.compile(r'^[a-z0-9][a-z0-9_-]{0,31}$')
_HEADER_NAME = re.compile(r'^[A-Za-z0-9-]{1,64}$')
_PLUGIN_SLUG = re.compile(r'^[a-z0-9][a-z0-9._-]{0,63}$')
_HANDLER_NAME = re.compile(r'^[a-z][a-z0-9_]{0,63}$')
_TOOL_NAME = re.compile(r'^[A-Za-z][A-Za-z0-9_.-]{0,127}$')
_ARG_NAME = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')
_APPS_SCRIPT_PATH = re.compile(r'^/macros/(?:u/\d+/)?s/[A-Za-z0-9_-]{10,}/exec$')
# Headers Naota sets itself or that would break the request if an owner overrode them.
_RESERVED_HEADERS = frozenset(
    {
        'host',
        'content-length',
        'cookie',
        'transfer-encoding',
        'connection',
        'idempotency-key',
        'x-naota-delivery',
        'x-naota-event-id',
    }
)
_HUB_META_TOOLS = ('naota_run_tool', 'naota_search_tools')


class ActionError(ValueError):
    """Raised when the configured action list is invalid; the message is shown on save."""


class Outcome:
    """Result of one delivery attempt.

    Hand-written with __slots__ instead of a dataclass because one is created for every attempt.
    """

    __slots__ = ('status', 'detail', 'receipt', 'retry_after', 'http_status', 'maybe_acted')

    def __init__(
        self,
        status: str,
        detail: str = '',
        receipt: Optional[dict] = None,
        retry_after: float = 0.0,
        http_status: int = 0,
        maybe_acted: Optional[bool] = None,
    ):
        self.status = status  # a value from STATES
        self.detail = detail  # one short line for the owner
        self.receipt = {} if receipt is None else receipt
        self.retry_after = retry_after
        self.http_status = http_status
        self.maybe_acted = maybe_acted

    def _fields(self) -> list:
        return [(name, getattr(self, name)) for name in self.__slots__]

    def __eq__(self, other):
        if not isinstance(other, Outcome):
            return False
        return self._fields() == other._fields()

    def __repr__(self):
        shown = ', '.join(f'{name}={value!r}' for name, value in self._fields())
        return f'Outcome({shown})'


def delivery_id(event_id: str, action_id: str, generation: int = 1) -> str:
    """Id shared by every attempt of one delivery.

    Replaying an event under a newer configuration bumps the generation, which yields a fresh id
    (spec 7). Generation 1 adds no suffix so ids from before generations existed stay valid.
    """
    gen = int(generation or 1)
    seed = f'{event_id}:{action_id}'
    if gen > 1:
        seed += f':g{gen}'
    return 'dlv_' + hashlib.sha256(seed.encode()).hexdigest()[:24]


def retry_safe(action: dict) -> bool:
    """True when an unclear result (timeout after sending, 5xx, lost lease) may be sent again.

    That is only the case if the owner declared that the receiver drops a repeated delivery id
    (`idempotent`) or tolerates duplicates (`at_least_once`); `retry: safe` is the older spelling.
    """
    if action.get('retry') == 'safe':
        return True
    return action.get('retry_safety') in ('idempotent', 'at_least_once')


# --------------------------------------------------------------------------------- validation


def _alias(raw: dict) -> dict:
    """Translate the spec's field names (section 9) into the ones used here."""
    action = dict(raw)
    spec_type = action.pop('type', None)
    if spec_type and 'kind' not in action:
        if spec_type == 'http_forward':
            host = urlsplit(str(action.get('url') or '')).hostname
            goes_to_script = (
                action.get('redirect_profile') == 'google_apps_script' or host in APPS_SCRIPT_HOSTS
            )
            action['kind'] = 'apps_script' if goes_to_script else 'http'
        else:
            action['kind'] = spec_type
    if 'body' not in action and 'body_mode' in action:
        action['body'] = action.pop('body_mode')
    profile = action.pop('redirect_profile', None)
    if profile not in (None, '', 'none', 'google_apps_script'):
        raise ActionError(
            f'action {action.get("id")}: redirect_profile is google_apps_script or none'
        )
    return action


def _clean_headers(aid: str, given: Any) -> dict:
    """The action's own headers: a plain ASCII value, a sealed `{"$secret": name}`, or the mask."""
    if not isinstance(given, dict) or len(given) > HEADERS_MAX:
        raise ActionError(f'action {aid}: headers must be an object of at most {HEADERS_MAX}')
    kept = {}
    for name, value in given.items():
        name_text = str(name)
        if not _HEADER_NAME.match(name_text) or name_text.lower() in _RESERVED_HEADERS:
            raise ActionError(f'action {aid}: header {name!r} is not allowed')
        sealed = (
            isinstance(value, dict)
            and set(value) == {'$secret'}
            and isinstance(value['$secret'], str)
        )
        if sealed:
            kept[name_text] = {'$secret': value['$secret']}
        elif value == MASKED:
            kept[name_text] = value
        else:
            plain = (
                isinstance(value, str)
                and len(value) <= 2000
                and value == value.strip()
                and all(32 <= ord(ch) < 127 for ch in value)
            )
            if not plain:
                raise ActionError(
                    f'action {aid}: header {name} must be one line of plain ASCII text'
                )
            kept[name_text] = value
    return kept


def _outside_fields(aid: str, kind: str, src: dict, declared_safety: Optional[str]) -> dict:
    """Fields of an http or apps_script action, in the order they are stored."""
    url = str(src.get('url') or '').strip()
    parts = urlsplit(url)
    plain_http_ok = parts.scheme == 'http' and src.get('allow_private') is True
    if parts.scheme != 'https' and not plain_http_ok:
        raise ActionError(f'action {aid}: the address must start with https://')
    if parts.username or parts.password or not parts.hostname:
        raise ActionError(f'action {aid}: bad address')
    if kind == 'apps_script':
        if parts.hostname not in APPS_SCRIPT_HOSTS or not _APPS_SCRIPT_PATH.match(parts.path):
            raise ActionError(
                f'action {aid}: an Apps Script web app address ends in /exec '
                '(https://script.google.com/macros/s/.../exec)'
            )
    fields: dict = {'url': url}
    body = src.get('body', 'fields')
    if body not in ('fields', 'raw', 'event'):
        raise ActionError(f'action {aid}: body is fields, raw or event')
    fields['body'] = body
    fields['headers'] = _clean_headers(aid, src.get('headers') or {})
    default_timeout = 30.0 if kind == 'apps_script' else TIMEOUT_DEFAULT_S
    try:
        seconds = float(src.get('timeout_s') or default_timeout)
    except (TypeError, ValueError):
        raise ActionError(f'action {aid}: timeout_s must be a number')
    fields['timeout_s'] = max(1.0, min(seconds, TIMEOUT_MAX_S))
    legacy_retry = str(src.get('retry') or 'never')
    if legacy_retry not in ('never', 'safe'):
        raise ActionError(f'action {aid}: retry is never or safe')
    if declared_safety:
        safety = declared_safety
    elif legacy_retry == 'safe':
        safety = 'idempotent'
    else:
        safety = 'manual_on_ambiguous'
    fields['retry_safety'] = safety
    fields['retry'] = 'never' if safety == 'manual_on_ambiguous' else 'safe'
    fields['allow_private'] = src.get('allow_private') is True
    ref = str(src.get('delivery_ref') or 'header')
    if ref not in ('header', 'query'):
        raise ActionError(f'action {aid}: delivery_ref is header or query')
    fields['delivery_ref'] = ref
    return fields


def _plugin_fields(aid: str, src: dict) -> dict:
    slug = str(src.get('plugin') or '')
    handler = str(src.get('handler') or '')
    if not (_PLUGIN_SLUG.match(slug) and _HANDLER_NAME.match(handler)):
        raise ActionError(f'action {aid}: needs `plugin` (slug) and `handler` (name)')
    return {'plugin': slug, 'handler': handler, 'allow_ai': src.get('allow_ai') is True}


def _tool_fields(aid: str, src: dict, declared_safety: Optional[str]) -> dict:
    tool = str(src.get('tool') or '')
    if not _TOOL_NAME.match(tool):
        raise ActionError(f"action {aid}: needs `tool` (the tool's name as the hub lists it)")
    if tool in _HUB_META_TOOLS:
        raise ActionError(f'action {aid}: name the tool itself, not {tool}')
    args = src.get('args') or {}
    if not isinstance(args, dict) or len(args) > ARGS_MAX:
        raise ActionError(f'action {aid}: args must be an object of at most {ARGS_MAX}')
    for arg_name, arg_value in args.items():
        if not _ARG_NAME.match(str(arg_name)):
            raise ActionError(f'action {aid}: argument name {arg_name!r}')
        _check_arg(arg_value, f'action {aid}: argument {arg_name}')
    if len(json.dumps(args, ensure_ascii=False, default=str)) > ARGS_JSON_MAX:
        raise ActionError(f'action {aid}: the arguments are longer than {ARGS_JSON_MAX} characters')
    return {
        'tool': tool,
        'args': dict(args),
        'retry_safety': declared_safety or 'manual_on_ambiguous',
    }


def _dependencies(aid: str, given: Any) -> list:
    if not isinstance(given, list) or len(given) > ACTIONS_MAX:
        raise ActionError(f'action {aid}: depends_on is a list of action ids')
    result = []
    for entry in given:
        if isinstance(entry, str):
            entry = {'id': entry}
        if not (isinstance(entry, dict) and isinstance(entry.get('id'), str)):
            raise ActionError(f'action {aid}: depends_on items are action ids')
        trigger = str(entry.get('on') or 'succeeded')
        if trigger not in ('succeeded', 'accepted'):
            raise ActionError(f'action {aid}: depends_on `on` is succeeded or accepted')
        result.append({'id': entry['id'].strip().lower(), 'on': trigger})
    return result


def _normalise_one(raw: Any, used_ids: set, rules) -> dict:
    if not isinstance(raw, dict):
        raise ActionError('each action must be an object')
    src = _alias(raw)
    aid = str(src.get('id') or '').strip().lower()
    if not _ACTION_ID.match(aid):
        raise ActionError(f'action id {aid!r}: lowercase letters, digits, - and _ (max 32)')
    if aid in used_ids:
        raise ActionError(f'action id {aid} used twice')
    used_ids.add(aid)
    kind = str(src.get('kind') or '')
    if kind not in KINDS:
        raise ActionError(f'action {aid}: kind is one of {", ".join(KINDS)}')
    declared_safety = src.get('retry_safety')
    if declared_safety is not None and declared_safety not in RETRY_SAFETY:
        raise ActionError(f'action {aid}: retry_safety is one of {", ".join(RETRY_SAFETY)}')

    action: dict = {'id': aid, 'kind': kind}
    if kind in OUTSIDE:
        action.update(_outside_fields(aid, kind, src, declared_safety))
    elif kind == 'plugin':
        action.update(_plugin_fields(aid, src))
    elif kind == 'tool':
        action.update(_tool_fields(aid, src, declared_safety))

    # Tool actions wait for the owner's approval unless the action says otherwise.
    if kind == 'tool' or 'approve' in src:
        action['approve'] = bool(src.get('approve', kind == 'tool'))
    if src.get('when') not in (None, {}, ''):
        try:
            action['when'] = rules.validate_condition(src['when'])
        except rules.RuleError as e:
            raise ActionError(f'action {aid}: when: {e}')
    needs = _dependencies(aid, src.get('depends_on') or [])
    if needs:
        action['depends_on'] = needs
    return action


def validate(actions: Any) -> list:
    """Return the normalised action list or raise ActionError.

    None, '' and [] all mean "no actions": the hook's own task or workflow handles the event.
    """
    import webhook_rules

    if actions in (None, '', []):
        return []
    if isinstance(actions, str):
        try:
            actions = json.loads(actions)
        except ValueError as e:
            raise ActionError(f'actions are not valid JSON: {e}')
    if not isinstance(actions, list):
        raise ActionError('actions must be a list')
    if len(actions) > ACTIONS_MAX:
        raise ActionError(f'at most {ACTIONS_MAX} actions')

    used_ids: set = set()
    normalised = [_normalise_one(raw, used_ids, webhook_rules) for raw in actions]

    if len([a for a in normalised if a['kind'] == 'ai']) > 1:
        raise ActionError("at most one ai action (the hook's own task or workflow)")
    for action in normalised:
        for need in action.get('depends_on') or []:
            if need['id'] == action['id'] or need['id'] not in used_ids:
                raise ActionError(
                    f'action {action["id"]}: depends_on names {need["id"]!r}, '
                    'which is not another action'
                )
    _acyclic(normalised)
    return normalised


def _check_arg(v: Any, where: str, depth: int = 0) -> None:
    """Validate one argument value of a tool action.

    Allowed: text (its templates are checked), numbers, booleans, null, and JSON objects or lists
    built from those, nested no deeper than the template engine supports.
    """
    import webhook_rules

    if depth > webhook_rules.DEPTH_TEMPLATE_MAX:
        raise ActionError(f'{where}: nested too deep')
    if isinstance(v, str):
        if len(v) > 2000:
            raise ActionError(f'{where}: text longer than 2000 characters')
        try:
            webhook_rules.validate_template(v, where)
        except webhook_rules.RuleError as e:
            raise ActionError(str(e))
        return
    if isinstance(v, list):
        for item in v:
            _check_arg(item, where, depth + 1)
        return
    if isinstance(v, dict):
        for key, item in v.items():
            if not (isinstance(key, str) and 0 < len(key) <= 64):
                raise ActionError(f'{where}: key {key!r}')
            _check_arg(item, where, depth + 1)
        return
    if v is None or isinstance(v, (bool, int, float)):
        return
    raise ActionError(f'{where}: must be text, a number, true/false or JSON')


def own_tool(tool: Any, args: Any) -> tuple:
    """Check a hook whose target is "tool" (its job is one direct tool call, no model).

    Returns (tool, args) validated exactly like a tool action, or raises ActionError.
    """
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip() else {}
        except ValueError as e:
            raise ActionError(f'the arguments are not valid JSON: {e}')
    if not isinstance(args, dict) and args not in (None, '', {}):
        raise ActionError('the arguments must be a JSON object')
    checked = validate([{'id': 'main', 'kind': 'tool', 'tool': tool, 'args': args or {}}])[0]
    return checked['tool'], checked['args']


def _acyclic(actions: list) -> None:
    """Refuse a depends_on graph with a cycle, naming the loop it found."""
    edges = {a['id']: [need['id'] for need in a.get('depends_on') or []] for a in actions}
    on_stack: set = set()
    finished: set = set()

    def walk(node: str, trail: list) -> None:
        if node in finished:
            return
        if node in on_stack:
            raise ActionError('depends_on makes a loop: ' + ' -> '.join(trail + [node]))
        on_stack.add(node)
        for nxt in edges.get(node, []):
            walk(nxt, trail + [node])
        on_stack.discard(node)
        finished.add(node)

    for start in edges:
        walk(start, [])


def effective(actions: Optional[list], cfg: Optional[dict] = None) -> list:
    """Deliveries a hook (or a stored revision `cfg`) really runs.

    The `ai` entry stands for the hook's own job. When the hook's target is "tool", that entry is
    swapped for a direct tool call: no model, no approval pause, nothing taken from the AI budget.
    """
    planned = list(actions) if actions else [{'id': 'main', 'kind': 'ai'}]
    if not (cfg and cfg.get('target') == 'tool' and cfg.get('tool')):
        return planned
    direct = {
        'kind': 'tool',
        'tool': cfg['tool'],
        'args': cfg.get('tool_args') or {},
        'approve': False,
        'retry_safety': 'manual_on_ambiguous',
    }
    result = []
    for action in planned:
        if action.get('kind') != 'ai':
            result.append(action)
            continue
        carried = {k: action[k] for k in ('id', 'when', 'depends_on') if k in action}
        result.append({**direct, **carried})
    return result


def view(actions: Optional[list]) -> list:
    """Copy for the dashboard with header values masked (they are usually API keys)."""
    shown = []
    for action in actions or []:
        copy = dict(action)
        if copy.get('headers'):
            copy['headers'] = dict.fromkeys(copy['headers'], MASKED)
        shown.append(copy)
    return shown


def sealed_names(actions: Optional[list]) -> list:
    """Names of the stored secrets the actions' headers point at."""
    names = []
    for action in actions or []:
        for value in (action.get('headers') or {}).values():
            if isinstance(value, dict) and '$secret' in value:
                names.append(value['$secret'])
    return names


_TARGET_FIELDS = ('kind', 'url', 'allow_private', 'plugin', 'handler', 'tool')


def same_target(a: Optional[dict], b: Optional[dict]) -> bool:
    """Whether two versions of an action deliver to the same place.

    A stored secret is only carried over to an edited action that still points where it did.
    """
    if not (a and b):
        return False
    return all(a.get(field) == b.get(field) for field in _TARGET_FIELDS)


def target_key(action: dict) -> str:
    """Circuit breaker key (spec 11): one per receiver and credential, shared across hooks.

    Two hooks posting to the same receiver with the same key trip the same breaker; a different
    credential to the same URL counts as another target.
    """
    credentials = []
    for value in (action.get('headers') or {}).values():
        if isinstance(value, dict):
            credentials.append(value['$secret'])
        else:
            credentials.append(hashlib.sha256(str(value).encode()).hexdigest()[:8])
    identity = {
        'kind': action.get('kind'),
        'url': action.get('url'),
        'plugin': action.get('plugin'),
        'handler': action.get('handler'),
        'tool': action.get('tool'),
        'cred': sorted(credentials),
    }
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return 't:' + digest[:20]


def merge_secrets(new: list, old: list) -> list:
    """Restore stored header values that the dashboard sent back masked.

    A stored value is kept only if the edited action still has the same target; otherwise the
    owner must type the header again. `new` is updated in place and returned.
    """
    previous = {a['id']: a for a in old or []}
    for action in new:
        before = previous.get(action['id'])
        stored = (before.get('headers') or {}) if before else {}
        for name, value in list((action.get('headers') or {}).items()):
            sealed = isinstance(value, dict)
            if sealed and (not before or stored.get(name) != value):
                raise ActionError(
                    f'action {action["id"]}: header {name} cannot be a secret reference; '
                    'enter its value'
                )
            if not (sealed or value == MASKED):
                continue
            if not before or name not in stored:
                raise ActionError(f'action {action["id"]}: enter header {name} again')
            if not same_target(action, before):
                raise ActionError(
                    f'action {action["id"]}: its address changed, so enter header {name} again'
                )
            action['headers'][name] = before['headers'][name]
    return new


_HOOK_LEVEL = {'suggest': 0, 'auto': 1, 'full': 2}
_PLUGIN_NEED = {'readonly': 0, 'safe': 1, 'full': 2}


def level_ok(action: dict, level: str, plugin_min: str = 'readonly') -> str:
    """Empty string when the hook's permission level allows the action, else the reason."""
    have = _HOOK_LEVEL.get(level, 0)
    kind = action['kind']
    if kind in OUTSIDE:
        return '' if have >= 2 else 'needs the webhook at level full (it sends data outside)'
    if kind == 'plugin' and have < _PLUGIN_NEED.get(plugin_min, 2):
        return f'needs the webhook at a higher level (plugin handler min_mode {plugin_min})'
    # Tool actions are gated later by the hub itself, per tool.
    return ''


# ---------------------------------------------------------------------------------- addresses

_CGNAT = ipaddress.ip_network('100.64.0.0/10')
_METADATA = (
    ipaddress.ip_network('169.254.0.0/16'),
    ipaddress.ip_network('fe80::/10'),
    ipaddress.ip_network('fd00:ec2::254/128'),
    ipaddress.ip_network('100.100.100.200/32'),
)


def _not_public(addr) -> bool:
    if addr.is_private or addr.is_loopback or addr.is_link_local:
        return True
    if addr.is_multicast or addr.is_reserved or addr.is_unspecified:
        return True
    return isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT


def _blocked_ip(ip: str) -> bool:
    """True for a non-public address, judged on the address and every IPv4 hidden inside it.

    ip_safety unpacks IPv4-mapped, NAT64, 6to4, Teredo and IPv4-compatible forms. Text that is not
    an address raises ValueError.
    """
    ipaddress.ip_address(ip)
    return any(_not_public(addr) for addr in ip_safety.embedded_ipv4s(ip))


def _always_blocked(ip: str) -> bool:
    """True for link-local and cloud metadata addresses, which allow_private never unlocks.

    Reaching a receiver on the owner's LAN is a fair request; reaching the host's metadata service
    and its credentials never is.
    """
    ipaddress.ip_address(ip)
    for addr in ip_safety.embedded_ipv4s(ip):
        if any(addr.version == net.version and addr in net for net in _METADATA):
            return True
    return False


def _default_resolve(host: str) -> list:
    return [info[4][0] for info in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)]


async def check_address(url: str, allow_private: bool, resolve: Optional[Callable] = None) -> str:
    """Empty string when the URL's host may be called, else the reason.

    Every address the name resolves to has to pass, not only the first one.
    """
    name = urlsplit(url).hostname or ''
    try:
        found = await asyncio.to_thread(resolve or _default_resolve, name)
    except Exception as e:
        return f'name did not resolve: {type(e).__name__}'
    if not found:
        return 'name did not resolve'
    for ip in found:
        try:
            if _always_blocked(ip):
                return 'address is link-local or a cloud metadata service (never called)'
            if _blocked_ip(ip) and not allow_private:
                return 'address is private or local (set allow_private to call it)'
        except ValueError:
            return 'bad address'
    return ''


class AddressRefused(Exception):
    """The pinned backend found no acceptable address to connect to."""


def _refused(why: str) -> Outcome:
    """Map a check_address refusal to an outcome.

    An unresolved name is usually a passing DNS problem and nothing was sent, so it is retried.
    Private, local or malformed addresses stay refused.
    """
    if not why.startswith('name did not resolve'):
        return Outcome('failed', why, maybe_acted=False)
    return Outcome('retry', f'not sent: {why}', maybe_acted=False)


def _pinned_backend(allow_private: bool, resolve: Optional[Callable]):
    """httpcore backend that resolves and checks the name itself, then dials the checked address.

    TLS still validates the certificate against the host name because httpcore passes it as SNI.
    This defeats DNS rebinding: a name cannot answer a public address to the check and a private
    one to the connection.
    """
    import httpcore
    from httpcore._backends.auto import AutoBackend

    def acceptable(ip: str) -> bool:
        if _always_blocked(ip):
            return False
        return allow_private or not _blocked_ip(ip)

    class CheckedBackend(httpcore.AsyncNetworkBackend):
        def __init__(self):
            self._real = AutoBackend()

        async def connect_tcp(
            self, host, port, timeout=None, local_address=None, socket_options=None
        ):
            try:
                candidates = await asyncio.to_thread(resolve or _default_resolve, host)
            except Exception as e:
                raise httpcore.ConnectError(f'name did not resolve: {type(e).__name__}')
            chosen = next((ip for ip in candidates if acceptable(ip)), None)
            if chosen is None:
                raise AddressRefused('address is private or local')
            return await self._real.connect_tcp(
                chosen,
                port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )

        async def connect_unix_socket(self, path, timeout=None, socket_options=None):
            raise httpcore.ConnectError('unix sockets are not used')

        async def sleep(self, seconds):
            await self._real.sleep(seconds)

    return CheckedBackend()


# ------------------------------------------------------------------------------------- bodies


def _meta(ctx: dict) -> dict:
    """The `_naota` block: ids a receiver can use to deduplicate and trace the delivery."""
    block = {
        key: ctx[key] for key in ('delivery_id', 'event_id', 'hook_id', 'action_id', 'received_at')
    }
    if ctx.get('source') == 'test':
        block['test'] = True  # lets the receiver tell a dashboard test from a real event
    return block


def build_body(action: dict, ctx: dict) -> tuple:
    """Return (bytes, content_type) of the request body.

    `fields`: mapped fields plus `_naota`. `event`: fields, parsed payload and `_naota`. `raw`: the
    original bytes untouched, with their original content type.
    """
    mode = action.get('body')
    if mode == 'raw':
        content_type = str(ctx.get('content_type') or 'application/octet-stream')
        return bytes(ctx.get('body') or b''), content_type
    if mode == 'event':
        document = {'fields': ctx.get('fields') or {}, 'payload': ctx.get('payload')}
    else:
        document = dict(ctx.get('fields') or {})
    document['_naota'] = _meta(ctx)
    return json.dumps(document, ensure_ascii=False, default=str).encode('utf-8'), 'application/json'


def target_url(action: dict, ctx: dict) -> str:
    """URL that is actually requested.

    With `delivery_ref: query` the delivery and event ids are appended to the query, because an
    Apps Script doPost(e) reads e.parameter and never sees headers. This happens only when the
    owner opted in, as it changes the URL the receiver sees. A test event to Apps Script always
    carries `naota_test=1` there for the same reason.
    """
    is_test = ctx.get('source') == 'test'
    if action.get('delivery_ref') == 'query':
        extra = {'naota_delivery': ctx['delivery_id'], 'naota_event': ctx['event_id']}
        if is_test:
            extra['naota_test'] = '1'
    elif is_test and action.get('kind') == 'apps_script':
        extra = {'naota_test': '1'}
    else:
        return action['url']
    parts = urlsplit(action['url'])
    query = f'{parts.query}&{urlencode(extra)}' if parts.query else urlencode(extra)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def _headers(action: dict, ctx: dict, content_type: str) -> dict:
    """Request headers: the action's own plain values plus Naota's delivery headers.

    Sealed secrets were resolved earlier; anything that is not a string is skipped here.
    """
    sent = {}
    for name, value in (action.get('headers') or {}).items():
        if isinstance(value, str):
            sent[name] = value
    present = {name.lower() for name in sent}
    if 'content-type' not in present:
        sent['Content-Type'] = content_type
    if 'user-agent' not in present:
        sent['User-Agent'] = USER_AGENT
    sent['Idempotency-Key'] = ctx['delivery_id']
    sent['X-Naota-Delivery'] = ctx['delivery_id']
    sent['X-Naota-Event-Id'] = ctx['event_id']
    if ctx.get('source') == 'test':
        sent['X-Naota-Test'] = '1'  # a raw body has no room for `_naota.test`
    return sent


def request_fingerprint(action: dict, ctx: dict) -> str:
    """Hash of the URL and body a delivery sends, stored with each attempt (spec 4.1)."""
    if action['kind'] not in OUTSIDE:
        return ''
    payload_bytes = build_body(action, ctx)[0]
    signed = target_url(action, ctx).encode() + b'\n' + payload_bytes
    return hashlib.sha256(signed).hexdigest()[:32]


def _short(text: str) -> str:
    text = str(text or '')
    if len(text) > RESPONSE_KEEP:
        return text[:RESPONSE_KEEP] + '…'
    return text


def _retry_after_seconds(headers) -> float:
    """Seconds from a Retry-After header (number or HTTP date), clamped to one day; 0 if unusable."""
    value = str(headers.get('retry-after') or '').strip()
    day = 86400.0
    try:
        return max(0.0, min(float(value or 0), day))
    except ValueError:
        pass
    try:
        import time
        from email.utils import parsedate_to_datetime

        return max(0.0, min(parsedate_to_datetime(value).timestamp() - time.time(), day))
    except Exception:
        return 0.0


async def _send(cl, method: str, url: str, **kw):
    """Make one request, reading at most RESPONSE_READ_MAX bytes of the answer.

    Returns (status, headers, text).
    """
    async with cl.stream(method, url, **kw) as resp:
        received = bytearray()
        async for piece in resp.aiter_bytes():
            received += piece
            if len(received) >= RESPONSE_READ_MAX:
                break
        text = bytes(received[:RESPONSE_READ_MAX]).decode('utf-8', 'replace')
        return resp.status_code, resp.headers, text


def _ambiguous(action: dict, detail: str, rc: Optional[dict] = None, code: int = 0) -> Outcome:
    """Outcome for "it may have happened": retried only for a receiver declared safe to repeat."""
    state = 'retry' if retry_safe(action) else 'unknown'
    return Outcome(state, detail, rc or {}, http_status=code, maybe_acted=True)


# ------------------------------------------------------------------------------------ runners


class NoNetwork(Exception):
    """Raised by the transport when NAOTA_WH_NO_NETWORK=1 forbids outgoing requests."""


PLUGIN_THREADS = 4
# Cap per plugin, so a single hung plugin can never occupy every worker thread (spec 11).
PLUGIN_PER_SLUG = 2
_thread_slots = threading.BoundedSemaphore(PLUGIN_THREADS)
_slots_lock = threading.Lock()
_running_per_slug: dict = {}  # plugin slug -> sync calls not yet returned (timed-out ones too)
_running_deliveries: set = set()  # delivery ids with a plugin call still in progress
_executor_holder: dict = {'pool': None}


def _plugin_pool():
    if _executor_holder['pool'] is None:
        from concurrent.futures import ThreadPoolExecutor

        _executor_holder['pool'] = ThreadPoolExecutor(
            max_workers=PLUGIN_THREADS, thread_name_prefix='wh-plugin'
        )
    return _executor_holder['pool']


def _is_sync_plugin(found: Optional[dict]) -> bool:
    return bool(found) and not inspect.iscoroutinefunction(found.get('handler'))


def _try_take_slot(slug: str) -> bool:
    """Claim a worker thread for `slug` if both its own cap and the global pool allow it.

    Caller must hold _slots_lock.
    """
    if _running_per_slug.get(slug, 0) >= PLUGIN_PER_SLUG:
        return False
    if not _thread_slots.acquire(blocking=False):
        return False
    _running_per_slug[slug] = _running_per_slug.get(slug, 0) + 1
    return True


def _give_back_slot(slug: str) -> None:
    with _slots_lock:
        _running_per_slug[slug] = max(0, _running_per_slug.get(slug, 0) - 1)
    _thread_slots.release()


def plugin_busy(did: str) -> bool:
    """True while a call for this delivery is still running.

    A retry must wait: an old call finishing late must never act next to a new attempt (spec 8.2).
    """
    return did in _running_deliveries


def plugin_slot_free(slug: str, found: Optional[dict]) -> bool:
    """Whether a call of this plugin could start now.

    Asked before dispatch, so a full pool just delays the delivery instead of burning an attempt or
    counting as a breaker failure.
    """
    if not _is_sync_plugin(found):
        return True
    with _slots_lock:
        in_use = sum(_running_per_slug.values())
        return _running_per_slug.get(slug, 0) < PLUGIN_PER_SLUG and in_use < PLUGIN_THREADS


def plugin_reserve(slug: str, found: Optional[dict]) -> Optional[bool]:
    """Claim a call slot right before dispatching the delivery.

    Doing the check and the claim together stops two deliveries that both saw a free slot from
    being dispatched, with one then bounced after spending an attempt. Returns None when there is
    nothing to claim (no plugin, or an async handler), True when claimed (pass reserved=True to
    run_plugin, or call plugin_unreserve if the call never starts), False when busy.
    """
    if not _is_sync_plugin(found):
        return None
    with _slots_lock:
        return _try_take_slot(slug)


def plugin_unreserve(slug: str) -> None:
    _give_back_slot(slug)


def _call_release(h, delivery, ctx, did, slug=''):
    """Worker-thread body: run the sync handler, then free its delivery mark and slot."""
    try:
        return h(delivery, ctx)
    finally:
        _running_deliveries.discard(did)
        _give_back_slot(slug)


def default_transport(allow_private: bool = False, resolve: Optional[Callable] = None):
    import httpx

    if os.environ.get('NAOTA_WH_NO_NETWORK') == '1':

        def refuse(request):
            raise NoNetwork(f'network disabled (NAOTA_WH_NO_NETWORK): {request.url.host}')

        return httpx.MockTransport(refuse)
    # Always pin connections. Passing an explicit transport already makes httpx ignore *_PROXY
    # variables, so a proxy never carried these calls and cannot be a reason to skip pinning.
    import httpcore

    transport = httpx.AsyncHTTPTransport(retries=0)
    transport._pool = httpcore.AsyncConnectionPool(
        ssl_context=transport._pool._ssl_context,
        retries=0,
        network_backend=_pinned_backend(allow_private, resolve),
    )
    return transport


def _outcome_of(code: int, text: str, rh, action: dict) -> Outcome:
    """Classify a plain HTTP answer."""
    kept = {'status': code, 'body': _short(text)}
    if code == 202:
        return Outcome('accepted', 'accepted by the receiver', kept, http_status=code)
    if 200 <= code <= 299:
        return Outcome('completed', f'HTTP {code}', kept, http_status=code)
    if code == 429:
        # Rate limited before any processing: safe to try again after Retry-After.
        return Outcome(
            'retry',
            f'HTTP {code}: receiver busy',
            kept,
            _retry_after_seconds(rh),
            http_status=code,
            maybe_acted=False,
        )
    if code in (401, 403):
        detail = f"HTTP {code}: the receiver refused the credential; fix the action's key, then it runs again"
        return Outcome('blocked', detail, kept, http_status=code, maybe_acted=False)
    if 300 <= code <= 399:
        # No redirect is followed after a POST, and none is read as "not done": a 307/308 receiver
        # may already have consumed the body (spec 7). The owner reconciles by hand.
        detail = f'HTTP {code}: redirected after the POST (not followed): it may have been done'
        return Outcome('unknown', detail, kept, http_status=code, maybe_acted=True)
    if code >= 500:
        result = _ambiguous(
            action, f'HTTP {code}: the receiver failed, it may have been done', kept, code
        )
        result.retry_after = _retry_after_seconds(rh)
        return result
    return Outcome('failed', f'HTTP {code}', kept, http_status=code, maybe_acted=False)


def _transport_failure(action: dict, error: Exception, maybe: str) -> Outcome:
    """Classify an httpx error raised while sending (shared by the http and Apps Script runners)."""
    import httpx

    name = type(error).__name__
    if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, NoNetwork)):
        return Outcome('retry', f'not sent: {name}', maybe_acted=False)
    if isinstance(error, httpx.TimeoutException):
        return _ambiguous(action, f'no answer in time ({name}): {maybe}')
    return _ambiguous(action, f'connection dropped ({name}): {maybe}')


async def run_http(action: dict, ctx: dict, transport=None, resolve=None) -> Outcome:
    import httpx

    allow_private = action.get('allow_private', False)
    refusal = await check_address(action['url'], allow_private, resolve)
    if refusal:
        return _refused(refusal)
    body, content_type = build_body(action, ctx)
    try:
        async with httpx.AsyncClient(
            transport=transport or default_transport(allow_private, resolve),
            follow_redirects=False,
            timeout=action.get('timeout_s', TIMEOUT_DEFAULT_S),
        ) as cl:
            code, resp_headers, text = await _send(
                cl,
                'POST',
                target_url(action, ctx),
                content=body,
                headers=_headers(action, ctx, content_type),
            )
    except AddressRefused as e:
        return Outcome('failed', f'{e} (set allow_private to call it)', maybe_acted=False)
    except (httpx.HTTPError, NoNetwork) as e:
        return _transport_failure(action, e, 'it may have been done')
    return _outcome_of(code, text, resp_headers, action)


def _receipt(text: str, did: str, ran: bool = False) -> Outcome:
    """Read an Apps Script answer as a delivery receipt.

    The web app replies with ContentService JSON: `{"ok": true}` (echoing `delivery_id` if it
    stores one) confirms, `{"ok": false, "error": ...}` refuses (a 200 alone proves nothing), and
    anything else, often Google's sign-in page, is not a receipt. `ran` means the answer came via
    the echo hop, so doPost already executed: an unreadable receipt is then `unknown`, never a
    certain failure that would invite a retry and a duplicate order.
    """

    def unreadable(why: str, kept: dict) -> Outcome:
        if not ran:
            return Outcome('failed', why, kept, maybe_acted=None)
        return Outcome(
            'unknown',
            why + ': the script ran, check the sheet before retrying',
            kept,
            maybe_acted=True,
        )

    try:
        parsed = json.loads(text)
    except ValueError:
        hint = ''
        lowered = text.lower()
        if not ran and ('accounts.google.com' in lowered or '<html' in lowered):
            hint = ' (the web app must be deployed with access: Anyone)'
        return unreadable(
            'Apps Script answered without a JSON receipt' + hint, {'body': _short(text)}
        )
    if not isinstance(parsed, dict):
        return unreadable('Apps Script receipt is not an object', {'body': _short(text)})
    small_enough = len(json.dumps(parsed, default=str)) <= RESPONSE_KEEP
    kept = {'receipt': parsed if small_enough else {'ok': parsed.get('ok')}}
    if parsed.get('delivery_id') not in (None, '', did):
        return unreadable('Apps Script receipt names another delivery', kept)
    if parsed.get('ok') is True:
        if parsed.get('duplicate'):
            return Outcome('completed', 'Apps Script had it already (same delivery)', kept)
        return Outcome('completed', 'Apps Script receipt ok', kept)
    if parsed.get('accepted') is True:
        return Outcome('accepted', 'Apps Script accepted it for later', kept)
    reason = str(parsed.get('error') or 'no reason')[:200]
    return Outcome('failed', 'Apps Script refused: ' + reason, kept)


async def _follow_echo(cl, resp, ctx: dict, resolve) -> Outcome:
    """Handle the redirect Google answers after running doPost: fetch the receipt from the echo host.

    Only a single plain GET to script.googleusercontent.com is made, without the action's headers
    or body, and only after that host's address passes the same check.
    """
    import httpx

    location = resp.headers.get('location') or ''
    parts = urlsplit(location)
    host = parts.hostname or ''
    where = {'location': _short(location)}
    if host == 'accounts.google.com' or host.endswith('.accounts.google.com'):
        return Outcome(
            'blocked',
            'Apps Script asked to sign in: the script did not run (deploy the web app with access: Anyone)',
            where,
            maybe_acted=False,
        )
    if parts.scheme != 'https' or host not in APPS_SCRIPT_ECHO_HOSTS:
        return Outcome(
            'unknown',
            'Apps Script redirected somewhere unexpected: the script may have run',
            where,
            maybe_acted=True,
        )
    refusal = await check_address(location, False, resolve)
    if refusal:
        return Outcome(
            'unknown',
            f'the receipt address was refused ({refusal}): the script may have run',
            where,
            maybe_acted=True,
        )
    try:
        echo_code, _, echo_text = await _send(
            cl, 'GET', location, headers={'User-Agent': USER_AGENT}
        )
    except (httpx.HTTPError, AddressRefused) as e:
        return Outcome(
            'unknown',
            f'the script ran but its receipt could not be read ({type(e).__name__})',
            maybe_acted=True,
        )
    if echo_code != 200:
        return Outcome(
            'unknown',
            f'receipt page answered HTTP {echo_code}: the script may have run',
            maybe_acted=True,
        )
    result = _receipt(echo_text, ctx['delivery_id'], ran=True)
    result.http_status = resp.status_code
    return result


async def run_apps_script(action: dict, ctx: dict, transport=None, resolve=None) -> Outcome:
    """POST the delivery to an Apps Script /exec address and read its receipt.

    Google runs the script and then redirects (302) to a one-time echo URL holding the script's
    output; that page is the receipt. The POST itself is never sent twice.
    """
    import httpx

    refusal = await check_address(action['url'], False, resolve)
    if refusal:
        return _refused(refusal)
    body, content_type = build_body(action, ctx)
    try:
        async with httpx.AsyncClient(
            transport=transport or default_transport(False, resolve),
            follow_redirects=False,
            timeout=action.get('timeout_s', 30.0),
        ) as cl:
            resp = await cl.post(
                target_url(action, ctx), content=body, headers=_headers(action, ctx, content_type)
            )
            if resp.status_code in (301, 302, 303, 307, 308):
                return await _follow_echo(cl, resp, ctx, resolve)
    except AddressRefused as e:
        return Outcome('failed', str(e), maybe_acted=False)
    except (httpx.HTTPError, NoNetwork) as e:
        return _transport_failure(action, e, 'the script may have run')
    if resp.status_code != 200:
        return _outcome_of(resp.status_code, resp.text, resp.headers, action)
    result = _receipt(resp.text, ctx['delivery_id'])
    result.http_status = 200
    return result


def envelope(ctx: dict, level: str) -> dict:
    """Input handed to a plugin handler (spec 8.2).

    Carries ids, attempt, source, brain, configuration revision, verified metadata, the parsed
    payload, a hash of the raw body and the business key. The owner's cookie and the sender's
    signing secret are never included.
    """
    packet = dict(_meta(ctx))
    packet['attempt'] = int(ctx.get('attempt') or 1)
    packet['generation'] = int(ctx.get('generation') or 1)
    packet['source'] = ctx.get('source') or 'http'
    packet['brain'] = ctx.get('brain', '')
    packet['revision'] = ctx.get('revision')
    packet['verified'] = ctx.get('verified') or {}
    packet['fields'] = ctx.get('fields') or {}
    packet['payload'] = ctx.get('payload')
    packet['raw_sha256'] = hashlib.sha256(bytes(ctx.get('body') or b'')).hexdigest()
    packet['business_key'] = ctx.get('business_key') or ''
    packet['level'] = level
    return packet


def _schema_problems(schema: dict, packet: dict) -> list:
    import webhook_rules

    problems = []
    for path, rule in (schema.get('fields') or {}).items():
        value = webhook_rules.get_path(packet, path)
        if value is webhook_rules._MISSING:
            if rule.get('required'):
                problems.append(f'{path}: missing')
            continue
        if not webhook_rules._matches_type(value, rule.get('type', 'any')):
            problems.append(
                f'{path}: expected {rule.get("type")}, got {webhook_rules.type_of(value)}'
            )
    return problems


def plugin_precheck(
    action: dict, found: Optional[dict], level: str, ctx: dict
) -> Optional[Outcome]:
    """Decide before dispatch whether the plugin may be called.

    Returns an Outcome that closes the delivery without a call, or None to go ahead.
    """
    if not found:
        return Outcome(
            'blocked',
            f'plugin handler {action["plugin"]}/{action["handler"]} is not installed or is off',
            maybe_acted=False,
        )
    reason = level_ok(action, level, found.get('min_mode', 'full'))
    if reason:
        return Outcome('blocked', reason, maybe_acted=False)
    if found.get('ai') and not action.get('allow_ai'):
        return Outcome(
            'blocked',
            'this plugin handler uses AI: allow it in the action (allow_ai) to run it',
            maybe_acted=False,
        )
    declared = found.get('schema')
    if not declared:
        return None
    problems = _schema_problems(declared, envelope(ctx, level))
    if not problems:
        return None
    return Outcome(
        'failed',
        "the event does not fit the handler's schema: " + '; '.join(problems[:4]),
        maybe_acted=False,
    )


def _plugin_answer(res: Any) -> Outcome:
    if not (isinstance(res, dict) and res.get('status') in PLUGIN_RESULTS):
        return Outcome(
            'unknown',
            'plugin answered without a known status (completed, accepted, retryable_error, '
            'permanent_error, unknown, waiting_approval)',
            maybe_acted=True,
        )
    reported = res['status']
    state = PLUGIN_RESULTS[reported]
    kept = {'ref': str(res.get('ref') or '')[:200], 'result': reported}
    detail = str(res.get('detail') or f'plugin {reported}')[:300]
    acted = None if state in ('retry', 'failed') else True
    return Outcome(state, detail, kept, maybe_acted=acted)


async def run_plugin(
    action: dict, ctx: dict, found: Optional[dict], level: str, reserved: bool = False
) -> Outcome:
    """Call a plugin handler for one delivery.

    `found` describes an ENABLED plugin the hook's brain can see ({"handler", "ctx", "min_mode",
    "schema", "ai", "idempotent"}), or None. The handler is called as handler(envelope,
    plugin_ctx) and answers {"status": completed | accepted | retryable_error | permanent_error |
    unknown | waiting_approval, "ref"?: job id, "detail"?: str}. With `reserved`, the caller
    already holds a slot from plugin_reserve; it is used here, or handed back if no call starts.
    """
    plugin_slug = str(action.get('plugin') or '')
    early = plugin_precheck(action, found, level, ctx)
    if early:
        if reserved:
            plugin_unreserve(plugin_slug)
        return early
    try:
        packet = envelope(ctx, level)
    except BaseException:
        if reserved:
            plugin_unreserve(plugin_slug)
        raise
    delivery = ctx['delivery_id']
    handler = found['handler']
    plugin_ctx = found.get('ctx')
    import plugin_tool_calls

    # Tools the handler calls via ctx.call_tool run at the hook's level, capped by min_mode.
    binding = plugin_tool_calls.bind(level, found.get('min_mode', 'full'))
    thread_context = contextvars.copy_context()  # carries that level into a sync handler's thread
    try:
        if inspect.iscoroutinefunction(handler):
            _running_deliveries.add(delivery)
            try:
                res = await asyncio.wait_for(handler(packet, plugin_ctx), PLUGIN_TIMEOUT_S)
            finally:
                _running_deliveries.discard(delivery)
        else:
            if not reserved:
                with _slots_lock:
                    if not _try_take_slot(plugin_slug):
                        return Outcome(
                            'retry',
                            'not sent: plugin handlers are busy (earlier calls still running)',
                            maybe_acted=False,
                        )
            _running_deliveries.add(delivery)
            future = asyncio.get_running_loop().run_in_executor(
                _plugin_pool(),
                thread_context.run,
                _call_release,
                handler,
                packet,
                plugin_ctx,
                delivery,
                plugin_slug,
            )
            # shield: on timeout the thread keeps its slot until the handler really returns.
            res = await asyncio.wait_for(asyncio.shield(future), PLUGIN_TIMEOUT_S)
            if inspect.isawaitable(res):
                res = await asyncio.wait_for(res, PLUGIN_TIMEOUT_S)
    except asyncio.TimeoutError:
        return Outcome(
            'unknown',
            f'plugin delivery not answer in {int(PLUGIN_TIMEOUT_S)} s: it may have acted',
            maybe_acted=True,
        )
    except Exception as e:
        # The handler failed part way and may have acted already. Only a handler that keys its
        # work on the delivery id (idempotent) can safely be given the delivery again.
        state = 'retry' if found.get('idempotent') else 'unknown'
        return Outcome(state, f'plugin error: {type(e).__name__}: {e}'[:300], maybe_acted=True)
    finally:
        plugin_tool_calls.reset(binding)
    return _plugin_answer(res)


def tool_args(action: dict, ctx: dict) -> dict:
    """Render a tool action's arguments for this event (spec 8.3).

    `{{payload.x}}`, `{{fields.x}}`, `{{event.id}}` and `{{delivery.id}}` are data paths, and an
    expression that fills the whole value keeps its type; the older `{field}` form reads a mapped
    field. A missing field raises webhook_rules.TemplateError, so a tool is never called with an
    empty recipient, amount or id.
    """
    import webhook_rules

    scope = {
        'payload': ctx.get('payload'),
        'fields': ctx.get('fields') or {},
        'event': {
            'id': ctx['event_id'],
            'hook_id': ctx['hook_id'],
            'received_at': ctx['received_at'],
        },
        'delivery': {'id': ctx['delivery_id'], 'action_id': ctx['action_id']},
    }
    return webhook_rules.render_tree(dict(action.get('args') or {}), scope)


# Hub refusal phrases (Vietnamese, as the hub writes them). Matched in lower case.
_HUB_BROKE_AFTER_SEND = 'ERROR: gọi tool lỗi'
_HUB_TRY_LATER = ('vượt giới hạn tần suất', 'không khởi động được')
_HUB_CONFIG_REFUSAL = ('bị chặn', 'không tồn tại', 'không có tool', 'route entry')


def _hub_error_outcome(text: str) -> Outcome:
    """Classify an `ERROR:` answer from the hub other than a call that broke mid-way.

    These refusals happen before the tool runs, so nothing was done. Rate limits and a source that
    failed to start are retried later; a permission block or a missing tool is a configuration
    problem (blocked); anything else is the tool refusing this event (failed).
    """
    message = text[6:].strip()
    kept = {'result': _short(text)}
    lowered = text.lower()
    if any(phrase in lowered for phrase in _HUB_TRY_LATER):
        return Outcome('retry', 'not sent: ' + message[:280], kept, maybe_acted=False)
    state = 'blocked' if any(phrase in lowered for phrase in _HUB_CONFIG_REFUSAL) else 'failed'
    return Outcome(state, message[:300], kept, maybe_acted=False)


async def run_tool(
    action: dict, ctx: dict, call_tool: Optional[Callable], level: str, args: Optional[dict] = None
) -> Outcome:
    """Run a tool through the hub dispatcher at the hook's CURRENT level.

    The hub applies the same permission rules as any background run: a `danger` tool needs full,
    and the connection's own limit still applies.
    """
    if not call_tool:
        return Outcome(
            'blocked', 'tools are not available to webhooks on this server', maybe_acted=False
        )
    call_args = tool_args(action, ctx) if args is None else args
    try:
        answer = await asyncio.wait_for(
            call_tool(ctx.get('brain', ''), level, action['tool'], call_args), TOOL_TIMEOUT_S
        )
    except asyncio.TimeoutError:
        return _ambiguous(
            action, f'tool did not answer in {int(TOOL_TIMEOUT_S)} s: it may have acted'
        )
    except Exception as e:
        return _ambiguous(action, f'tool call broke ({type(e).__name__}): it may have acted')
    text = str(answer or '')
    if text.startswith(_HUB_BROKE_AFTER_SEND):
        return _ambiguous(
            action,
            'the tool call broke after it was sent: it may have acted',
            {'result': _short(text)},
        )
    if text.startswith('ERROR:'):
        return _hub_error_outcome(text)
    return Outcome('completed', f'tool {action["tool"]} ran', {'result': _short(text)})
