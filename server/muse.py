"""Muse (Meta's AI app at muse.ai) as a model provider, reached through Muse Gateway.

On the Models page Muse connects the way ChatGPT and Claude do, and it can serve
as a fallback or run background work. Muse itself has no public API. Muse
Gateway is a separate program (`muse serve`, 127.0.0.1:8080 unless changed): it
signs in with each Muse account's session cookie, offers an OpenAI-style API
under /v1 and already spreads requests over its enabled accounts. Naota only
talks HTTP to it:

- admin routes add an account from a pasted cookie, turn one off or on, swap its
  cookie or remove it;
- /v1/chat/completions answers a chat turn or a background job.

Tool use is carried in plain text. The gateway turns a chat into a single Muse
prompt and has no `tools` field, so left alone Muse could only reply in words
and background jobs needing a tool (writing a file, reading a connection) would
fail. The owner chose to teach it: `ToolTextTransport` sits under the shared
OpenAI tool loop (`engine._cc_tool_loop`), describes the offered tools in a
short protocol inside the system prompt, rewrites earlier tool calls and
results as ordinary messages, and turns a <tool_calls> block in Muse's reply
back into OpenAI `tool_calls`. Permission levels, the round cap and the loop
guard remain the loop's business.

The admin key is taken from the Models page (stored encrypted as
`model.muse_key`), then MUSE_ADMIN_KEY, then the gateway's own config.json on
this machine, and is only ever sent to the gateway's address. Naota never
stores cookies: they go straight to the gateway, which keeps them.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import httpx

import safe_redirect

PROVIDER = 'muse'
# Default model of the gateway. Agents and the Models page may ask for another
# one it serves (an agent set to `muse-wonder-1.0` once went out as `muse-1`),
# so each request names the model that was actually asked for.
MODEL = 'muse-1'
DEFAULT_BASE = 'http://127.0.0.1:8080'
# Turns that browse the web take a while; the gateway itself stops at 1200 s.
TURN_TIMEOUT_S = 600
MAX_TYPED_MODELS = 10

_MODEL_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}$')
_ADDRESS = re.compile(r'^https?://[A-Za-z0-9.\-\[\]:]+$')
_HOSTNAME = re.compile(r'^[A-Za-z0-9.-]{1,253}$')
_SESSION_COOKIE = re.compile(r'hatch_sess=[^;\s]+')

_COOKIE_HELP = (
    'Cookie phải có hatch_sess=... (hoặc là link wss://). Chép cả dòng Cookie của muse.ai.',
    'The cookie must hold hatch_sess=... (or be a wss:// link). Copy the whole Cookie line of muse.ai.',
)


class GatewayError(Exception):
    """A sentence the owner can read: what went wrong and what to do."""


def _say(vi: str, en: str) -> str:
    """Pick the sentence for the viewer's language (via localefmt.chu)."""
    try:
        import localefmt

        return localefmt.chu(vi, en)
    except Exception:  # noqa: BLE001 - outside the app (tests) the Vietnamese line still works
        return vi


def model_name(model) -> str:
    """The model to request: the one asked for, or the default.

    Anything that is not a plain model id also falls back, so stray text never
    reaches the gateway as a model name.
    """
    wanted = str(model or '').strip()
    return wanted if _MODEL_ID.match(wanted) else MODEL


def valid_model_name(name: str) -> bool:
    return _MODEL_ID.match(str(name or '')) is not None


# Where the gateway is and how to log in --------------------------------------


def gateway_config_path() -> Path:
    """Location of the gateway's config.json (admin_key, host, port).

    Mirrors the folder the gateway itself uses (Go's os.UserConfigDir):
    %APPDATA% on Windows, ~/Library/Application Support on macOS, otherwise
    $XDG_CONFIG_HOME or ~/.config. Macs used to be searched under ~/.config,
    where the gateway never writes. MUSE_GATEWAY_CONFIG names the file directly
    and MUSE_DATA_DIR names the gateway's data folder (the gateway honours it too).
    """
    explicit = os.getenv('MUSE_GATEWAY_CONFIG')
    if explicit:
        return Path(explicit)
    data_dir = os.getenv('MUSE_DATA_DIR')
    if data_dir:
        return Path(data_dir) / 'config.json'
    home = Path.home()
    if sys.platform == 'win32':
        folder = os.getenv('APPDATA') or str(home / 'AppData' / 'Roaming')
    elif sys.platform == 'darwin':
        folder = str(home / 'Library' / 'Application Support')
    else:
        folder = os.getenv('XDG_CONFIG_HOME') or str(home / '.config')
    return Path(folder) / 'MuseGateway' / 'config.json'


def _read_gateway_config() -> dict:
    return json.loads(gateway_config_path().read_text(encoding='utf-8'))


def _config_base() -> str:
    """Address the local gateway listens on, according to its config.json.

    `muse serve --port 8090` records the new port there, so a gateway moved off
    a busy 8080 is found without anyone typing its address. Empty when unknown.
    """
    try:
        saved = _read_gateway_config()
        port = int(saved.get('port') or 0)
        host = str(saved.get('host') or '').strip()
    except (OSError, ValueError, TypeError, AttributeError):
        return ''
    if port <= 0 or port >= 65536:
        return ''
    if host in ('', '0.0.0.0', '::'):
        # Bound to every interface: loopback reaches it (the gateway's own LocalURL).
        host = '127.0.0.1'
    if _HOSTNAME.match(host) is None:
        return ''
    return 'http://%s:%d' % (host, port)


def clean_base(url: str) -> str:
    """Normalise an address the owner typed to scheme plus host[:port].

    Paths and user:password@ are refused: a key embedded there would sit in
    plain text in settings and in every log line printing the address.
    """
    address = str(url or '').strip().rstrip('/')
    if address.endswith('/v1'):
        address = address[: -len('/v1')].rstrip('/')
    if _ADDRESS.match(address) is None:
        raise GatewayError(
            _say(
                'Địa chỉ Muse Gateway phải có dạng http://máy:cổng, ví dụ http://127.0.0.1:8080.',
                'The Muse Gateway address must look like http://host:port, for example '
                'http://127.0.0.1:8080.',
            )
        )
    return address


def _first_set(*candidates) -> str:
    for value in candidates:
        text = str(value or '').strip()
        if text:
            return text
    return ''


def base(mcfg: dict) -> str:
    """Gateway address: the Models page value, MUSE_GATEWAY_URL, the local
    config.json, or 127.0.0.1:8080, whichever comes first."""
    page = (mcfg or {}).get('muse_base')
    chosen = _first_set(page, os.getenv('MUSE_GATEWAY_URL', '')) or _config_base()
    return (chosen or DEFAULT_BASE).rstrip('/')


def chat_url(mcfg: dict) -> str:
    return base(mcfg) + '/v1/chat/completions'


def _config_key() -> str:
    try:
        return str(_read_gateway_config().get('admin_key') or '').strip()
    except (OSError, ValueError, AttributeError):
        return ''


def admin_key(mcfg: dict) -> str:
    """The gateway's admin key, or "" when none is known."""
    found = _first_set((mcfg or {}).get('muse_key'), os.getenv('MUSE_ADMIN_KEY', ''))
    return found or _config_key()


def key_source(mcfg: dict) -> str:
    """Where the key comes from, for the card: "page", "env", "machine" or ""."""
    if _first_set((mcfg or {}).get('muse_key')):
        return 'page'
    if _first_set(os.getenv('MUSE_ADMIN_KEY', '')):
        return 'env'
    return 'machine' if _config_key() else ''


def connected(mcfg: dict) -> bool:
    """Whether the card counts as signed in: an account was connected here and
    Disconnect has not been pressed since. Settings only, no network: this runs
    inside the request that renders the page (`_providers_view`)."""
    return bool((mcfg or {}).get('muse_on'))


def valid_cookie(text: str) -> bool:
    pasted = str(text or '').strip()
    return pasted.startswith('wss://') or _SESSION_COOKIE.search(pasted) is not None


# Admin API (blocking; callers run these in a thread) --------------------------


def _gateway_failure(status: int, payload: bytes) -> GatewayError:
    body = payload.decode('utf-8', 'replace')
    try:
        detail = (json.loads(body).get('error') or {}).get('message') or body
    except (ValueError, AttributeError):
        detail = body
    if status in (401, 403):
        return GatewayError(
            _say(
                'Muse Gateway từ chối khoá quản trị. Kiểm lại khoá ở mục Muse Gateway của thẻ Muse.',
                'Muse Gateway refused the admin key. Check it under Muse Gateway on the Muse card.',
            )
        )
    snippet = str(detail)[:200]
    return GatewayError(
        _say(
            f'Muse Gateway trả lỗi {status}: {snippet}',
            f'Muse Gateway returned {status}: {snippet}',
        )
    )


def _request(mcfg: dict, method: str, path: str, body=None, timeout: float = 90) -> dict:
    if path.startswith('//') or not path.startswith('/'):
        raise GatewayError(
            _say('Đường dẫn Muse Gateway không hợp lệ.', 'Invalid Muse Gateway path.')
        )
    key = admin_key(mcfg)
    if not key:
        raise GatewayError(
            _say(
                'Chưa có khoá quản trị của Muse Gateway. Điền khoá ở mục Muse Gateway của thẻ Muse '
                '(lấy bằng lệnh muse info trên máy chạy gateway).',
                'No Muse Gateway admin key yet. Enter it under Muse Gateway on the Muse card (run '
                'muse info on the machine that runs the gateway).',
            )
        )
    encoded = None if body is None else json.dumps(body).encode('utf-8')
    headers = {'Authorization': 'Bearer ' + key, 'Accept': 'application/json'}
    if encoded:
        headers['Content-Type'] = 'application/json'
    outgoing = urllib.request.Request(
        base(mcfg) + path, data=encoded, method=method, headers=headers
    )
    try:
        # Plain urlopen would resend the admin key to wherever a redirect points.
        with safe_redirect.open_credentialed(outgoing, timeout=timeout) as reply:
            received = reply.read()
    except urllib.error.HTTPError as err:
        raise _gateway_failure(err.code, err.read())
    except Exception as err:  # noqa: BLE001 - to the owner every network failure looks alike
        where = base(mcfg)
        kind = type(err).__name__
        raise GatewayError(
            _say(
                f'Không nối được Muse Gateway ở {where} ({kind}). Bật gateway '
                'lên, hoặc sửa địa chỉ ở mục Muse Gateway của thẻ Muse.',
                f'Could not reach Muse Gateway at {where} ({kind}). Start the '
                'gateway, or fix the address under Muse Gateway on the Muse card.',
            )
        )
    try:
        return json.loads(received.decode('utf-8') or '{}')
    except ValueError:
        where = base(mcfg)
        raise GatewayError(
            _say(f'Địa chỉ {where} không phải Muse Gateway.', f'{where} is not a Muse Gateway.')
        )


def parse_models(raw) -> tuple:
    """Split the model names typed on the Muse card into (accepted, rejected).

    Input is a comma or newline separated string, or a list. The gateway can
    serve models it leaves off /v1/models (muse-wonder-1.0), hence the card.
    """
    if isinstance(raw, (list, tuple)):
        entries = raw
    else:
        entries = re.split(r'[,\n]', str(raw or ''))
    accepted, rejected = [], []
    for entry in entries:
        name = str(entry or '').strip()
        if not name:
            continue
        if not _MODEL_ID.match(name):
            rejected.append(name[:60])
            continue
        if name in accepted:
            continue
        if len(accepted) < MAX_TYPED_MODELS:
            accepted.append(name)
        else:
            # Past the cap a name is reported as rejected, never silently dropped.
            rejected.append(name[:60])
    return accepted, rejected


def typed_models(mcfg: dict) -> list:
    accepted, _rejected = parse_models((mcfg or {}).get('muse_models') or [])
    return accepted


def models(mcfg: dict) -> list:
    """Models for the picker: the default, the rest of /v1/models, then the
    names typed on the card. Without the gateway list only the default and the
    typed names remain."""
    try:
        listing = (_request(mcfg, 'GET', '/v1/models', timeout=20) or {}).get('data') or []
    except GatewayError:
        listing = []
    served = set()
    for row in listing:
        if isinstance(row, dict) and _MODEL_ID.match(str(row.get('id') or '')):
            served.add(str(row.get('id')))
    served.discard(MODEL)
    ordered = [MODEL, *sorted(served)]
    extra = [name for name in typed_models(mcfg) if name not in ordered]
    return ordered + extra


def _account_path(aid: str, suffix: str = '') -> str:
    return '/api/admin/accounts/' + urllib.parse.quote(str(aid or ''), safe='') + suffix


def accounts(mcfg: dict) -> list:
    """Gateway accounts, oldest first, without secrets: id, label, enabled,
    online and the last error."""
    rows = []
    for item in _request(mcfg, 'GET', '/api/admin/accounts').get('data') or []:
        status = item.get('live') or {}
        rows.append(
            {
                'id': str(item.get('id') or ''),
                'label': str(item.get('name') or ''),
                'enabled': bool(item.get('enabled')),
                'online': bool(status.get('connected')),
                'error': str(item.get('last_error') or '')[:200],
                'created_at': str(item.get('created_at') or ''),
            }
        )
    rows.sort(key=lambda row: (row['created_at'], row['id']))
    return rows


def test_account(mcfg: dict, aid: str) -> tuple:
    verdict = _request(mcfg, 'POST', _account_path(aid, '/test'), {}, timeout=100)
    return bool(verdict.get('ok')), str(verdict.get('error') or '')[:200]


def _require_cookie(cookie: str) -> None:
    if not valid_cookie(cookie):
        raise GatewayError(_say(*_COOKIE_HELP))


def add_account(mcfg: dict, label: str, cookie: str) -> dict:
    """Register a Muse account from a pasted cookie.

    Returns {"id", "ok", "error"}, where `ok` is the gateway's live check.
    """
    _require_cookie(cookie)
    payload = {
        'name': str(label or '').strip()[:60],
        'credential': str(cookie).strip(),
        'proxy': '',
    }
    answer = _request(mcfg, 'POST', '/api/admin/accounts', payload, timeout=120)
    record = answer.get('account') or answer.get('data') or answer
    new_id = str((record or {}).get('id') or '') if isinstance(record, dict) else ''
    check = answer.get('test') or {}
    if new_id and not check:
        passed, problem = test_account(mcfg, new_id)
        check = {'ok': passed, 'error': problem}
    _forget_view()
    return {'id': new_id, 'ok': bool(check.get('ok')), 'error': str(check.get('error') or '')[:200]}


def set_enabled(mcfg: dict, aid: str, on: bool) -> None:
    _request(mcfg, 'PATCH', _account_path(aid), {'enabled': bool(on)})
    _forget_view()


def replace_cookie(mcfg: dict, aid: str, cookie: str) -> dict:
    """Give an expired account a fresh cookie; answers like `add_account`."""
    _require_cookie(cookie)
    _request(
        mcfg, 'PATCH', _account_path(aid), {'credential': str(cookie).strip(), 'enabled': True}
    )
    passed, problem = test_account(mcfg, aid)
    _forget_view()
    return {'id': aid, 'ok': passed, 'error': problem}


def remove_account(mcfg: dict, aid: str) -> None:
    _request(mcfg, 'DELETE', _account_path(aid))
    _forget_view()


# State shown on the card ------------------------------------------------------
# The page renders from settings without touching the network, so accounts come
# from this short-lived copy. A stale or empty copy is refreshed in a thread
# while the page polls /provider/muse/status for the new one.

_VIEW_TTL_S = 20
_view_lock = threading.Lock()
_view = {'at': 0.0, 'data': None, 'busy': False}


def _forget_view() -> None:
    with _view_lock:
        _view['at'] = 0.0


def _card_shell(mcfg: dict) -> dict:
    return {
        'ok': True,
        'error': '',
        'base': base(mcfg),
        'key_from': key_source(mcfg),
        'accounts': [],
    }


def view(mcfg: dict) -> dict:
    """Ask the gateway now: {"ok", "error", "base", "key_from", "accounts"}."""
    state = _card_shell(mcfg)
    try:
        state['accounts'] = accounts(mcfg)
    except GatewayError as err:
        state['ok'] = False
        state['error'] = str(err)
    with _view_lock:
        _view['at'] = time.time()
        _view['data'] = state
        _view['busy'] = False
    return state


def cached_view(mcfg: dict) -> dict:
    """The last known state, without blocking.

    `checking` is True while nothing is known yet; a stale state triggers a
    background refresh for the next render. A card that is not connected makes
    no network call at all: its form needs no accounts, and /settings must read
    the same twice in a row (tests/python/test_read_batch.py).
    """
    if not connected(mcfg):
        return {**_card_shell(mcfg), 'checking': False}
    with _view_lock:
        known = _view['data']
        stale = time.time() - _view['at'] >= _VIEW_TTL_S
        refresh = stale and not _view['busy']
        if refresh:
            _view['busy'] = True
    if refresh:
        worker = threading.Thread(
            target=view, args=(dict(mcfg or {}),), daemon=True, name='muse-view'
        )
        worker.start()
    if known is None:
        return {**_card_shell(mcfg), 'checking': True}
    return {**known, 'base': base(mcfg), 'key_from': key_source(mcfg)}


# Tool calls carried as text ----------------------------------------------------

_CALL_BLOCK = re.compile(r'<tool_calls?>\s*(.*?)\s*</tool_calls?>', re.S | re.I)
_CODE_FENCE = re.compile(r'```(?:json|tool_calls?)?\s*([\[{].*?[\]}])\s*```', re.S | re.I)
_SCHEMA_LIMIT = 1500

_PROTOCOL = (
    '# === TOOLS ===',
    "You work inside Naota and can use the tools listed below. Naota runs them on the owner's "
    'machine and sends back the result. Use them instead of saying you cannot do something, and '
    "instead of running the same work in your own sandbox: only these tools reach the owner's "
    'files and connections.',
    'To call tools, reply with ONLY this block, nothing before or after it:',
    '<tool_calls>',
    '[{"name": "tool_name", "arguments": {"param": "value"}}]',
    '</tool_calls>',
    'The list may hold several calls. Naota then sends each result in a message that starts with '
    '[tool result: tool_name]. Read it, then call more tools or write the final answer as plain '
    'text without the block. Never write a tool result yourself, and never use the block for '
    'anything but a real call.',
)


def _text(content) -> str:
    """Flatten message content (a string or OpenAI content parts) to text."""
    if content is None:
        return ''
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content)
    parts = []
    for part in content:
        if isinstance(part, dict) and part.get('type') == 'text':
            parts.append(str(part.get('text') or ''))
    return '\n'.join(parts)


def _schema(params) -> str:
    shape = params or {'type': 'object', 'properties': {}}
    encoded = json.dumps(shape, ensure_ascii=False, separators=(',', ':'))
    if len(encoded) > _SCHEMA_LIMIT:
        encoded = encoded[:_SCHEMA_LIMIT] + '...(cut)'
    return encoded


def _functions(tools):
    """Yield the `function` part of every offered tool that has a name."""
    for tool in tools or []:
        spec = (tool or {}).get('function') or {}
        if spec.get('name'):
            yield spec


def tool_names(tools) -> set:
    return {str(spec['name']) for spec in _functions(tools)}


def tools_prompt(tools, choice=None) -> str:
    """The calling protocol plus the tool list as one system message (in
    English, like every prompt Naota gives a model)."""
    out = list(_PROTOCOL)
    if choice == 'required':
        out.append('In this reply you MUST call at least one tool.')
    elif isinstance(choice, dict):
        forced = (choice.get('function') or {}).get('name')
        if forced:
            out.append(f'In this reply you MUST call the tool {choice["function"]["name"]}.')
    out.append('Tools:')
    for spec in _functions(tools):
        summary = ' '.join(str(spec.get('description') or '').split())
        out.append(f'- {spec["name"]}: {summary}\n  parameters: {_schema(spec.get("parameters"))}')
    return '\n'.join(out)


def _args(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or '{}')
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _assistant_text(message: dict, names_by_id: dict) -> str:
    said = _text(message.get('content')).strip()
    requested = message.get('tool_calls') or []
    if not requested:
        return said
    listed = []
    for call in requested:
        spec = (call or {}).get('function') or {}
        names_by_id[call.get('id')] = spec.get('name') or 'tool'
        listed.append({'name': spec.get('name'), 'arguments': _args(spec.get('arguments'))})
    block = '<tool_calls>\n' + json.dumps(listed, ensure_ascii=False) + '\n</tool_calls>'
    return said + '\n' + block if said else block


def gateway_messages(messages, tools=None, choice=None) -> list:
    """Rewrite OpenAI messages (tool calls and results included) into plain
    messages the gateway accepts.

    The gateway also wants the last message to be the user's, so system notes
    Naota appends at the end are merged into one user message.
    """
    converted = []
    if tools:
        converted.append({'role': 'system', 'content': tools_prompt(tools, choice)})
    names_by_id = {}
    for message in messages or []:
        role = (message or {}).get('role') or 'user'
        if role == 'assistant':
            converted.append(
                {'role': 'assistant', 'content': _assistant_text(message, names_by_id)}
            )
        elif role == 'tool':
            label = names_by_id.get(message.get('tool_call_id')) or message.get('name') or 'tool'
            result = _text(message.get('content'))
            converted.append({'role': 'user', 'content': f'[tool result: {label}]\n{result}'})
        elif role in ('system', 'developer'):
            converted.append({'role': 'system', 'content': _text(message.get('content'))})
        else:
            converted.append({'role': 'user', 'content': message.get('content')})

    has_dialogue = any(entry['role'] != 'system' for entry in converted)
    notes = []
    while has_dialogue and len(converted) > 1 and converted[-1]['role'] == 'system':
        notes.append(converted.pop()['content'])
    if notes:
        notes.reverse()
        converted.append({'role': 'user', 'content': '[Naota]\n' + '\n\n'.join(notes)})
    if not converted or converted[-1]['role'] != 'user':
        converted.append({'role': 'user', 'content': 'Continue.'})
    return converted


def _trailing_json(text: str):
    """Return (raw JSON, preceding text) when the reply ENDS in a bare JSON
    object or list, which Muse sometimes sends without the <tool_calls> block.

    Only a value that closes the reply qualifies, and parse_tool_calls still
    keeps offered tools only, so JSON quoted mid-answer is never run.
    """
    body = text.rstrip()
    if not body.endswith(('}', ']')):
        return None
    decoder = json.JSONDecoder()
    total = len(body)
    for start, char in enumerate(body):
        if char != '[' and char != '{':
            continue
        try:
            stop = decoder.raw_decode(body, start)[1]
        except ValueError:
            continue
        if stop == total:
            return body[start:], body[:start]
    return None


def _locate_calls(text: str):
    """Find the JSON that holds tool calls: (raw JSON, text before it) or None."""
    block = _CALL_BLOCK.search(text)
    if block is not None:
        payload = block.group(1)
        fenced = _CODE_FENCE.search(payload)
        return (fenced.group(1) if fenced else payload), text[: block.start()]
    fenced = _CODE_FENCE.search(text)
    if fenced is not None:
        return fenced.group(1), text[: fenced.start()]
    return _trailing_json(text)


def _call_arguments(entry: dict, spec: dict):
    # Accept the usual spellings, nearest first: arguments, args, parameters,
    # then the same under a nested "function".
    for key in ('arguments', 'args', 'parameters'):
        if key in entry:
            return entry[key]
    if 'arguments' in spec:
        return spec['arguments']
    return spec.get('parameters')


def parse_tool_calls(text: str, names) -> tuple:
    """Split a Muse reply into (text before the calls, [{"name", "arguments"}]).

    Only calls to tools listed in `names` count, so sample JSON inside an
    ordinary answer is never mistaken for a call.
    """
    text = str(text or '')
    found = _locate_calls(text)
    if found is None:
        return text, []
    raw, before = found
    try:
        decoded = json.loads(raw)
    except ValueError:
        return text, []
    if isinstance(decoded, dict):
        decoded = decoded.get('tool_calls') or decoded.get('calls') or [decoded]
    if not isinstance(decoded, list):
        decoded = []
    picked = []
    for entry in decoded:
        if not isinstance(entry, dict):
            continue
        nested = entry.get('function')
        spec = nested if isinstance(nested, dict) else {}
        name = str(entry.get('name') or spec.get('name') or '')
        if name and name in names:
            picked.append({'name': name, 'arguments': _args(_call_arguments(entry, spec))})
    if not picked:
        return text, []
    return before.strip(), picked


def openai_reply(data: dict, names, model: str = '') -> dict:
    """Convert the gateway's answer into an OpenAI chat completion, with
    `tool_calls` when Muse asked for tools.

    `model` is what the request asked for; a model named by the gateway wins.
    """
    data = data or {}
    first = (data.get('choices') or [{}])[0] or {}
    reply_text = _text((first.get('message') or {}).get('content'))
    if names:
        before, calls = parse_tool_calls(reply_text, names)
    else:
        before, calls = reply_text, []
    message = {'role': 'assistant', 'content': reply_text}
    finish = first.get('finish_reason') or 'stop'
    if calls:
        finish = 'tool_calls'
        message['content'] = before or None
        message['tool_calls'] = [
            {
                'id': 'call_' + uuid.uuid4().hex[:16],
                'type': 'function',
                'function': {
                    'name': call['name'],
                    'arguments': json.dumps(call['arguments'], ensure_ascii=False),
                },
            }
            for call in calls
        ]
    return {
        'id': data.get('id') or 'chatcmpl-muse',
        'object': 'chat.completion',
        'model': str(data.get('model') or '') or model_name(model),
        'choices': [{'index': 0, 'message': message, 'finish_reason': finish}],
        'usage': data.get('usage') or {},
    }


class ToolTextTransport(httpx.AsyncBaseTransport):
    """httpx transport under `engine._cc_tool_loop`.

    The loop posts an OpenAI request with tools; this forwards it to the gateway
    without them (see the module docstring) and returns an OpenAI answer.
    """

    def __init__(self, timeout: float = TURN_TIMEOUT_S):
        self.timeout = float(timeout)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            incoming = json.loads((await request.aread()) or b'{}')
        except ValueError:
            incoming = {}
        offered = incoming.get('tools') or []
        chosen_model = model_name(incoming.get('model'))
        forwarded = {
            'model': chosen_model,
            'stream': False,
            'store': False,
            'timeout': int(self.timeout),
            'messages': gateway_messages(
                incoming.get('messages') or [], offered, incoming.get('tool_choice')
            ),
        }
        headers = {
            'Authorization': request.headers.get('Authorization', ''),
            'Content-Type': 'application/json',
        }
        limits = httpx.Timeout(self.timeout + 30, connect=15)
        async with httpx.AsyncClient(timeout=limits) as client:
            upstream = await client.post(str(request.url), headers=headers, json=forwarded)
        if upstream.status_code != 200:
            kind = upstream.headers.get('content-type', 'application/json')
            return httpx.Response(
                upstream.status_code,
                content=upstream.content,
                headers={'content-type': kind},
                request=request,
            )
        try:
            answer = upstream.json()
        except ValueError:
            problem = _say(
                'Muse Gateway trả về thứ không phải JSON.', 'Muse Gateway did not answer in JSON.'
            )
            return httpx.Response(502, json={'error': {'message': problem}}, request=request)
        reply = openai_reply(answer, tool_names(offered), chosen_model)
        return httpx.Response(200, json=reply, request=request)
