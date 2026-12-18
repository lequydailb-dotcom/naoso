"""Naota's chat engines that speak to provider HTTP APIs.

Covered here: OpenRouter, OpenAI, Anthropic (and Anthropic-compatible hosts), Google Gemini, Groq,
DeepSeek, Ollama (cloud and local), any OpenAI-compatible endpoint, Muse and the ChatGPT plan
(Codex Responses). The subprocess engines (Claude Code, Codex CLI) are in claude_cli.py.

Every provider has a plain streamer (`<provider>_stream`) and a tool loop
(`<provider>_chat_with_mcp`) that reaches the Naota hub: connected MCPs, brain files, skills.
main.py::_api_stream_mcp uses the tool loop by default. Both kinds yield the same event dicts as
ClaudeCLI.query, e.g. {'type': 'text', 'content': ...} or {'type': 'error', 'content': ...}."""

import asyncio, contextlib, contextvars, json, os, random, re, sys, threading, time, uuid  # noqa: E401
import unicodedata as _unicodedata
from datetime import datetime as _dt, timezone as _tz
from hashlib import sha1 as _sha1
from types import SimpleNamespace
from typing import AsyncIterator

import httpx

import fast_mode, limit_learner, localefmt, section_select, steer_inbox  # noqa: E401
import tool_args_repair, tool_result_reuse, vision_input  # noqa: E401

# Hook for team runs: when set, it receives one record per real HTTP attempt (usage when known).
TEAM_REQUEST_OBSERVER = contextvars.ContextVar('team_request_observer', default=None)


def _notify_observer(record):
    """Hand a record to the team observer. A broken observer must never break the provider call."""
    callback = TEAM_REQUEST_OBSERVER.get()
    broke = False
    if callback is not None:
        try:
            callback(record)
        except Exception:
            broke = True
    if broke:
        with contextlib.suppress(Exception):
            from usage_store import note_telemetry_error

            note_telemetry_error()


def _usage_record(payload, attempt_id):
    """Token counts of one response body, in the shape the team observer expects."""
    counts = payload.get('usage') or {}
    has_input = 'input_tokens' in counts
    prompt = counts.get('input_tokens') if has_input else counts.get('prompt_tokens')
    # Anthropic reports cached tokens apart from input_tokens; fold them back into the total.
    if (
        prompt is not None
        and has_input
        and ('cache_read_input_tokens' in counts or 'content' in payload)
    ):
        prompt += sum(
            counts.get(k) or 0 for k in ('cache_read_input_tokens', 'cache_creation_input_tokens')
        )
    completion = (
        counts['output_tokens'] if 'output_tokens' in counts else counts.get('completion_tokens')
    )
    record = dict(
        event_id=attempt_id, request_id=payload.get('id'), input=prompt, output=completion
    )
    record['cost'] = counts.get('cost')
    record['cache_read'] = counts.get('cache_read_input_tokens')
    record['cache_create'] = counts.get('cache_creation_input_tokens')
    return record


def _blank_attempt():
    """Announce an attempt before its usage is known; returns the id that ties both records."""
    attempt_id = uuid.uuid4().hex
    _notify_observer({'event_id': attempt_id, 'input': None, 'output': None})
    return attempt_id


async def _observed_post(send) -> httpx.Response:
    """Run one non-streaming POST, reporting it to the team observer (retries count separately)."""
    watched = TEAM_REQUEST_OBSERVER.get() is not None
    attempt_id = _blank_attempt() if watched else None
    reply = await send()
    if watched:
        with contextlib.suppress(Exception):
            parsed = reply.json()
            if isinstance(parsed, dict):
                _notify_observer(_usage_record(parsed, attempt_id))
    return reply


@contextlib.asynccontextmanager
async def _observed_stream(client, *args, **kwargs) -> AsyncIterator[tuple]:
    """`client.stream(...)` that also yields the attempt id used for the usage record."""
    attempt_id = _blank_attempt()
    async with client.stream(*args, **kwargs) as reply:
        yield reply, attempt_id


def _c(vi, en):
    """Pick the Vietnamese or English wording of a user-facing note, per the UI language."""
    return localefmt.chu(vi, en)


# Some open-weight models stream lone UTF-16 surrogates. They cannot be encoded as UTF-8, which
# breaks the conversation log on disk and gets escaped into requests some providers reject.
_LONE_SURROGATE = re.compile(r'[\ud800-\udfff]')


def _sanitize_surrogates(text: str | None) -> str | None:
    """Swap lone surrogates for U+FFFD; returns the input untouched when there are none."""
    if text and _LONE_SURROGATE.search(text) is not None:
        text = _LONE_SURROGATE.sub('\ufffd', text)
    return text


# OpenAI wraps internal citation ids in Private Use characters (U+E200 open, U+E202 separator,
# U+E201 close), e.g. a "turn4view0" reference. Browsers draw them as empty boxes and the ids lead
# nowhere, so they are removed instead of shown. Nothing legitimate uses this range. Escapes are
# used on purpose: the raw characters are invisible in an editor.
_CITATION_SPAN = re.compile('\ue200[^\ue201]{0,200}\ue201')
_CITATION_SCRAP = re.compile('[\ue200-\ue20f]')


def strip_provider_markers(text: str | None) -> str | None:
    """Remove provider citation markers. Whole spans go first, then any half marker left behind
    because the stream split a span across two chunks."""
    return _CITATION_SCRAP.sub('', _CITATION_SPAN.sub('', text)) if text else text


# A shared tick so parallel streams never compute the same jitter and retry in lockstep.
_backoff_ticks = 0
_backoff_guard = threading.Lock()


def _jittered_backoff(
    attempt: int, base: float = 1.0, max_delay: float = 8.0, jitter_ratio: float = 0.3
) -> float:
    """Seconds to wait before retry number `attempt` (1-based): doubling delay plus some jitter."""
    global _backoff_ticks
    with _backoff_guard:
        _backoff_ticks += 1
        tick = _backoff_ticks
    wait = min(max_delay, base * 2 ** max(attempt - 1, 0))
    rng = random.Random((time.time_ns() ^ (tick * 0x9E3779B9)) & 0xFFFFFFFF)
    return wait + rng.uniform(0, wait * jitter_ratio)


# 529 is the "Overloaded" status of Anthropic and OpenRouter.
_RETRY_STATUS = {408, 429, 502, 503, 504, 529}
# Connection failures worth another try. NetworkError covers connect, read, write and close
# errors, so a link cut halfway (Windows "WinError 1236", a VPN, an antivirus proxy) is retried too.
_NET_BROKEN = (httpx.NetworkError, httpx.RemoteProtocolError)
_RETRY_EXC = (httpx.ReadTimeout, httpx.ConnectTimeout) + _NET_BROKEN
# How many times one round of a tool loop is sent when the connection keeps breaking.
_LAN_GUI_VONG = 3

# Wording of a temporary failure hidden behind a status that is not retried by itself
# (some providers answer an overload with 400, 402 or a 200 carrying an error).
_BUSY_BODY_HINTS = (
    'overloaded',
    'at capacity',
    'over capacity',
    'temporarily unavailable',
    'too many requests',
    'try again in',
    'please retry after',
    'rate limit',
)


def _is_transient_body(text: str | None) -> bool:
    """Whether an error body reads like a passing condition (overload, throttling)."""
    lowered = (text or '').lower()
    return bool(lowered) and any(hint in lowered for hint in _BUSY_BODY_HINTS)


def _describe_exc(err: BaseException, depth: int = 3) -> str:
    """Name an exception together with its causes (`A(msg) <- B(msg)`), since SDK wrappers such
    as APIConnectionError say nothing until the httpx error underneath is visible."""
    chain = []
    node = err
    while node is not None and len(chain) <= depth and all(node is not seen for seen in chain):
        chain.append(node)
        parent = getattr(node, '__cause__', None) or getattr(node, '__context__', None)
        node = None if parent is node else parent
    labels = []
    for item in chain:
        detail = str(item).strip().replace('\n', ' ')
        if len(detail) > 140:
            detail = detail[:140] + '…'
        labels.append(f'{type(item).__name__}({detail})' if detail else type(item).__name__)
    return ' <- '.join(labels) or type(err).__name__


# Anthropic stamps when each rate window reopens (RFC 3339) even without Retry-After; at times
# these are the only clue to how long to wait.
_ANTHROPIC_RESET_HEADERS = tuple(
    f'anthropic-ratelimit-{kind}-reset'
    for kind in ('requests', 'tokens', 'input-tokens', 'output-tokens')
)


def _seconds_until(stamp) -> float | None:
    """Seconds from now to an RFC 3339 timestamp, or None when it cannot be parsed."""
    text = str(stamp or '').strip()
    seconds = None
    with contextlib.suppress(ValueError):
        if text:
            when = _dt.fromisoformat(text.replace('Z', '+00:00'))
            if when.tzinfo is None:
                when = when.replace(tzinfo=_tz.utc)
            seconds = (when - _dt.now(_tz.utc)).total_seconds()
    return seconds


def _parse_retry_after(headers, cap: float = 600.0) -> float | None:
    """How long the provider asks us to wait, in seconds, capped at `cap`; None if it does not say.

    A numeric Retry-After wins (the rare HTTP-date form is ignored). Without it, the earliest
    future Anthropic reset is used: waiting too little still leaves retries, waiting too long
    only keeps the person staring at a frozen screen. Past stamps say nothing (clock skew)."""
    readable = hasattr(headers, 'get') and bool(headers)
    stated = readable and (headers.get('retry-after') or headers.get('Retry-After'))
    if stated:
        with contextlib.suppress(TypeError, ValueError):
            return min(max(float(stated), 0.0), cap)
    names = _ANTHROPIC_RESET_HEADERS if readable else ()
    ahead = [_seconds_until(headers.get(name)) for name in names]
    ahead = [secs for secs in ahead if secs is not None and secs > 0]
    return min(min(ahead), cap) if ahead else None


# Longest wait for a rate window we sit through silently; beyond it the person is told instead.
_WINDOW_WAIT_MAX = 25.0

# A model that invents its own tool-call syntax gets a 400 with one of these codes. Matching the
# code (not the status) keeps the many other 400s from being retried for nothing.
_BAD_TOOL_SYNTAX = ('tool_use_failed', 'failed to call a function', 'failed_generation')


def _is_tool_syntax_failure(body_text: str | None) -> bool:
    folded = str(body_text or '').casefold()
    return any(code in folded for code in _BAD_TOOL_SYNTAX)


# ---- temporary failures: tagged where they happen, retried by the layer above ----


def ev_loi_http(nhan, status, body_text, headers=None, fact=None, cat=300) -> dict:
    """Error event for a failed HTTP call, tagged when running the turn again could help.

    The tag is set here because only here are the real status, body and Retry-After at hand.
    `fact` is a limit that limit_learner just recognised (oversized request, quota): such a call
    fails the same way on a plain retry, so it is never tagged."""
    event = {'type': 'error', 'content': f'{nhan} {status}: ' + provider_message(body_text)[:cat]}
    retryable = status in _RETRY_STATUS or _is_transient_body(str(body_text or ''))
    if fact is not None or not retryable:
        return event
    # The real status stays so the retry layer can pace by kind: a 429 window lasts tens of
    # seconds, a 502 usually clears within one.
    event.update(tam_thoi=True, ma=status)
    wait = _parse_retry_after(headers)
    if wait is not None:
        event['cho'] = wait
    return event


def provider_message(body_text):
    """The readable sentence inside a provider's JSON error body; the body itself otherwise.

    Gemini, OpenAI, Anthropic and OpenRouter all use `error.message` (Gemini inside a list),
    sometimes a bare `message`. The provider's own error type is kept in brackets, because an
    Anthropic 429 carries only "Error" as its message."""
    text = str(body_text or '').strip()
    parsed = _loads_or_none(text) if text.startswith(('{', '[')) else None
    if isinstance(parsed, list):
        parsed = parsed[0] if parsed else None
    inner = parsed.get('error') if isinstance(parsed, dict) else None
    sentence = kind = None
    if isinstance(inner, dict):
        sentence, kind = inner.get('message'), inner.get('type') or inner.get('status')
    elif isinstance(parsed, dict):
        sentence = inner if isinstance(inner, str) else parsed.get('message')
    if isinstance(sentence, str) and sentence.strip():
        suffix = f' ({kind})' if isinstance(kind, str) and kind.strip() else ''
        text = sentence.strip() + suffix
    return text


def _loads_or_none(text):
    """json.loads, or None for text that is not JSON."""
    try:
        value = json.loads(text)
    except ValueError:
        value = None
    return value


# Busy-server wording a provider sends inside a stream that already answered 200 (ChatGPT's
# `response.failed`). Usage limits are left out on purpose: those are quota, handled elsewhere.
_IN_STREAM_BUSY = (
    'overloaded',
    'high demand',
    'at capacity',
    'over capacity',
    'temporarily unavailable',
    'server_error',
    'server error',
    'internal error',
    'service unavailable',
)
_OVERLOAD_WORDS = ('overloaded', 'high demand', 'capacity')


def ev_stream_error(label, err):
    """Error event for a failure reported inside an open stream (HTTP 200).

    A busy server is tagged temporary just like the same failure as an HTTP 503, so
    `thu_lai_khi_tam_thoi` can run the turn again while nothing has been shown yet."""
    fields = err if isinstance(err, dict) else {'message': err}
    message = str(fields.get('message') or '').strip()
    code = str(fields.get('code') or fields.get('type') or '').strip()
    event = {'type': 'error', 'content': f'{label}: ' + (message or code or _c('lỗi', 'error'))}
    haystack = f'{message} {code}'.lower()
    if any(hint in haystack for hint in _IN_STREAM_BUSY):
        overloaded = any(word in haystack for word in _OVERLOAD_WORDS)
        event.update(tam_thoi=True, ma=529 if overloaded else 503)
    return event


def _qua_tai(ev):
    """True when the provider is overloaded (503/529 or overload wording), not a bad request."""
    said = str(ev.get('content') or '').lower()
    worded = any(word in said for word in ('overloaded', 'high demand', 'at capacity'))
    return ev.get('ma') in (503, 529) or worded


def ev_loi_exc(nhan, exc) -> dict:
    """Error event for an exception. Only network failures are tagged as worth a retry: a bug
    (bad JSON, missing key) fails identically every time and each retry is a paid model call."""
    event = {'type': 'error', 'content': f'{nhan}: {_describe_exc(exc)}'}
    tries = getattr(exc, '_naota_da_thu', 0)
    if tries:
        # The round was already resent; tagging it again would multiply the calls upstream.
        event['content'] += _c(f' (đã thử lại {tries} lần)', f' (retried {tries} times)')
        event['content'] += _network_advice()
        return event
    for flag, kinds in (('tam_thoi', _RETRY_EXC), ('mang', _NET_BROKEN)):
        if isinstance(exc, kinds):
            event[flag] = True
    return event


def _network_advice() -> str:
    """What the person can do once the provider connection failed on every try."""
    return _c(
        ' - kết nối tới nhà cung cấp bị cắt giữa chừng. Thường do mạng chập chờn, VPN, hoặc phần '
        'mềm diệt virus/tường lửa trên máy chặn kết nối. Gửi lại tin là được; lặp lại nhiều lần '
        'thì kiểm tra mạng và tạm tắt quét HTTPS của phần mềm diệt virus.',
        ' - the connection to the provider was cut mid-request. Usually a flaky network, a VPN, '
        'or an antivirus/firewall on this machine dropping the connection. Send the message '
        'again; if it keeps happening, check the network and turn off the antivirus HTTPS '
        'scanning.',
    )


def _log_resend(tag, attempt, wait, err):
    print(
        f'[thử lại {tag}] lần {attempt} rớt mạng, chờ {wait:.1f}s: {_describe_exc(err)[:160]}',
        file=sys.stderr,
    )


async def _send_round(send, label='') -> httpx.Response:
    """Send one model round of a tool loop, resending it when the connection breaks.

    The whole-turn retry stops once a tool has run, so a dropped link in a later round would
    otherwise lose the turn. Resending is safe: the broken request returned nothing and no
    tool runs twice. Timeouts are not resent (three 180 s waits is nine minutes of nothing).
    After the last try the original error is raised, marked with the number of tries."""
    for attempt in range(1, _LAN_GUI_VONG + 1):
        try:
            return await send()
        except _NET_BROKEN as broken:
            if attempt == _LAN_GUI_VONG:
                broken._naota_da_thu = attempt
                raise
            pause = _jittered_backoff(attempt)
            _log_resend(f'vòng {label or "?"}', attempt, pause, broken)
            await asyncio.sleep(pause)


# Streaming tool-loop rounds. Each round asks for `stream: true`, passes answer text on as
# `delta` events (a preview: consumers that do not know `delta` ignore it) and rebuilds the
# exact non-stream response, so the rest of the loop stays unchanged.
# NAOTA_API_STREAM_TOOLS=0 turns it off; an endpoint that refuses streaming falls back alone.
_KHONG_STREAM_VONG: set = set()  # provider labels that refused a streamed round in this process


def stream_vong_bat(label: str = '') -> bool:
    """Whether tool-loop rounds for `label` should be streamed."""
    refused_before = bool(label) and label in _KHONG_STREAM_VONG
    switch = (os.environ.get('NAOTA_API_STREAM_TOOLS') or '1').strip().lower()
    return not refused_before and switch not in {'0', 'false', 'off', 'no'}


def _refuses_streaming(status, body_text) -> bool:
    """The endpoint rejected `stream`/`stream_options`; the round is redone without streaming."""
    return 'stream' in (body_text or '').lower() and status in {400, 404, 415, 422, 501}


class _CollectedRound:
    """A streamed round put back together, read like an httpx.Response by the tool loops."""

    def __init__(self, status_code, data=None, text='', headers=None):
        self.status_code, self._parsed = status_code, data
        if not text and data is not None:
            text = json.dumps(data, ensure_ascii=False)
        self.text = text or ''
        self.headers = {} if headers is None else headers

    def json(self) -> object:
        return json.loads(self.text) if self._parsed is None else self._parsed


class _GomCC(object):
    """Rebuilds a streamed Chat Completions answer into the body a non-stream call returns."""

    def __init__(self) -> None:
        self.id = self.usage = self.finish = None
        self.content = []
        self.reasoning_content = []
        self.reasoning = []
        self.calls = {}
        self.order = []

    def them(self, obj):
        """Take one chunk; return the answer text it adds ('' when it carries none)."""
        self.id = self.id or obj.get('id') or None
        found_usage = obj.get('usage') or (obj.get('x_groq') or {}).get('usage')
        if found_usage:
            self.usage = found_usage
        added = []
        for choice in obj.get('choices') or []:
            if choice.get('index') or 0:
                continue
            delta = choice.get('delta') or choice.get('message') or {}
            text = delta.get('content')
            if text and isinstance(text, str):
                self.content.append(text)
                added.append(text)
            for field in ('reasoning_content', 'reasoning'):
                thought = delta.get(field)
                if thought and isinstance(thought, str):
                    getattr(self, field).append(thought)
            for fragment in delta.get('tool_calls') or []:
                if isinstance(fragment, dict):
                    self._merge_call(fragment)
            if choice.get('finish_reason'):
                self.finish = choice['finish_reason']
        return ''.join(added)

    def _slot_for(self, fragment):
        """Which call a fragment belongs to. Some endpoints (Gemini) omit `index`: a new id opens
        a new call, a fragment without id continues the latest one."""
        if fragment.get('index') is not None:
            return fragment['index']
        call_id = fragment.get('id')
        if call_id:
            for slot, call in self.calls.items():
                if call.get('id') == call_id:
                    return slot
        if call_id or not self.order:
            return len(self.order)
        return self.order[-1]

    def _merge_call(self, fragment):
        slot = self._slot_for(fragment)
        call = self.calls.get(slot)
        if call is None:
            call = {'id': '', 'type': 'function', 'function': {'name': '', 'arguments': ''}}
            self.calls[slot] = call
            self.order.append(slot)
        func = call['function']
        for key, value in fragment.items():
            if key == 'index':
                continue
            if key in ('id', 'type'):
                if value:
                    call[key] = value
            elif key != 'function':
                # e.g. Gemini's extra_content (thought signature) must travel back unchanged
                call[key] = value
            else:
                part = value or {}
                name = part.get('name')
                if name:
                    so_far = func['name']
                    func['name'] = name if not so_far or name.startswith(so_far) else so_far + name
                args = part.get('arguments')
                if isinstance(args, dict):
                    func['arguments'] += json.dumps(args, ensure_ascii=False)
                elif isinstance(args, str):
                    func['arguments'] += args
                func.update({k: v for k, v in part.items() if k not in ('name', 'arguments')})

    def ket(self):
        """The assembled response, shaped like a non-stream Chat Completions body."""
        message = {'role': 'assistant', 'content': ''.join(self.content) or None}
        for field in ('reasoning_content', 'reasoning'):
            pieces = getattr(self, field)
            if pieces:
                message[field] = ''.join(pieces)
        calls = [self.calls[slot] for slot in self.order]
        for call in calls:
            call['id'] = call['id'] or 'call_' + uuid.uuid4().hex[:12]
            if not call['function']['arguments'].strip():
                call['function']['arguments'] = '{}'
        if calls:
            message['tool_calls'] = calls
        choice = {'message': message, 'finish_reason': self.finish}
        return {'id': self.id, 'choices': [choice], 'usage': self.usage or {}}


_STREAM_ERROR_STATUS = {
    'overloaded_error': 529,
    'rate_limit_error': 429,
    'invalid_request_error': 400,
    'authentication_error': 401,
    'permission_error': 403,
    'not_found_error': 404,
    'request_too_large': 413,
}


def _stream_error_status(err: dict, fallback: int = 502) -> int:
    """HTTP status that best matches an error sent mid-stream, so the loop treats it alike."""
    if not isinstance(err, dict):
        return fallback
    try:
        numeric = int(err.get('code'))
    except (TypeError, ValueError):
        numeric = 0
    if 400 <= numeric <= 599:
        return numeric
    return _STREAM_ERROR_STATUS.get(str(err.get('type') or ''), fallback)


async def _read_body(reply) -> str:
    raw = await reply.aread()
    return raw.decode('utf-8', 'replace')


def _sse_data(line):
    """The JSON object of one `data:` SSE line; None for anything else. '[DONE]' is returned as is."""
    line = (line or '').strip()
    if not line.startswith('data:'):
        return None
    raw = line[5:].strip()
    if raw == '[DONE]':
        return raw
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


class _AnthropicRound:
    """Rebuilds a streamed Messages API answer into the non-stream message body."""

    def __init__(self) -> None:
        self.blocks = {}
        self.usage = {}
        self.stop = None
        self.msg_id = None
        self.error = None
        self.finished = False

    def feed(self, obj) -> str:
        """Apply one event; return answer text to show. Sets `finished` at the end or an error."""
        kind = obj.get('type')
        if kind in ('error', 'message_stop'):
            if kind == 'error':
                self.error = obj.get('error') or {}
            self.finished = True
            return ''
        if kind == 'message_start':
            head = obj.get('message') or {}
            self.msg_id = head.get('id')
            self.usage.update(head.get('usage') or {})
            return ''
        if kind == 'message_delta':
            self.stop = (obj.get('delta') or {}).get('stop_reason') or self.stop
            self.usage.update((k, v) for k, v in (obj.get('usage') or {}).items() if v is not None)
            return ''
        if kind == 'content_block_start':
            block = dict(obj.get('content_block') or {})
            if block.get('type') == 'tool_use':
                block['_json'] = ''
            self.blocks[obj.get('index', len(self.blocks))] = block
            return (block.get('text') or '') if block.get('type') == 'text' else ''
        if kind == 'content_block_delta':
            return self._grow(obj)
        return ''

    def _grow(self, obj) -> str:
        change = obj.get('delta') or {}
        block = self.blocks.setdefault(obj.get('index', 0), {'type': 'text', 'text': ''})
        sort = change.get('type')
        if sort == 'text_delta':
            piece = change.get('text') or ''
            block['text'] = (block.get('text') or '') + piece
            return piece
        grow = {
            'input_json_delta': ('_json', 'partial_json'),
            'thinking_delta': ('thinking', 'thinking'),
            'signature_delta': ('signature', 'signature'),
        }.get(sort)
        if grow:
            field, source = grow
            block[field] = (block.get(field) or '') + (change.get(source) or '')
        return ''

    def message(self) -> dict:
        def position(key):
            return (not isinstance(key, int), key if isinstance(key, int) else 0)

        content = []
        for key in sorted(self.blocks, key=position):
            block = self.blocks[key]
            if block.get('type') == 'tool_use':
                partial = block.pop('_json', '')
                try:
                    block['input'] = (
                        json.loads(partial) if partial.strip() else (block.get('input') or {})
                    )
                except ValueError:
                    block['input'] = block.get('input') or {}
            content.append(block)
        return dict(
            id=self.msg_id,
            type='message',
            role='assistant',
            content=content,
            stop_reason=self.stop,
            usage=self.usage,
        )


def _round_event(status, **kw):
    return {'type': '_vong', 'r': _CollectedRound(status, **kw)}


async def _stream_round(client_or_none, url, headers, payload, kieu) -> AsyncIterator[dict]:
    """One streamed model round of a tool loop.

    Yields {'type': 'delta', 'content'} while answer text arrives, then a single
    {'type': '_vong', 'r': ...} holding what the non-stream call would have returned.
    `kieu` is 'cc' (Chat Completions) or 'anthropic' (Messages API). A dropped link before any
    text was shown is resent like `_send_round`; after text was shown it is raised instead, or
    the text would appear twice. A plain JSON reply to a stream request is read as non-stream."""
    chat_completions = kieu == 'cc'
    body = {**payload, 'stream': True}
    if chat_completions:
        body.setdefault('stream_options', {'include_usage': True})
    attempt = 0
    while True:
        attempt += 1
        shown = False
        client = client_or_none
        if client is None:
            client = httpx.AsyncClient(timeout=httpx.Timeout(180, connect=15))
        try:
            try:
                async with _observed_stream(client, 'POST', url, headers=headers, json=body) as (
                    reply,
                    attempt_id,
                ):
                    if reply.status_code != 200:
                        text = await _read_body(reply)
                        yield _round_event(reply.status_code, text=text, headers=reply.headers)
                        return
                    kind = (reply.headers.get('content-type') or '').lower()
                    if 'event-stream' not in kind:
                        text = await _read_body(reply)
                        try:
                            whole = json.loads(text)
                        except ValueError:
                            whole = None
                        whole = whole if isinstance(whole, dict) else None
                        if whole is not None:
                            _notify_observer(_usage_record(whole, attempt_id))
                        yield _round_event(200, data=whole, text=text, headers=reply.headers)
                        return
                    collector = _GomCC() if chat_completions else _AnthropicRound()
                    failure = None
                    async for line in reply.aiter_lines():
                        obj = _sse_data(line)
                        if obj is None:
                            continue
                        if obj == '[DONE]':
                            break
                        if chat_completions:
                            if obj.get('error') and not obj.get('choices'):
                                failure = obj['error']
                                if not isinstance(failure, dict):
                                    failure = {'message': str(failure)}
                                break
                            piece = collector.them(obj)
                        else:
                            piece = collector.feed(obj)
                            if collector.finished:
                                failure = collector.error
                                break
                        if piece:
                            shown = True
                            yield {'type': 'delta', 'content': piece}
                    if failure is not None:
                        wrapped = (
                            {'error': failure}
                            if chat_completions
                            else {'type': 'error', 'error': failure}
                        )
                        yield _round_event(
                            _stream_error_status(failure),
                            text=json.dumps(wrapped, ensure_ascii=False),
                            headers={},
                        )
                        return
                    data = collector.ket() if chat_completions else collector.message()
                    _notify_observer(_usage_record(data, attempt_id))
                    yield _round_event(200, data=data, headers=reply.headers)
                    return
            finally:
                if client_or_none is None:
                    await client.aclose()
        except _NET_BROKEN as broken:
            if shown or attempt >= _LAN_GUI_VONG:
                broken._naota_da_thu = attempt
                raise
            pause = _jittered_backoff(attempt)
            _log_resend('vòng stream', attempt, pause, broken)
            await asyncio.sleep(pause)


def _retry_pause(attempt, failure):
    """Guess a wait by the kind of failure when the provider did not name one. A 429 window
    lasts minutes and an overloaded model needs several seconds, so neither gets the 1-2-4 s
    pace that only suits a network hiccup."""
    if failure.get('ma') == 429:
        return _jittered_backoff(attempt, base=5.0, max_delay=20.0)
    if _qua_tai(failure):
        return _jittered_backoff(attempt, base=4.0, max_delay=15.0)
    return _jittered_backoff(attempt)


def _final_failure(failure, attempt, wait):
    """The error shown once retrying stops: no retry tags left, plus advice the owner can act on."""
    final = {k: v for k, v in failure.items() if k not in ('tam_thoi', 'cho')}
    final['da_thu'] = attempt
    notes = [final['content']]
    if attempt > 1:
        notes.append(_c(f' (đã thử lại {attempt} lần)', f' (retried {attempt} times)'))
    if final.pop('mang', None):
        notes.append(_network_advice())
    if failure.get('ma') == 429:
        long_wait = wait > _WINDOW_WAIT_MAX
        notes.append(
            _c(
                ' - hạn mức nhà cung cấp đang đầy'
                + (f', cửa sổ mở lại sau khoảng {wait:.0f}s' if long_wait else '')
                + '. Chờ cửa sổ trôi qua, hoặc đổi bộ não cho bot ở trang Models.',
                " - the provider's rate limit is full"
                + (f', the window reopens in about {wait:.0f}s' if long_wait else '')
                + ". Wait for the window to pass, or switch the bot's brain on the Models page.",
            )
        )
    elif _qua_tai(failure):
        notes.append(
            _c(
                ' - model này đang quá tải phía nhà cung cấp, không phải lỗi của Naota hay của bạn. '
                'Thường hết sau vài phút: gửi lại sau ít phút, hoặc bấm chip model ở ô chat để đổi '
                'sang model khác.',
                " - this model is overloaded on the provider's side; it is not a fault in Naota or "
                'on your end. It usually passes within minutes: send again shortly, or press the '
                'model chip in the chat box to switch to another model.',
            )
        )
    final['content'] = ''.join(notes)
    return final


async def thu_lai_khi_tam_thoi(tao_stream, *, so_lan=3, nhan='') -> AsyncIterator[dict]:
    """Run a model turn again when it fails for a passing reason (429, 5xx, a network blip).

    Retrying lives at the event layer so every provider and tool loop shares one copy of it.
    A retry happens only while the turn is still clean: no answer text shown (it would appear
    twice) and no tool run (a message sent or a file written must not happen twice).
    When the tries run out, or the provider asks for a longer wait than anyone sits through,
    the original error is returned with its retry tags removed, so stacked wrappers never
    multiply the number of calls."""
    meta_sent = False
    for attempt in range(1, max(1, so_lan) + 1):
        committed = False
        failure = None
        stream = tao_stream()
        try:
            async for ev in stream:
                kind = ev.get('type')
                if kind == 'meta':
                    if meta_sent:
                        continue  # a rerun does not repeat the opening meta
                    meta_sent = True
                elif kind == 'tool_call' or (kind == 'text' and ev.get('content')):
                    committed = True
                elif kind == 'error' and ev.get('tam_thoi') and not committed:
                    failure = ev
                    break
                yield ev
        finally:
            closer = getattr(stream, 'aclose', None)
            if closer is not None:
                await closer()
        if failure is None:
            return
        wait = failure.get('cho')
        if wait is None:
            wait = _retry_pause(attempt, failure)
        if attempt >= so_lan or wait > _WINDOW_WAIT_MAX:
            yield _final_failure(failure, attempt, wait)
            return
        print(
            f'[thử lại {nhan or "?"}] lần {attempt} gãy tạm thời, chờ {wait:.1f}s: '
            + str(failure.get('content'))[:160],
            file=sys.stderr,
        )
        await asyncio.sleep(wait)


def _cache_tagged(content, marker, copy):
    """`content` with `marker` set as cache_control on its last block. A string becomes a one-block
    list; a list is tagged in place, or on a copy when `copy` is set. Anything else is returned as is."""
    if isinstance(content, str) and content:
        return [{'type': 'text', 'text': content, 'cache_control': marker}]
    if not isinstance(content, list) or not content:
        return content
    if copy:
        content = list(content)
        if isinstance(content[-1], dict):
            content[-1] = {**content[-1], 'cache_control': marker}
    elif isinstance(content[-1], dict):
        content[-1]['cache_control'] = marker
    return content


def _apply_anthropic_cache(payload: dict, cache_ttl: str = '5m') -> None:
    """Prompt caching for the Messages API ("system and last three"): cache_control on the
    system prompt and the three latest messages, so later turns read them at a tenth of the
    price. Prompts below Anthropic's minimum are simply not cached, no error."""
    marker: dict = (
        {'type': 'ephemeral', 'ttl': '1h'} if cache_ttl == '1h' else {'type': 'ephemeral'}
    )
    if payload.get('system'):
        payload['system'] = _cache_tagged(payload['system'], marker, copy=False)
    for message in (payload.get('messages') or [])[-3:]:
        if message.get('content'):
            message['content'] = _cache_tagged(message['content'], marker, copy=False)


def _anthropic_mark_last(conv: list) -> list:
    """A copy of `conv` whose final message carries cache_control on its last block, for the MCP
    tool loop. The original list is left alone so markers never pile up across rounds (Anthropic
    allows four breakpoints; tools, system and this one make three). The final message is always
    the user's (a question or tool results), and both block kinds accept the marker."""
    if not conv:
        return conv
    tail = dict(conv[-1])
    content = tail.get('content')
    tagged = _cache_tagged(content, {'type': 'ephemeral'}, copy=True)
    if tagged is not content:
        tail['content'] = tagged
    return [*conv[:-1], tail]


def _is_claude_model(model) -> bool:
    """Whether an OpenRouter model is a Claude one (only those pass cache_control through)."""
    name = (model or '').lower()
    return name.startswith('anthropic/') or 'claude' in name


def _or_mark_system(messages: list) -> list:
    """A copy of `messages` with cache_control on the first system message (OpenRouter's
    OpenAI-style format). Naota's system prompt is long and fixed for the session, so it is the
    best thing to cache. The input list lives across turns and must not be changed."""
    result = list(messages)
    for pos, message in enumerate(result):
        body = message.get('content')
        if message.get('role') == 'system' and isinstance(body, str) and body:
            block = {'type': 'text', 'text': body, 'cache_control': {'type': 'ephemeral'}}
            result[pos] = {**message, 'content': [block]}
            break
    return result


# Some OpenRouter models (qwen, deepseek-r1, minimax...) put their reasoning inline as
# <think>...</think> instead of a separate field. Shown as is, the tags leak into the chat and the
# log. The filter below drops those blocks from streamed text, holding back a tail that might be
# the start of a tag split across two deltas.
_TAGS_OPENING = ('<think>', '<thinking>')
_TAGS_CLOSING = ('</think>', '</thinking>')
_LONGEST_TAG = max(map(len, _TAGS_OPENING + _TAGS_CLOSING))


def _earliest_tag(lowered: str, tags) -> tuple:
    """(position, tag) of the first tag found in `lowered`, or (-1, '') when none is there."""
    hits = [(lowered.find(tag), tag) for tag in tags]
    hits = [hit for hit in hits if hit[0] != -1]
    return min(hits, key=lambda hit: hit[0]) if hits else (-1, '')


def _held_tail(lowered: str, tags) -> int:
    """Length of the longest ending of `lowered` that could still grow into one of `tags`."""
    for size in range(min(len(lowered), _LONGEST_TAG - 1), 0, -1):
        ending = lowered[-size:]
        if any(tag.startswith(ending) for tag in tags):
            return size
    return 0


class _ThinkTagFilter:
    """Removes <think>...</think> blocks from streamed text, one delta at a time.
    Make a fresh one for every attempt."""

    def __init__(self) -> None:
        self._inside = False  # within a reasoning block: text is swallowed
        self._pending = ''  # held tail that may be half a tag

    def feed(self, text):
        if not text:
            return ''
        rest = self._pending + text
        self._pending = ''
        kept = []
        while rest:
            lowered = rest.lower()
            wanted = _TAGS_CLOSING if self._inside else _TAGS_OPENING
            pos, tag = _earliest_tag(lowered, wanted)
            if pos < 0:
                hold = _held_tail(lowered, wanted)
                cut = len(rest) - hold
                if not self._inside:
                    kept.append(rest[:cut])
                self._pending = rest[cut:]
                break
            if not self._inside:
                kept.append(rest[:pos])
            rest = rest[pos + len(tag) :]
            self._inside = not self._inside
        return ''.join(kept)

    def flush(self):
        """End of stream. A block left open is dropped (half reasoning is worse than a cut);
        outside a block the held tail was ordinary text and is returned."""
        leftover = '' if self._inside else self._pending
        self._inside, self._pending = False, ''
        return leftover


OPENROUTER_URL = 'https://openrouter.ai/api/v1/chat/completions'
OPENAI_URL = 'https://api.openai.com/v1/chat/completions'
ANTHROPIC_URL = 'https://api.anthropic.com/v1/messages'
# Gemini through Google's OpenAI-compatible endpoint: the Chat Completions code path is reused
# as is, only the base URL and the Bearer key differ.
GEMINI_URL = 'https://generativelanguage.googleapis.com/v1beta/openai/chat/completions'
GROQ_URL = 'https://api.groq.com/openai/v1/chat/completions'
# Groq retires models quickly (llama-3.3-70b-versatile now answers 404). The picker loads the
# live list, so this is only the fallback; gpt-oss-120b is the replacement Groq points to.
GROQ_DEFAULT_MODEL = 'openai/gpt-oss-120b'

# DeepSeek, OpenAI-compatible. The picker reads the live /models list. deepseek-chat and
# deepseek-reasoner were retired on 2026-07-24 and must never be used as a fallback.
DEEPSEEK_URL = 'https://api.deepseek.com/chat/completions'
DEEPSEEK_MODELS_URL = 'https://api.deepseek.com/models'
DEEPSEEK_DEFAULT_MODEL = 'deepseek-flash'

# Model run by each API engine whose card is left on "default"; the Models page prints it next
# to "default". The fallbacks inside the engine functions must match (test_model_mac_dinh.py).
DEFAULT_MODELS = dict(
    [
        ('openai', 'gpt-4o-mini'),
        ('gemini', 'gemini-2.5-flash'),
        ('anthropic-api', 'claude-sonnet-4-6'),
        ('openrouter', 'openai/gpt-4o-mini'),
        ('groq', GROQ_DEFAULT_MODEL),
        ('deepseek', DEEPSEEK_DEFAULT_MODEL),
    ]
)

# Ollama Cloud: Ollama's models on Ollama's servers, authenticated with a key from ollama.com.
# A model on the user's own machine is the separate 'ollama-local' provider below, whose address
# comes from settings (most Naota installs run on a VPS, where "localhost" is the container).
OLLAMA_BASE = 'https://ollama.com'
OLLAMA_URL = f'{OLLAMA_BASE}/v1/chat/completions'


def _model_setting(key) -> str:
    """A string from the `model` section of the settings, stripped; '' when missing."""
    import config as _settings

    section = _settings.read_settings().get('model', {})
    return str(section.get(key) or '').strip()


def _join_url(base, tail) -> str:
    return f'{base}{tail}' if base else ''


def ollama_local_url():
    """Chat URL of an Ollama server on the user's machine ('ollama-local'); '' when not set.
    No key is involved: the Authorization header still goes out and Ollama ignores it, which
    lets this provider reuse the OpenAI-compatible path unchanged."""
    return _join_url(_model_setting('ollama_local_endpoint').rstrip('/'), '/v1/chat/completions')


def openai_compat_base():
    """Base URL (up to /v1, no trailing slash) of the 'openai-compat' provider; '' when not set.
    A pasted full chat URL is trimmed back to its base rather than rejected."""
    base = _model_setting('openai_compat_base').rstrip('/')
    suffix = '/chat/completions'
    return base[: -len(suffix)] if base.endswith(suffix) else base


def openai_compat_url():
    """Chat URL of the 'openai-compat' provider; '' when no base URL is set."""
    return _join_url(openai_compat_base(), '/chat/completions')


def normalize_anthropic_compat_base(ep):
    """Base URL of an Anthropic-compatible gateway in Claude Code's ANTHROPIC_BASE_URL form.

    People paste '.../anthropic', '.../anthropic/v1' or '.../anthropic/v1/messages'; all three
    become '.../anthropic' (no trailing slash, no /v1, no /messages)."""
    cleaned = (ep or '').strip().rstrip('/')
    for suffix in ('/messages', '/v1'):
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)].rstrip('/')
    return cleaned


def anthropic_compat_base():
    """Base URL of the 'anthropic-compat' provider; '' when not set."""
    import config as _settings

    section = _settings.read_settings().get('model', {})
    return normalize_anthropic_compat_base(section.get('anthropic_compat_base') or '')


def anthropic_compat_url():
    """Messages URL of the 'anthropic-compat' provider; '' when no base URL is set."""
    return _join_url(anthropic_compat_base(), '/v1/messages')


def anthropic_headers(api_key, compat=False):
    """Messages API headers. A gateway receives the key both as x-api-key and as a Bearer token,
    because resellers differ on which one they read."""
    built = {
        'x-api-key': api_key,
        'anthropic-version': '2023-06-01',
        'content-type': 'application/json',
    }
    if compat:
        built['authorization'] = 'Bearer ' + api_key
    return built


# Anthropic models that take adaptive thinking plus output_config.effort. A model missing here
# falls to the budget_tokens branch, which the newest families answer with a 400, so effort
# would silently break the turn (matching is by substring: "opus-5" is not "opus-4-8").
_ADAPTIVE_THINKING = (
    'opus-5',
    'opus-4-8',
    'opus-4-7',
    'opus-4-6',
    'opus-4-5',
    'sonnet-5',
    'sonnet-4-6',
    'fable-5',
    'mythos-5',
    'haiku-5',
)

# Naota's six thinking levels.
REASONING_LEVELS = ('off', 'low', 'medium', 'high', 'xhigh', 'ultra')
# OpenAI-style APIs (OpenAI, Groq, Gemini, OpenRouter, Codex) accept only low, medium and high;
# the two top levels are sent as high. Anthropic has its own mapping in `_anthropic_effort`.
_OPENAI_STYLE_EFFORT = dict(low='low', medium='medium', high='high', xhigh='high', ultra='high')


def api_effort(reasoning) -> str:
    """A Naota level turned into an effort value every OpenAI-style API accepts.

    Callers leave the field out for 'off' themselves. Unknown values become 'medium', so one
    bad setting does not fail the turn."""
    return _OPENAI_STYLE_EFFORT.get(reasoning or '', 'medium')


# Anthropic models that know effort "xhigh" (introduced with Opus 4.7) ...
_KNOWS_XHIGH = ('opus-5', 'opus-4-8', 'opus-4-7', 'sonnet-5', 'fable-5', 'mythos-5', 'haiku-5')
# ... and models that know "max" but not "xhigh".
_KNOWS_MAX_ONLY = ('opus-4-6', 'sonnet-4-6')


def _name_has(model, parts) -> bool:
    lowered = (model or '').lower()
    return any(part in lowered for part in parts)


def _anthropic_effort(model, reasoning) -> str:
    """Messages API effort for a Naota level, limited to what this model understands. Using
    `api_effort` here would flatten the three top levels into one on Anthropic."""
    if reasoning == 'xhigh':
        return 'xhigh' if _name_has(model, _KNOWS_XHIGH) else 'high'
    if reasoning == 'ultra':
        return 'max' if _name_has(model, _KNOWS_XHIGH + _KNOWS_MAX_ONLY) else 'high'
    return api_effort(reasoning)


# Thinking budgets for older Claude models, where each level really differs.
_THINKING_BUDGET = dict(low=2000, medium=6000, high=12000, xhigh=20000, ultra=32000)


def _anthropic_reasoning(model, reasoning) -> dict:
    """Thinking fields of a Messages API payload for a Naota level (see REASONING_LEVELS).
    Newer models use adaptive thinking with an effort (budget_tokens fails there); older ones
    (haiku-4-5, sonnet-4-5...) use extended thinking with budget_tokens below max_tokens."""
    if reasoning in (None, '', 'off'):
        return {}
    if _name_has(model, _ADAPTIVE_THINKING):
        # max_tokens leaves room for the thinking and the answer (streamed, so no timeout worry).
        return {
            'thinking': {'type': 'adaptive', 'display': 'summarized'},
            'output_config': {'effort': _anthropic_effort(model, reasoning)},
            'max_tokens': 16000,
        }
    allowance = _THINKING_BUDGET.get(reasoning, 6000)
    return {
        'thinking': {'type': 'enabled', 'budget_tokens': allowance},
        'max_tokens': allowance + 8000,
    }


# Preserved thinking (Opus 5.5, Sonnet 5.5, Fable 5.1 and later, Mythos) binds a thinking
# block's signature to everything before it. The tool loop trims old tool results in place
# (`_gon_ket_qua_cu`, RepeatResults.after_trim), which used to earn a 400 "bound to a different
# conversation" a few rounds into a turn. Two safeguards:
#   - Anthropic's own API with adaptive thinking: ask it to drop such blocks (beta below,
#     `block_binding.prefix_mismatch_behavior = drop_block`);
#   - elsewhere: on that 400, strip every thinking block from the history and resend once.
THINKING_BINDING_BETA = 'thinking-binding-controls-2026-08-01'
# Models that think even when the request has no `thinking` field (adaptive by default).
_THINKING_ALWAYS_ON = ('opus-5', 'sonnet-5', 'fable-5', 'mythos-5', 'haiku-5')
# Providers whose endpoint refused block_binding or its beta; later requests omit both.
_THINKING_BINDING_OFF: set = set()


def _binding_refused(status, text):
    """A 400 about the drop_block request itself (no beta on that endpoint or account),
    as opposed to one about the history."""
    lowered = (text or '').lower()
    if status != 400 or 'bound to a different conversation' in lowered:
        return False
    return 'block_binding' in lowered or THINKING_BINDING_BETA in lowered


def _anthropic_thinking_binding(payload, model, compat):
    """Ask the API to drop thinking blocks bound to an older history instead of failing.

    Updates payload['thinking'] in place and returns the anthropic-beta value to send, or ''
    when nothing changes: a gateway (may not know the beta), budget_tokens thinking (no model
    takes block_binding with it), or a model that only thinks when asked and was not asked."""
    if compat:
        return ''
    thinking = payload.get('thinking')
    if thinking is None and _name_has(model, _THINKING_ALWAYS_ON):
        thinking = {'type': 'adaptive'}  # the default for these models when the field is absent
    if isinstance(thinking, dict) and thinking.get('type') == 'adaptive':
        payload['thinking'] = dict(
            thinking, block_binding={'prefix_mismatch_behavior': 'drop_block'}
        )
        return THINKING_BINDING_BETA
    return ''


def _with_beta(headers, beta):
    """`headers` with `beta` added to anthropic-beta, next to any value already there."""
    if not beta:
        return headers
    joined = ','.join(filter(None, (headers.get('anthropic-beta'), beta)))
    return {**headers, 'anthropic-beta': joined}


_BOUND_THINKING_HINTS = (
    'bound to a different conversation',
    'invalid `signature`',
    'invalid signature',
)


def _thinking_bound_elsewhere(status, text):
    """A 400 about a replayed thinking block (bound elsewhere, or a signature that fails)."""
    lowered = (text or '').lower()
    if status != 400 or 'thinking' not in lowered:
        return False
    return any(hint in lowered for hint in _BOUND_THINKING_HINTS)


def _is_thinking_block(block) -> bool:
    return isinstance(block, dict) and block.get('type') in ('thinking', 'redacted_thinking')


def _strip_thinking(conv):
    """Drop thinking and redacted_thinking blocks from assistant turns; returns how many went.
    A turn made only of thinking keeps them, since an empty assistant turn is also a 400."""
    dropped = 0
    for message in conv:
        if message.get('role') != 'assistant' or not isinstance(message.get('content'), list):
            continue
        blocks = message['content']
        rest = [block for block in blocks if not _is_thinking_block(block)]
        if rest and len(rest) < len(blocks):
            dropped += len(blocks) - len(rest)
            message['content'] = rest
    return dropped


def _openai_is_reasoning(model) -> bool:
    """Only OpenAI's reasoning families take reasoning_effort (GPT-4 rejects it)."""
    name = (model or '').lower()
    return 'gpt-5' in name or 'gpt-6' in name or name.startswith(('o1', 'o3', 'o4'))


def _groq_is_reasoning(model) -> bool:
    """Groq models that take reasoning_effort (qwen3, deepseek-r1, gpt-oss, *thinking*);
    plain ones (llama, mixtral, gemma) answer 400."""
    return _name_has(model, ('qwen3', 'deepseek-r1', 'gpt-oss', 'thinking', 'reasoning'))


# DeepSeek understands low, high and max only, so those exact values are sent.
_DEEPSEEK_EFFORT = dict(low='low', medium='high', high='high', xhigh='max', ultra='max')
_DEEPSEEK_THINKING_OFF = {'thinking': {'type': 'disabled'}}


def _deepseek_thinking(reasoning) -> dict:
    """Fields that switch DeepSeek thinking on or off for one request.

    DeepSeek thinks unless told otherwise, unlike the other OpenAI-compatible providers, so
    'off' is stated explicitly: a missing field means thinking at 'high', which costs tokens
    and breaks the tool loop (see `deepseek_chat_with_mcp`)."""
    if reasoning not in (None, '', 'off'):
        level = _DEEPSEEK_EFFORT.get(reasoning, 'high')
        return {'thinking': {'type': 'enabled'}, 'reasoning_effort': level}
    return dict(_DEEPSEEK_THINKING_OFF)


def _thinking_rejected(status, body_text) -> bool:
    """A 400 caused by thinking mode itself (reasoning_content missing from the history, or a
    forced tool_choice) rather than by the request; sending again without thinking fixes it."""
    lowered = (body_text or '').lower()
    return status == 400 and ('reasoning_content' in lowered or 'thinking' in lowered)


# 'gemini-2.5-flash' gives ('2', '5'), 'gemini-4-argon' gives ('4', None).
_GEMINI_VERSION = re.compile(r'(?:^|/)gemini-(\d+)(?:\.(\d+))?(?![\d.])')


def _gemini_is_reasoning(model) -> bool:
    """Whether a Gemini model takes reasoning_effort on the OpenAI-compatible endpoint.

    Every Gemini from 2.5 on thinks, so the version number is compared instead of listing
    names (a list missed Gemini 4 once). 1.x, 2.0 and names without a Gemini version (gemma,
    learnlm) stay out; moving '-latest' aliases always point at a thinking model."""
    name = (model or '').lower()
    if 'thinking' in name:
        return True
    found = _GEMINI_VERSION.search(name)
    if found is None:
        return name.endswith('-latest') and name.rsplit('/', 1)[-1].startswith('gemini-')
    major, minor = found.groups()
    return (int(major), int(minor or 0)) >= (2, 5)


# Ollama (Local) has its own thinking level instead of the shared Effort button. Local reasoning
# models (qwen3...) think by default and one long think can eat the whole turn on a home
# machine, while the Effort level that suits Claude makes them ramble. The setting is
# `model.ollama_local_reasoning`, off by default.
OLLAMA_LOCAL_REASONING_DEFAULT = 'off'
_OLLAMA_THINKING_OFF = {'reasoning_effort': 'none'}  # Ollama maps "none" to think=false


def ollama_local_reasoning():
    """Thinking level for Ollama (Local); 'off' when the setting is empty or unreadable."""
    try:
        import config as _settings

        section = _settings.read_settings().get('model', {}) or {}
        level = str(section.get('ollama_local_reasoning') or '').strip().lower()
    except Exception:  # noqa: BLE001 - an unreadable setting must not cost the turn
        level = ''
    return level or OLLAMA_LOCAL_REASONING_DEFAULT


def _ollama_thinking(level):
    """Ollama thinking fields for a level. 'off' is sent explicitly, since a missing field
    means the model's own default, which for qwen3 is thinking."""
    if level not in (None, '', 'off'):
        return {'reasoning_effort': api_effort(level)}
    return dict(_OLLAMA_THINKING_OFF)


def _thought_without_answer(label):
    """Error for a turn spent entirely on thinking, saying what to change instead of a bare
    "returned nothing" that sends people looking for a broken connection."""
    text = _c(
        f'{label} suy nghĩ hết lượt mà chưa viết ra câu trả lời. Hạ mức suy nghĩ của model này '
        'hoặc chia việc nhỏ hơn rồi thử lại.',
        f"{label} spent the whole turn thinking and never wrote an answer. Lower this model's "
        'thinking level or split the task into smaller steps, then try again.',
    )
    return {'type': 'error', 'content': text}


def _limit_event(provider, model, fact) -> dict:
    """The `limit_exceeded` event for a limit limit_learner recognised. It carries what to do
    next (`remedy`) and the provider's own words (`raw`) so main.py can explain it honestly."""
    return {
        'type': 'limit_exceeded',
        'provider': provider,
        'model': model,
        'kind': fact.kind,
        'limit': fact.limit,
        'requested': fact.requested,
        'shrink_to': limit_learner.shrink_target(fact),
        'remedy': fact.remedy,
        'raw': fact.raw,
    }


def _learn_limit(provider, model, status, body_text):
    """Read an account limit out of an error reply and remember it. The provider's own numbers
    beat anything from documentation. Returns (fact or None, limit event or None)."""
    fact = limit_learner.parse_limit_error(status, body_text)
    if not fact:
        return fact, None
    limit_learner.remember(provider, model, fact)
    return fact, _limit_event(provider, model, fact)


def _http_failure_events(label, provider, model, status, body_text, headers):
    """Events for a failed HTTP reply: the learned limit (when there is one), then the error."""
    fact, limit_ev = _learn_limit(provider, model, status, body_text)
    tail = [ev_loi_http(label, status, body_text, headers, fact)]
    return [limit_ev, *tail] if limit_ev else tail


async def _sse_objects(reply) -> AsyncIterator[dict]:
    """JSON objects of an SSE reply, stopping at '[DONE]'."""
    async for line in reply.aiter_lines():
        obj = _sse_data(line)
        if obj == '[DONE]':
            return
        if obj is not None:
            yield obj


def _bearer_headers(key) -> dict:
    return {'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'}


def _empty_reply(label, *stop) -> dict:
    """Error for a reply without any answer text; Anthropic paths pass their stop_reason."""
    if not stop:
        text = _c(
            f'{label} trả về rỗng. Thử model khác.', f'{label} returned nothing. Try another model.'
        )
    else:
        text = _c(
            f'{label} trả về rỗng (stop_reason={stop[0]}). Thử model khác trong Models.',
            f'{label} returned nothing (stop_reason={stop[0]}). Try another model in Models.',
        )
    return {'type': 'error', 'content': text}


async def _openai_compat_stream(
    url,
    label,
    api_key,
    model,
    messages,
    reasoning,
    send_reasoning,
    extra_payload=None,
    fast_extra=None,
):
    """Streamed OpenAI-style Chat Completions, shared by every OpenAI-compatible provider.

    Text arrives token by token and usage comes with the last chunk. `label` names the provider
    in errors (and in learned limits); `extra_payload` holds provider fields merged last, such as
    DeepSeek's thinking switch; `fast_extra` holds the Fast mode fields."""
    payload = {
        'model': model,
        'messages': messages,
        'stream': True,
        'stream_options': {'include_usage': True},
    }
    if send_reasoning and reasoning not in (None, '', 'off'):
        payload['reasoning_effort'] = api_effort(reasoning)
    for extra in (extra_payload, fast_extra):
        payload.update(extra or {})
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=15.0)) as client:
            request = _observed_stream(
                client, 'POST', url, headers=_bearer_headers(api_key), json=payload
            )
            async with request as (reply, attempt_id):
                if reply.status_code != 200:
                    body_text = await _read_body(reply)
                    if fast_extra and fast_mode.refused(
                        reply.status_code, body_text, 'service_tier'
                    ):
                        yield {'type': '_fast_refused', 'detail': body_text[:160]}
                        return
                    for event in _http_failure_events(
                        label, label, model, reply.status_code, body_text, reply.headers
                    ):
                        yield event
                    return
                answered = thought = False
                last_usage = None
                async for obj in _sse_objects(reply):
                    if obj.get('usage'):
                        last_usage = obj['usage']
                        _notify_observer(_usage_record(obj, attempt_id))
                    delta = (obj.get('choices') or [{}])[0].get('delta') or {}
                    # thinking text is never shown, only remembered for the error below
                    thought = thought or bool(
                        delta.get('reasoning') or delta.get('reasoning_content')
                    )
                    if delta.get('content'):
                        answered = True
                        yield {'type': 'text', 'content': delta['content']}
                if last_usage:
                    yield {
                        'type': 'usage',
                        'input': last_usage.get('prompt_tokens', 0),
                        'output': last_usage.get('completion_tokens', 0),
                    }
                if not answered:
                    yield _thought_without_answer(label) if thought else _empty_reply(label)
    except Exception as exc:
        yield ev_loi_exc(_c(f'{label} lỗi', f'{label} error'), exc)


async def openai_stream(api_key, model, messages, reasoning='off') -> AsyncIterator[dict]:
    """OpenAI Chat Completions without tools (provider 'openai')."""

    def attempt(fast):
        return _openai_compat_stream(
            OPENAI_URL,
            'OpenAI',
            api_key,
            model or 'gpt-4o-mini',
            messages,
            reasoning,
            _openai_is_reasoning(model),
            fast_extra=fast_mode.compat_params('openai', fast),
        )

    async for event in _fast_retry('openai', fast_mode.current(), attempt):
        yield event


async def groq_stream(api_key, model, messages, reasoning='off') -> AsyncIterator[dict]:
    """Groq without tools: only used when the hub has no tool at all (normally groq_chat_with_mcp)."""
    thinks = _groq_is_reasoning(model)
    chosen = model or GROQ_DEFAULT_MODEL
    async for event in _openai_compat_stream(
        GROQ_URL, 'Groq', api_key, chosen, messages, reasoning, thinks
    ):
        yield event


async def deepseek_stream(api_key, model, messages, reasoning='off') -> AsyncIterator[dict]:
    """DeepSeek without tools. Without tools DeepSeek ignores reasoning_content in the history,
    so thinking may follow the user's level; only the answer text is shown."""
    switch = _deepseek_thinking(reasoning)
    chosen = model or DEEPSEEK_DEFAULT_MODEL
    stream = _openai_compat_stream(
        DEEPSEEK_URL, 'DeepSeek', api_key, chosen, messages, reasoning, False, switch
    )
    async for event in stream:
        yield event


async def ollama_stream(api_key, model, messages, reasoning='off') -> AsyncIterator[dict]:
    """Ollama Cloud without tools. `reasoning` is not sent: reasoning_effort is an OpenAI field
    that some Ollama builds answer with a 400 instead of ignoring."""
    async for event in _openai_compat_stream(
        OLLAMA_URL, 'Ollama', api_key, model, messages, reasoning, False
    ):
        yield event


_NO_OLLAMA_ADDRESS = (
    'Chưa đặt địa chỉ Ollama trong trang Models.',
    'No Ollama address set on the Models page.',
)
_NO_COMPAT_BASE = (
    'Chưa đặt Base URL cho OpenAI Compatible trong trang Models.',
    'No Base URL set for OpenAI Compatible on the Models page.',
)


def _setup_error(wording) -> dict:
    return {'type': 'error', 'content': _c(*wording)}


def _refused_thinking(event) -> bool:
    """An error event that is a 400 about thinking (a model that cannot think was asked to)."""
    said = str(event.get('content') or '')
    return event.get('type') == 'error' and ' 400:' in said and _thinking_rejected(400, said)


async def ollama_local_stream(api_key, model, messages, reasoning='off') -> AsyncIterator[dict]:
    """Ollama on the user's machine, without tools. The shared Effort level is ignored on purpose;
    the level comes from `ollama_local_reasoning()`. When a model that cannot think refuses the
    thinking request, the turn is asked again with thinking off, before any text went out."""
    if not (url := ollama_local_url()):
        yield _setup_error(_NO_OLLAMA_ADDRESS)
        return
    switch = _ollama_thinking(ollama_local_reasoning())
    while True:
        redo = False
        stream = _openai_compat_stream(
            url, 'Ollama (Local)', api_key, model, messages, 'off', False, switch
        )
        async for event in stream:
            if switch != _OLLAMA_THINKING_OFF and _refused_thinking(event):
                redo = True
                break
            yield event
        if not redo:
            return
        switch = dict(_OLLAMA_THINKING_OFF)


async def openai_compat_stream(api_key, model, messages, reasoning='off') -> AsyncIterator[dict]:
    """A self-declared OpenAI-compatible endpoint without tools. `reasoning` is not sent, as
    the model behind it may answer reasoning_effort with a 400."""
    if not (url := openai_compat_url()):
        yield _setup_error(_NO_COMPAT_BASE)
        return
    key = api_key or 'none'
    async for event in _openai_compat_stream(
        url, 'OpenAI Compatible', key, model, messages, reasoning, False
    ):
        yield event


async def openai_compat_chat_with_mcp(
    api_key, model, messages, reasoning, mcp_tools, mcp_route
) -> AsyncIterator[dict]:
    """A self-declared OpenAI-compatible endpoint with the MCP tool loop (the model must call tools)."""
    if not (url := openai_compat_url()):
        yield _setup_error(_NO_COMPAT_BASE)
        return
    yield {'type': 'meta', 'model': model}
    loop = _cc_tool_loop(
        url,
        _bearer_headers(api_key or 'none'),
        model,
        messages,
        mcp_tools,
        mcp_route,
        {},
        'OpenAI Compatible',
    )
    async for event in loop:
        yield event


def muse_chat_url():
    """Chat URL of the 'muse' provider, {gateway}/v1/chat/completions (Models page, env or default)."""
    import config as _settings
    import muse as _muse

    return _muse.chat_url(_settings.read_settings().get('model', {}) or {})


async def muse_stream(api_key, model, messages, reasoning='off') -> AsyncIterator[dict]:
    """Muse through Muse Gateway, without tools. The gateway has no reasoning setting and wants
    the user's message last (muse.gateway_messages folds trailing notes in). The requested model
    is sent as is; the gateway default only when none was given."""
    import muse as _muse

    folded = _muse.gateway_messages(messages)
    stream = _openai_compat_stream(
        muse_chat_url(), 'Muse', api_key or 'none', _muse.model_name(model), folded, 'off', False
    )
    async for event in stream:
        yield event


async def muse_chat_with_mcp(
    api_key, model, messages, reasoning, mcp_tools, mcp_route
) -> AsyncIterator[dict]:
    """Muse with the MCP tool loop. Muse has no native tool calls, so each round goes through
    muse.ToolTextTransport (tools described in the prompt, calls parsed from the reply)."""
    import muse as _muse

    chosen = _muse.model_name(model)  # the agent's own model, not always the default
    yield {'type': 'meta', 'model': chosen}
    loop = _cc_tool_loop(
        muse_chat_url(),
        _bearer_headers(api_key or 'none'),
        chosen,
        messages,
        mcp_tools,
        mcp_route,
        {},
        'Muse',
        transport=_muse.ToolTextTransport(),
    )
    async for event in loop:
        yield event


async def ollama_local_chat_with_mcp(
    api_key, model, messages, reasoning, mcp_tools, mcp_route
) -> AsyncIterator[dict]:
    """Ollama on the user's machine with the MCP tool loop; a local model that calls tools
    (qwen3, mistral...) gets the full Naota toolkit."""
    if not (url := ollama_local_url()):
        yield _setup_error(_NO_OLLAMA_ADDRESS)
        return
    # Own thinking level (see ollama_local_reasoning). With thinking on, a 400 about thinking
    # switches it off for the rest of the turn, the same safeguard DeepSeek has.
    switch = _ollama_thinking(ollama_local_reasoning())
    fallback = dict(_OLLAMA_THINKING_OFF) if switch != _OLLAMA_THINKING_OFF else None
    yield {'type': 'meta', 'model': model}
    loop = _cc_tool_loop(
        url,
        _bearer_headers(api_key or 'local'),
        model,
        messages,
        mcp_tools,
        mcp_route,
        switch,
        'Ollama (Local)',
        thinking_fallback=fallback,
    )
    async for event in loop:
        yield event


async def gemini_stream(api_key, model, messages, reasoning='off') -> AsyncIterator[dict]:
    """Google Gemini without tools, through the OpenAI-compatible endpoint (provider 'gemini')."""

    def attempt(fast):
        return _openai_compat_stream(
            GEMINI_URL,
            'Gemini',
            api_key,
            model or 'gemini-2.5-flash',
            messages,
            reasoning,
            _gemini_is_reasoning(model),
            fast_extra=fast_mode.compat_params('gemini', fast),
        )

    async for event in _fast_retry('gemini', fast_mode.current(), attempt):
        yield event


async def _fast_retry(provider, fast, make) -> AsyncIterator[dict]:
    """Run `make(fast)`; when the provider refuses the Fast mode field before any output
    (a `_fast_refused` event), run `make(False)` once instead. Fast mode never fails a turn."""
    async for event in make(fast):
        refused = isinstance(event, dict) and event.get('type') == '_fast_refused'
        if not refused:
            yield event
            continue
        fast_mode.remember(provider, 'fallback', event.get('detail', ''))
        async for plain in make(False):
            yield plain
        return
    if fast:
        fast_mode.remember(provider, 'on')


async def anthropic_stream(api_key, model, messages, reasoning='off') -> AsyncIterator[dict]:
    """Anthropic Messages API without tools, with Fast mode and one retry without it."""
    fast = fast_mode.current() and fast_mode.claude_supports(model or 'claude-sonnet-4-6')

    def attempt(use_fast):
        return _anthropic_stream_once(api_key, model, messages, reasoning, use_fast)

    async for event in _fast_retry('anthropic-api', fast, attempt):
        yield event


async def anthropic_compat_stream(api_key, model, messages, reasoning='off') -> AsyncIterator[dict]:
    """An Anthropic-compatible gateway without tools: the 'anthropic-api' code sent to the
    owner's base URL. No Fast mode, since that beta header may be unknown to a reseller."""
    async for event in _anthropic_stream_once(
        api_key, model, messages, reasoning, False, compat=True
    ):
        yield event


def _anthropic_conversation(messages, keep_empty=False):
    """Split Naota messages into the Messages API shape: (joined system text, user/assistant
    turns). Images travel in OpenAI's format inside Naota and are converted here. Empty system
    parts are skipped unless `keep_empty` (the tool loop has always joined them all)."""
    system_parts = [m.get('content', '') for m in messages if m.get('role') == 'system']
    system_text = '\n\n'.join(system_parts if keep_empty else filter(None, system_parts))
    turns = [
        dict(role=m['role'], content=vision_input.to_anthropic(m.get('content', '')))
        for m in messages
        if m.get('role') in ('user', 'assistant')
    ]
    return system_text, turns


def _stop_note(stop_reason) -> str:
    """Note appended when a stream ended for a reason other than a normal finish."""
    if stop_reason == 'max_tokens':
        return _c(
            "⚠️ Phản hồi bị cắt do hết max_tokens. Nhắn 'tiếp tục' để model viết tiếp.",
            "⚠️ The reply was cut off at max_tokens. Say 'continue' to let the model keep writing.",
        )
    if stop_reason == 'refusal':
        return _c('⚠️ Model từ chối phản hồi (refusal).', '⚠️ The model refused to answer (refusal).')
    return _c(
        f'⚠️ Stream kết thúc bất thường (stop_reason={stop_reason}).',
        f'⚠️ The stream ended abnormally (stop_reason={stop_reason}).',
    )


async def _anthropic_stream_once(
    api_key, model, messages, reasoning='off', fast=False, compat=False
):
    """Anthropic Messages API without tools (normally anthropic_chat_with_mcp is used).

    Takes an API key only: calling this endpoint with the Claude Code login token is forbidden by
    Anthropic, so the plan goes through the `claude` binary instead (see claude_auth.py)."""
    system_text, turns = _anthropic_conversation(messages)
    headers = anthropic_headers(api_key, compat)
    if compat:
        url, label, provider = anthropic_compat_url(), 'Anthropic Compatible', 'anthropic-compat'
    else:
        url, label, provider = ANTHROPIC_URL, 'Anthropic', 'anthropic'
    payload = {
        'model': model or 'claude-sonnet-4-6',
        'max_tokens': 4096,
        'messages': turns,
        'stream': True,
    }
    payload.update(_anthropic_reasoning(model, reasoning))
    fast_headers, fast_body = fast_mode.anthropic_params(payload['model'], fast)
    headers.update(fast_headers)
    payload.update(fast_body)
    if system_text:
        payload['system'] = system_text
    _apply_anthropic_cache(payload)
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=15.0)) as client:
            request = _observed_stream(client, 'POST', url, headers=headers, json=payload)
            async with request as (reply, attempt_id):
                if reply.status_code != 200:
                    body_text = await _read_body(reply)
                    if fast_body and fast_mode.refused(reply.status_code, body_text, 'speed'):
                        yield {'type': '_fast_refused', 'detail': body_text[:160]}
                        return
                    # A gateway in front of a non-Claude model may reject this thinking shape:
                    # answer without thinking rather than fail (the tool loop does the same).
                    thinking_refused = reply.status_code == 400 and 'thinking' in body_text.lower()
                    if compat and thinking_refused and 'thinking' in payload:
                        retry = _anthropic_stream_once(
                            api_key, model, messages, 'off', False, compat=True
                        )
                        async for event in retry:
                            yield event
                        return
                    for event in _http_failure_events(
                        label, provider, model, reply.status_code, body_text, reply.headers
                    ):
                        yield event
                    return
                yield {'type': 'meta', 'model': model}
                answered = False
                stop_reason = None
                tokens_in = tokens_out = 0
                running = {}

                def report():
                    _notify_observer(_usage_record({'usage': running, 'content': []}, attempt_id))

                async for obj in _sse_objects(reply):
                    kind = obj.get('type')
                    if kind == 'content_block_delta':
                        piece = (obj.get('delta') or {}).get('text') or ''
                        if piece:
                            answered = True
                            yield {'type': 'text', 'content': piece}
                    elif kind == 'message_start':
                        opening = (obj.get('message') or {}).get('usage') or {}
                        running = {**opening, 'output_tokens': None}
                        report()
                        tokens_in = sum(
                            opening.get(k) or 0
                            for k in (
                                'input_tokens',
                                'cache_read_input_tokens',
                                'cache_creation_input_tokens',
                            )
                        )
                    elif kind == 'message_delta':
                        stop_reason = (obj.get('delta') or {}).get('stop_reason') or stop_reason
                        closing = obj.get('usage') or {}
                        tokens_out = closing.get('output_tokens') or tokens_out
                        if 'output_tokens' in closing:
                            running['output_tokens'] = closing['output_tokens']
                            report()
                    elif kind == 'error':
                        reason = (obj.get('error') or {}).get('message', _c('lỗi', 'error'))
                        yield {'type': 'error', 'content': f'{label}: {reason}'}
                        return
                if tokens_in or tokens_out:
                    yield {'type': 'usage', 'input': tokens_in, 'output': tokens_out}
                if not answered:
                    yield _empty_reply(label, stop_reason)
                    return
                if stop_reason and stop_reason not in ('end_turn', 'stop_sequence'):
                    yield {'type': 'text', 'content': '\n\n' + _stop_note(stop_reason)}
    except Exception as exc:
        yield ev_loi_exc(_c(f'{label} lỗi', f'{label} error'), exc)


def _plan_failure(code, tokens_in=0, tokens_out=0) -> dict:
    return {'status': 'error', 'error_code': code, 'input': tokens_in, 'output': tokens_out}


async def _plan_post(url, headers, payload) -> tuple:
    """POST for single_tool_plan: (parsed body, None) or (None, failure dict). Provider error text
    is deliberately left out of the result."""
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(120, connect=15)) as client:
            reply = await client.post(url, headers=headers, json=payload)
        if reply.status_code != 200:
            return None, _plan_failure(f'provider_http_{reply.status_code}')
        return reply.json(), None
    except Exception as exc:
        return None, _plan_failure(f'provider_exception:{type(exc).__name__}')


async def _anthropic_tool_plan(compat, api_key, model, messages, name, description, schema) -> dict:
    turns = [
        {'role': m['role'], 'content': m.get('content', '')}
        for m in messages
        if m.get('role') in ('user', 'assistant')
    ]
    payload = {
        'model': model or 'claude-sonnet-4-6',
        'max_tokens': 2048,
        'messages': turns,
        'tools': [{'name': name, 'description': description[:1024], 'input_schema': schema}],
        'tool_choice': {'type': 'tool', 'name': name, 'disable_parallel_tool_use': True},
        'stream': False,
    }
    system_parts = [str(m.get('content') or '') for m in messages if m.get('role') == 'system']
    if system_parts:
        payload['system'] = '\n\n'.join(filter(None, system_parts))
    url = anthropic_compat_url() if compat else ANTHROPIC_URL
    data, failure = await _plan_post(url, anthropic_headers(api_key, compat), payload)
    if failure:
        return failure
    counts = data.get('usage') or {}
    tokens_in = sum(
        counts.get(k) or 0
        for k in ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens')
    )
    tokens_out = counts.get('output_tokens') or 0
    picks = [block for block in data.get('content') or [] if block.get('type') == 'tool_use']
    valid = (
        len(picks) == 1 and picks[0].get('name') == name and isinstance(picks[0].get('input'), dict)
    )
    if not valid:
        return _plan_failure('tool_call_contract_violation', tokens_in, tokens_out)
    return {
        'status': 'ok',
        'arguments': picks[0]['input'],
        'name': name,
        'model': data.get('model') or model,
        'input': tokens_in,
        'output': tokens_out,
    }


def _plan_endpoint(provider, model):
    """(url, model to send) of an OpenAI-style provider for single_tool_plan; None if unsupported."""
    table = {
        'openai': lambda: (OPENAI_URL, model or 'gpt-4o-mini'),
        'groq': lambda: (GROQ_URL, model or GROQ_DEFAULT_MODEL),
        'deepseek': lambda: (DEEPSEEK_URL, model or DEEPSEEK_DEFAULT_MODEL),
        'gemini': lambda: (GEMINI_URL, model or 'gemini-2.5-flash'),
        'openrouter': lambda: (OPENROUTER_URL, model or 'openai/gpt-4o-mini'),
        'ollama': lambda: (OLLAMA_URL, model),
        'openai-compat': lambda: (openai_compat_url(), model),
    }
    build = table.get(provider)
    return build() if build else None


def _plan_reasoning(provider, model, reasoning) -> dict:
    """Reasoning fields for a forced single tool call."""
    if provider == 'deepseek':
        # DeepSeek thinks by default and rejects a forced tool_choice while thinking,
        # so thinking is off here whatever the level.
        return dict(_DEEPSEEK_THINKING_OFF)
    if reasoning in (None, '', 'off'):
        return {}
    if provider == 'openrouter':
        return {'reasoning': {'effort': api_effort(reasoning)}}
    takes_effort = {
        'openai': _openai_is_reasoning,
        'groq': _groq_is_reasoning,
        'gemini': _gemini_is_reasoning,
    }.get(provider)
    if takes_effort and takes_effort(model):
        return {'reasoning_effort': api_effort(reasoning)}
    return {}


async def single_tool_plan(provider, api_key, model, messages, reasoning, tool_spec) -> dict:
    """Planner call: exactly one non-stream model request that must return exactly one tool call.

    Only the arguments come back. Nothing is dispatched or retried, a text answer is not
    accepted instead, and provider error text never reaches the runtime log."""
    function = (tool_spec or {}).get('function') or {}
    name = str(function.get('name') or '')
    schema = function.get('parameters')
    if not name or not isinstance(schema, dict):
        return _plan_failure('invalid_tool_spec')
    description = str(function.get('description') or name)
    if provider in ('anthropic-api', 'anthropic-compat'):
        compat = provider == 'anthropic-compat'
        return await _anthropic_tool_plan(
            compat, api_key, model, messages, name, description, schema
        )

    target = _plan_endpoint(provider, model)
    if not target or not target[0]:
        return _plan_failure('provider_not_supported')
    url, sent_model = target
    headers = _bearer_headers(api_key)
    if provider == 'openrouter':
        headers.update(_OPENROUTER_EXTRA_HEADERS)
    payload = {
        'model': sent_model,
        'messages': list(messages),
        'tools': [tool_spec],
        'tool_choice': {'type': 'function', 'function': {'name': name}},
        'parallel_tool_calls': False,
        'stream': False,
    }
    payload.update(_plan_reasoning(provider, model, reasoning))
    data, failure = await _plan_post(url, headers, payload)
    if failure:
        return failure
    counts = data.get('usage') or {}
    tokens_in, tokens_out = counts.get('prompt_tokens') or 0, counts.get('completion_tokens') or 0
    reply = (data.get('choices') or [{}])[0].get('message') or {}
    calls = reply.get('tool_calls') or []
    called = (calls[0].get('function') or {}) if len(calls) == 1 else {}
    if len(calls) != 1 or called.get('name') != name:
        return _plan_failure('tool_call_contract_violation', tokens_in, tokens_out)
    raw = called.get('arguments')
    try:
        arguments = raw if isinstance(raw, dict) else json.loads(raw or '{}')
    except (json.JSONDecodeError, TypeError, ValueError):
        return _plan_failure('tool_arguments_not_json', tokens_in, tokens_out)
    if not isinstance(arguments, dict):
        return _plan_failure('tool_arguments_not_object', tokens_in, tokens_out)
    return {
        'status': 'ok',
        'arguments': arguments,
        'name': name,
        'model': data.get('model') or sent_model,
        'input': tokens_in,
        'output': tokens_out,
    }


_OPENROUTER_EXTRA_HEADERS = {'HTTP-Referer': 'http://localhost:7777', 'X-Title': 'NAOTA'}


async def openrouter_stream(api_key, model, messages, reasoning='off') -> AsyncIterator[dict]:
    """OpenRouter without tools, with Fast mode and one retry without it."""

    def attempt(fast):
        return _openrouter_stream_once(api_key, model, messages, reasoning, fast)

    async for event in _fast_retry('openrouter', fast_mode.current(), attempt):
        yield event


def _finish_note(finish) -> str:
    """Note appended when an OpenRouter stream stopped for a reason other than 'stop'."""
    if finish == 'length':
        return _c(
            "⚠️ Phản hồi bị cắt do hết max_tokens. Nhắn 'tiếp tục' để model viết tiếp.",
            "⚠️ The reply was cut off at max_tokens. Say 'continue' to let the model keep writing.",
        )
    if finish == 'content_filter':
        return _c(
            '⚠️ Phản hồi bị lọc do bộ lọc nội dung.',
            '⚠️ The reply was blocked by the content filter.',
        )
    return _c(
        f'⚠️ Stream kết thúc bất thường (finish_reason={finish}).',
        f'⚠️ The stream ended abnormally (finish_reason={finish}).',
    )


_OPENROUTER_TRIES = 3


async def _openrouter_stream_once(
    api_key, model, messages, reasoning='off', fast=False
) -> AsyncIterator[dict]:
    headers = {**_bearer_headers(api_key), **_OPENROUTER_EXTRA_HEADERS}
    if _is_claude_model(model):
        messages = _or_mark_system(messages)  # cache the long system prompt on Claude models
    payload = {
        'model': model or 'openai/gpt-4o-mini',
        'messages': messages,
        'stream': True,
        'stream_options': {'include_usage': True},
    }
    if reasoning not in (None, '', 'off'):
        # OpenRouter normalises one effort field for every reasoning model
        payload['reasoning'] = {'effort': api_effort(reasoning)}
    fast_extra = fast_mode.compat_params('openrouter', fast)
    payload.update(fast_extra)
    # Retries only for passing failures (429/5xx, network) and only before any text went out.
    for attempt in range(1, _OPENROUTER_TRIES + 1):
        shown = False
        scrub = _ThinkTagFilter()  # fresh per attempt
        again = False
        provider_wait = None
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=15.0)) as client:
                request = _observed_stream(
                    client, 'POST', OPENROUTER_URL, headers=headers, json=payload
                )
                async with request as (reply, attempt_id):
                    if reply.status_code != 200:
                        body_text = await _read_body(reply)
                        if fast_extra and fast_mode.refused(
                            reply.status_code, body_text, 'service_tier'
                        ):
                            yield {'type': '_fast_refused', 'detail': body_text[:160]}
                            return
                        fact = limit_learner.parse_limit_error(reply.status_code, body_text)
                        # An oversized request fails the same way when resent: it must shrink first.
                        passing = reply.status_code in _RETRY_STATUS or _is_transient_body(
                            body_text
                        )
                        if not fact and passing and attempt < _OPENROUTER_TRIES:
                            again, provider_wait = True, _parse_retry_after(reply.headers)
                        else:
                            if fact:
                                limit_learner.remember('openrouter', model, fact)
                                yield _limit_event('openrouter', model, fact)
                            summary = provider_message(body_text)[:300]
                            yield {
                                'type': 'error',
                                'content': f'OpenRouter {reply.status_code}: {summary}',
                            }
                            return
                    else:
                        announced = False
                        thinking_text = ''
                        finish = None
                        last_usage = None
                        async for obj in _sse_objects(reply):
                            if obj.get('model') and not announced:
                                announced = True
                                # the model OpenRouter actually bills
                                yield {'type': 'meta', 'model': obj['model']}
                            if obj.get('usage'):
                                last_usage = obj['usage']
                                _notify_observer(_usage_record(obj, attempt_id))
                            choice = (obj.get('choices') or [{}])[0]
                            finish = choice.get('finish_reason') or finish
                            delta = choice.get('delta', {}) or {}
                            if delta.get('content'):
                                visible = _sanitize_surrogates(scrub.feed(delta['content']))
                                if visible:
                                    shown = True
                                    yield {'type': 'text', 'content': visible}
                            elif delta.get('reasoning'):
                                # reasoning models (deepseek-v4...) write their text here
                                thinking_text += delta['reasoning']
                        leftover = _sanitize_surrogates(scrub.flush())
                        if leftover:
                            shown = True
                            yield {'type': 'text', 'content': leftover}
                        if not shown and not thinking_text.strip():
                            yield {
                                'type': 'error',
                                'content': _c(
                                    f'Model trả về rỗng (finish_reason={finish}). Thử lại hoặc đổi '
                                    'sang model khác trong Cài đặt.',
                                    f'The model returned nothing (finish_reason={finish}). Retry or '
                                    'switch to another model in Settings.',
                                ),
                            }
                            return
                        if not shown:
                            # the reasoning is the answer; a cut-off note may still follow
                            shown = True
                            yield {
                                'type': 'text',
                                'content': _sanitize_surrogates(thinking_text.strip()),
                            }
                        if finish and finish != 'stop':
                            yield {'type': 'text', 'content': '\n\n' + _finish_note(finish)}
                        if last_usage:
                            yield {
                                'type': 'usage',
                                'input': last_usage.get('prompt_tokens', 0),
                                'output': last_usage.get('completion_tokens', 0),
                            }
                        return
        except _RETRY_EXC as exc:
            if shown or attempt >= _OPENROUTER_TRIES:
                detail = _describe_exc(exc)
                yield {
                    'type': 'error',
                    'content': _c(
                        f'OpenRouter mạng lỗi: {detail}', f'OpenRouter network error: {detail}'
                    ),
                }
                return
            await asyncio.sleep(_jittered_backoff(attempt))
            continue
        except Exception as exc:
            detail = _describe_exc(exc)
            yield {
                'type': 'error',
                'content': _c(f'OpenRouter lỗi: {detail}', f'OpenRouter error: {detail}'),
            }
            return
        if again:
            # the provider's Retry-After is better than a guess
            await asyncio.sleep(
                provider_wait if provider_wait is not None else _jittered_backoff(attempt)
            )


# The ChatGPT plan (provider 'openai-oauth') talks to the Codex backend with the plan's token.
CODEX_RESPONSES_URL = 'https://chatgpt.com/backend-api/codex/responses'


def _codex_input(messages) -> tuple[str, list]:
    """OpenAI-style messages as Responses API parts: (joined system instructions, input items).
    User content may hold images; they become input_text/input_image parts."""
    instructions, items = [], []
    for message in messages:
        role = message.get('role')
        body = message.get('content', '') or ''
        if role != 'system':
            items.append(
                {'type': 'message', 'role': role, 'content': vision_input.to_responses(body, role)}
            )
        else:
            instructions.append(vision_input.content_text(body))
    return '\n\n'.join(filter(None, instructions)), items


async def openai_responses_stream(
    access_token, account_id, model, messages, reasoning='off'
) -> AsyncIterator[dict]:
    """The ChatGPT plan through Codex Responses. Chatbot turns rotate across plan accounts;
    owner turns and single-account installs behave exactly as before."""
    import bot_oauth_rotation as _rotation

    async def on_account(token, account):
        def attempt(fast):
            return _openai_responses_stream_once(token, account, model, messages, reasoning, fast)

        async for event in _fast_retry('openai-oauth', fast_mode.current(), attempt):
            yield event

    async for event in _rotation.stream(on_account, access_token, account_id):
        yield event


def _codex_headers(access_token, account_id) -> dict:
    headers = {'Authorization': f'Bearer {access_token}'}
    if account_id:
        headers['chatgpt-account-id'] = account_id
    headers.update(
        {
            'OpenAI-Beta': 'responses=experimental',
            'originator': 'codex_cli_rs',
            'session_id': str(uuid.uuid4()),
            'Content-Type': 'application/json',
            'Accept': 'text/event-stream',
            'User-Agent': 'naota/0.3 (codex)',
        }
    )
    return headers


_NOT_SIGNED_IN_CHATGPT = (
    'Chưa đăng nhập ChatGPT (OAuth). Vào Models để kết nối.',
    'Not signed in to ChatGPT (OAuth). Go to Models to connect.',
)


async def _openai_responses_stream_once(
    access_token, account_id, model, messages, reasoning='off', fast=False
):
    """Chat through the ChatGPT plan (OAuth), Codex Responses backend."""
    if not access_token:
        yield _setup_error(_NOT_SIGNED_IN_CHATGPT)
        return
    instructions, items = _codex_input(messages)
    payload = {
        'model': model or 'gpt-5.5',
        'instructions': instructions,
        'input': items,
        'stream': True,
        'store': False,
    }
    if reasoning not in (None, '', 'off'):
        payload['reasoning'] = {'effort': api_effort(reasoning)}
    fast_extra = fast_mode.responses_params(fast)
    payload.update(fast_extra)
    headers = _codex_headers(access_token, account_id)
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=15.0)) as client:
            request = _observed_stream(
                client, 'POST', CODEX_RESPONSES_URL, headers=headers, json=payload
            )
            async with request as (reply, attempt_id):
                if reply.status_code != 200:
                    body_text = await _read_body(reply)
                    if fast_extra and fast_mode.refused(
                        reply.status_code, body_text, 'service_tier'
                    ):
                        yield {'type': '_fast_refused', 'detail': body_text[:160]}
                        return
                    fact = limit_learner.parse_limit_error(reply.status_code, body_text)
                    if fact:
                        limit_learner.remember('openai-oauth', model, fact)
                        yield _limit_event('ChatGPT', model, fact)
                    yield ev_loi_http(
                        'ChatGPT', reply.status_code, body_text, reply.headers, fact, cat=400
                    )
                    return
                yield {'type': 'meta', 'model': model or 'gpt-5-codex'}
                answered = False
                last_usage = None
                async for obj in _sse_objects(reply):
                    kind = obj.get('type')
                    if kind in ('response.failed', 'error', 'response.error'):
                        problem = (obj.get('response') or {}).get('error') or obj.get('error') or {}
                        yield ev_stream_error('ChatGPT', problem)
                        return
                    if kind == 'response.completed':
                        finished = obj.get('response') or {}
                        last_usage = finished.get('usage') or last_usage
                        _notify_observer(_usage_record(finished, attempt_id))
                    elif kind == 'response.output_text.delta':
                        # The plan also emits internal citation markers; a delta may hold only
                        # a fragment of one, which strip_provider_markers handles.
                        piece = strip_provider_markers(obj.get('delta') or '')
                        if piece:
                            answered = True
                            yield {'type': 'text', 'content': piece}
                if last_usage:
                    yield {
                        'type': 'usage',
                        'input': last_usage.get('input_tokens', 0),
                        'output': last_usage.get('output_tokens', 0),
                    }
                if not answered:
                    yield {
                        'type': 'error',
                        'content': _c(
                            'ChatGPT trả về rỗng. Kiểm tra gói Plus/Pro hoặc thử lại.',
                            'ChatGPT returned nothing. Check the Plus/Pro plan or try again.',
                        ),
                    }
    except Exception as exc:
        yield ev_loi_exc(_c('ChatGPT OAuth lỗi', 'ChatGPT OAuth error'), exc)


# ---- Tool loops: API and OAuth models use Naota's MCP tools through mcp_client ----


async def _call_tool_for_model(mcp_route, fn, args) -> object:
    """Run one tool whose result a model reads next. Inside `for_model()` the hub shapes a large
    connection result (stored whole, a view with a reference handed out), so the cut below has
    nothing left to cut. Other callers of call_route still get the raw result."""
    import mcp_client as _hub

    try:
        import tool_result_shaper
    except Exception:  # noqa: BLE001 - an optimisation must never block a tool call
        tool_result_shaper = None
    if tool_result_shaper is None:
        return await _hub.call_route(mcp_route, fn, args)
    with tool_result_shaper.for_model():
        return await _hub.call_route(mcp_route, fn, args)


def _clip_tool_result(result, max_chars: int = 0, head_ratio: float = 0.6, ten: str = '') -> str:
    """Shorten an oversized tool result to its head and tail with a note of what was dropped.

    The tail of an MCP result often holds totals or paging, and the note tells the model data is
    missing instead of letting it assume it saw everything. Default cap 8,000 characters; tools
    that page and trim their own output (CAT_RONG: files, terminal, search, web) get 60,000, and
    WHOLE_RESULT tools get WHOLE_RESULT_MAX. `ten` is the tool name."""
    if not max_chars:
        if ten in WHOLE_RESULT:
            max_chars = WHOLE_RESULT_MAX
        elif ten in CAT_RONG:
            max_chars = CAT_KET_QUA_CODING
        else:
            max_chars = 8000
    text = str(result)
    total = len(text)
    if total <= max_chars:
        return text
    keep_head = int(max_chars * head_ratio)
    keep_tail = max_chars - keep_head
    dropped = total - keep_head - keep_tail
    note = f'\n\n… [KẾT QUẢ TOOL BỊ CẮT - bỏ {dropped:,} ký tự giữa / tổng {total:,}] …\n\n'
    return text[:keep_head] + note + text[-keep_tail:]


def _text_parts(content):
    """The text of a message body: a string as is, or the text parts of a block list joined."""
    if not isinstance(content, list):
        return content
    kept = [
        str(block.get('text') or '')
        for block in content
        if isinstance(block, dict) and block.get('type') in ('text', 'input_text')
    ]
    return ' '.join(kept)


def _note_question(messages):
    """Store this turn's request (the latest user message, text only) for section_select, which
    picks the parts of a long skill the request needs. Skill suggestions that skill_finder may
    have put in front of the message are removed first."""
    latest = next(
        (m for m in reversed(messages or []) if isinstance(m, dict) and m.get('role') == 'user'),
        None,
    )
    if latest is None:
        return
    text = _text_parts(latest.get('content'))
    if isinstance(text, str) and text.strip():
        import skill_finder

        section_select.QUESTION.set(skill_finder.strip_suggestions(text)[-2000:])


def _clip_name(fn, args) -> str:
    """Tool name whose cut rule applies. For `naota_run_tool` it is the inner tool, so a skill
    loaded through the lazy route keeps the whole-result rule of a direct naota_use_skill."""
    inner = ''
    if fn == 'naota_run_tool' and isinstance(args, dict):
        inner = str(args.get('name') or '').strip()
    return inner or fn or ''


def _result_text_for_model(result, fn, args, reuse):
    """What the model reads for one tool result: compact JSON (more fits under the cap), then
    the usual cut, then a reference in place of an identical repeat (tool_result_reuse)."""
    name = fn or ''
    compact = tool_result_reuse.compact_json(str(result), name)
    text = _clip_tool_result(compact, ten=_clip_name(name, args))
    if reuse is None:
        return text
    return reuse.text_for(name, args, text)


def _openai_tool_specs(mcp_tools):
    """MCP tool entries as Chat Completions `tools` items."""
    specs = []
    for tool in mcp_tools:
        name = tool['fn']
        function = {
            'name': name,
            'description': (tool.get('description') or name)[:1024],
            'parameters': tool.get('schema') or {'type': 'object', 'properties': {}},
        }
        specs.append({'type': 'function', 'function': function})
    return specs


def _fold_vietnamese(text):
    """Lowercase and strip Vietnamese diacritics so intents match with or without accents."""
    decomposed = _unicodedata.normalize('NFD', str(text or '').lower())
    bare = ''.join(ch for ch in decomposed if _unicodedata.category(ch) != 'Mn')
    return bare.replace('đ', 'd')


def _last_user_text(messages):
    """Content of the latest user message ('' when there is none)."""
    for message in reversed(messages or []):
        if message.get('role') == 'user':
            return message.get('content') or ''
    return ''


# Control markers the channels put before the user's own words.
_ATTACHMENT_MARKERS = (('[File đính kèm', ']\n\n'), ('[Người dùng gửi', ']\n'))


def _schedule_intent_text(messages, max_chars=600) -> str | None:
    """The words the user actually typed in the latest message, or None when they are missing
    or too long to be a command.

    The schedule gateway runs before the model and can delete data, so it only reads short,
    direct commands: a long post may contain "all", "remind" and "schedule" without being one.
    File markers (dashboard caption, Telegram download line) are not the user's words."""
    text = vision_input.content_text(_last_user_text(messages)).strip()
    for opening, closing in _ATTACHMENT_MARKERS:
        if text.startswith(opening):
            end = text.find(closing)
            if end >= 0:
                text = text[end + len(closing) :].strip()
            break
    if text and len(text) <= max_chars:
        return text
    return None


# Accents are kept so "dừng"/"dùng", "tắt"/"tất" and "gỡ"/"gõ" stay apart.
_CANCEL_VERB = re.compile(
    r'\b(?:hủy|huỷ|huy|xóa|xoá|xoa|gỡ|go|tắt|tat|dừng|dung|bỏ|bo)\b',
    re.IGNORECASE,
)

# Polite or conversational openers allowed before the verb of a command.
_ACCENTED_LEAD = (
    r'^\s*(?:(?:naota|em|bạn|ban|ơi|oi|hãy|hay|please)\b[\s,;:!\-]*'
    r'|(?:vui\s+lòng|vui\s+long|làm\s+ơn|lam\s+on)\b[\s,;:!\-]*'
    r'|(?:giúp|giup|nhờ|nho)\s*(?:anh|em|tôi|toi|mình|minh)?\b[\s,;:!\-]*'
    r'|cho\s+(?:anh|em|tôi|toi|mình|minh)\b[\s,;:!\-]*'
    r'|(?:anh|tôi|toi|mình|minh)\s+(?:muốn|muon|cần|can)\b[\s,;:!\-]*)*'
)
_FOLDED_LEAD = (
    r'^\s*(?:(?:naota|em|ban|oi|hay|please)\b[\s,;:!\-]*'
    r'|(?:vui\s+long|lam\s+on)\b[\s,;:!\-]*'
    r'|(?:giup|nho)\s*(?:anh|em|toi|minh)?\b[\s,;:!\-]*'
    r'|cho\s+(?:anh|em|toi|minh)\b[\s,;:!\-]*'
    r'|(?:anh|toi|minh)\s+(?:muon|can)\b[\s,;:!\-]*)*'
)


def _mentions_cancel_verb(text):
    return _CANCEL_VERB.search(str(text or '')) is not None


def _leading_cancel_command(messages):
    """(user text, match) when the user's words open with a cancel verb; the match is None
    otherwise, and the text is None when there is no usable command text."""
    text = _schedule_intent_text(messages)
    if text is None:
        return None, None
    found = re.match(_ACCENTED_LEAD + _CANCEL_VERB.pattern, text, re.IGNORECASE)
    if found is None:
        return text, None
    # Unaccented "dung huy..." usually means "đừng huỷ" (do not cancel), not "dừng".
    if re.match(r'^dung\s+(?:huy|xoa|go|tat|dung|bo)\b', _fold_vietnamese(text[found.start() :])):
        return text, None
    return text, found


def _has_any(text, words) -> bool:
    return any(word in text for word in words)


_ACTION_WORDS = (
    'kiem tra', 'check', 'xem', 'doc', 'liet ke', 'tim', 'lay', 'dang chay', 'hien co', 'hom nay',
    'con ', 'tao', 'dat', 'them', 'huy', 'xoa', 'go ', 'tat', 'dung', 'bat', 'sua', 'doi',
)  # fmt: skip
_SCHEDULE_ACTION_WORDS = (
    'kiem tra', 'check', 'xem', 'doc', 'liet ke', 'tim', 'lay', 'dang chay', 'hien co', 'hom nay',
    'con ', 'tao', 'dat', 'them', 'huy', 'xoa', 'bat', 'sua', 'doi',
)  # fmt: skip
_SCHEDULE_TOPIC_WORDS = (
    'cron', 'nhac', 'nhac hen', 'nhac thuoc', 'lich thuoc', 'lich nhac', 'uong thuoc',
    'viec dinh ky', 'morning briefing', 'reminder',
)  # fmt: skip
_LIVE_SOURCE_WORDS = (
    'google', 'gmail', 'drive', 'calendar', 'keep', 'task', 'mcp', 'pos', 'don hang',
    'doanh thu', 'ton kho', 'lich dang chay', 'du lieu hien tai',
)  # fmt: skip


def _tool_requirement(messages, mcp_tools) -> str | None:
    """The tool the first round must call for a question about live data: 'naota_schedule',
    'required' (any tool), or None for a plain knowledge chat."""
    available = {tool.get('fn') for tool in mcp_tools or []}
    folded = _fold_vietnamese(_last_user_text(messages))
    command = _schedule_intent_text(messages)
    if command is not None and 'naota_schedule' in available:
        folded_command = _fold_vietnamese(command)
        acts = _has_any(folded_command, _SCHEDULE_ACTION_WORDS) or _mentions_cancel_verb(command)
        # Decided by the strict intent checks, not by the bare word "schedule": a question
        # about booking a 1-1 consultation is not forced into a tool call.
        if acts and _has_any(folded_command, _SCHEDULE_TOPIC_WORDS):
            if (
                _schedule_read_request(messages)
                or _schedule_create_request(messages)
                or _schedule_cancel_request(messages)
            ):
                return 'naota_schedule'
    wants_live = _has_any(folded, _ACTION_WORDS) and _has_any(folded, _LIVE_SOURCE_WORDS)
    return 'required' if wants_live and available else None


_ADVICE_WORDS = (
    'co nen', 'nen ', 'lieu ', 'y kien', 'the nao', 'co ok khong', 'co on khong', 'hop ly khong',
    'thay bang', 'tu van', 'booking', 'phuong an',
)  # fmt: skip
_READ_WORDS = (
    'kiem tra', 'check', 'xem', 'doc', 'liet ke', 'dang chay', 'hien co', 'hom nay', 'con ',
)  # fmt: skip
_CHANGE_WORDS = ('tao', 'dat', 'them', 'huy', 'xoa', 'bat', 'sua', 'doi')
_READ_TOPIC_WORDS = (
    'cron', 'nhac', 'lich thuoc', 'lich nhac', 'viec dinh ky', 'reminder', 'morning briefing',
    'viec gi dang chay',
)  # fmt: skip


def _schedule_read_request(messages) -> bool:
    """A read-only question about Naota's schedules, answerable without the model's tool calls."""
    command = _schedule_intent_text(messages)
    if command is None:
        return False
    folded = _fold_vietnamese(command)
    if _has_any(folded, _ADVICE_WORDS):
        return False
    changes = _has_any(folded, _CHANGE_WORDS) or _mentions_cancel_verb(command)
    return _has_any(folded, _READ_WORDS) and _has_any(folded, _READ_TOPIC_WORDS) and not changes


_CREATE_ADVICE_WORDS = (
    'co ok khong', 'co on khong', 'lieu ', 'nen ', 'thay bang', 'y kien', 'tu van 1-1',
    'tu van 1:1', 'booking', 'dat lich tu van', 'gia tri uu tien', 'hoi dap', 'phuong an',
)  # fmt: skip
_OUTSIDE_CALENDAR_WORDS = (
    'google calendar', 'outlook calendar', 'cuoc hop', 'meeting', 'su kien', 'event',
)  # fmt: skip
_TIMING_WORDS = (
    'cron', 'nhac', 'reminder', 'viec dinh ky', 'moi ', 'hang ngay', 'hang tuan', 'phut nua',
    'gio nua', 'ngay mai', 'sang mai', 'chieu mai', 'toi mai',
)  # fmt: skip


def _schedule_create_request(messages) -> bool:
    """A direct order to CREATE a Naota reminder or cron, not a conversation about booking.

    naota_schedule is Naota's own automation, unrelated to appointments or Calendar. A model may
    call the tool on its own, so this also guards every execution of the tool."""
    command = _schedule_intent_text(messages)
    if command is None:
        return False
    folded = _fold_vietnamese(command)
    if '?' in command or _has_any(folded, _CREATE_ADVICE_WORDS):
        return False
    if _has_any(folded, _OUTSIDE_CALENDAR_WORDS):
        return False
    ordered = re.match(_FOLDED_LEAD + r'(?:tao|dat|them|len\s+lich|nhac)\b', folded, re.IGNORECASE)
    time_then_remind = re.match(
        r'^\s*(?:\d{1,3}\s*(?:phut|gio)\s+nua|\d{1,2}\s*h(?:\d{1,2})?\b.*?)\s+nhac\b',
        folded,
        re.IGNORECASE,
    )
    if ordered is None and time_then_remind is None:
        return False
    # A real reminder order names a repetition or a concrete time.
    if _has_any(folded, _TIMING_WORDS):
        return True
    clock = re.search(
        r'(?:\b\d{1,2}\s*(?:h|gio|phut|ngay)\b|\bluc\s+\d{1,2}\b|\b(?:sang|trua|chieu|toi)\b)',
        folded,
    )
    return clock is not None


_CANCEL_TOPIC_WORDS = (
    'cron', 'nhac', 'lich thuoc', 'lich nhac', 'viec dinh ky', 'morning briefing', 'reminder',
    'vua bao',
)  # fmt: skip


def _schedule_cancel_request(messages) -> bool:
    """A request to cancel or delete a Naota schedule, not a question or an outside calendar.

    People often say only "huỷ lịch Làm việc tại cafe" without cron or reminder, so a standalone
    "lich" counts too; otherwise the model guessed the call and could edit reminders.json itself.
    Calendar wording (Google Calendar, meetings, events) is left to the Calendar tools."""
    text, command = _leading_cancel_command(messages)
    if text is None or command is None:
        return False
    rest = _fold_vietnamese(text[command.end() :])
    if _has_any(rest, _OUTSIDE_CALENDAR_WORDS):
        return False
    named = _has_any(rest, _CANCEL_TOPIC_WORDS) or re.search(r'\bhen\b', rest) is not None
    return named or re.search(r'\blich\b', rest) is not None


def _schedule_tool_allowed(messages, name, args) -> bool:
    """Last guard: the model may not read or change schedules just because the user said the
    word "schedule"."""
    if name != 'naota_schedule':
        return True
    op = str((args or {}).get('op') or '').strip().lower()
    checks = {
        'list': (_schedule_read_request, _schedule_create_request, _schedule_cancel_request),
        'create': (_schedule_create_request,),
        'cancel': (_schedule_cancel_request,),
    }.get(op, ())
    return any(check(messages) for check in checks)


def _schedule_block_note():
    return (
        'BỊ CHẶN: user chỉ đang hỏi hoặc thảo luận về việc đặt lịch, không yêu cầu đọc hay thay '
        'đổi lịch tự động của Naota. Hãy trả lời trực tiếp câu hỏi; không liệt kê cron/reminder '
        'và không khẳng định đã tạo, sửa hoặc huỷ lịch.'
    )


_LISTED_SCHEDULE = re.compile(r'^\s*-\s*\[([^\]]+)\]\s*(.+?)\s*$')


def _listed_schedules(result):
    """(id, name) pairs from the `- [id] name - ...` lines of naota_schedule(op=list)."""
    pairs = []
    for line in str(result or '').splitlines():
        found = _LISTED_SCHEDULE.match(line)
        if found is None:
            continue
        ident = found.group(1).strip()
        title = found.group(2).split(' - ', 1)[0].strip()
        if ident and title:
            pairs.append((ident, title))
    return pairs


_CANCEL_FILLER = frozenset(
    'anh em giup cho cai nay do vua bao di voi huy xoa go tat dung bo cron lich nhac hen viec '
    'dinh ky reminder morning briefing'.split()
)


def _pick_schedule_to_cancel(messages, list_result):
    """The id to cancel when the match is certain; None when it is ambiguous (ask instead)."""
    folded = _fold_vietnamese(_last_user_text(messages))
    pairs = _listed_schedules(list_result)
    if not pairs:
        return None
    # An id the user typed is the strongest evidence.
    for ident, _title in pairs:
        if re.search(rf'(?<![\w-]){re.escape(_fold_vietnamese(ident))}(?![\w-])', folded):
            return ident
    # With a single schedule running, "cancel this reminder" cannot be wrong.
    if len(pairs) == 1:
        return pairs[0][0]
    wanted = {w for w in re.findall(r'\w+', folded) if len(w) > 1 and w not in _CANCEL_FILLER}
    if not wanted:
        return None
    ranking = []
    for ident, title in pairs:
        folded_title = _fold_vietnamese(title)
        whole_name = bool(folded_title) and folded_title in folded
        shared = len(wanted & set(re.findall(r'\w+', folded_title)))
        ranking.append((100 if whole_name else shared, ident))
    ranking.sort(reverse=True)
    top_score, top_id = ranking[0]
    runner_up = ranking[1][0] if len(ranking) > 1 else -1
    if top_score >= 100 or (top_score >= 2 and top_score > runner_up):
        return top_id
    return None


async def schedule_cancel_gateway(messages, mcp_tools, mcp_route) -> dict | None:
    """Cancel a schedule at the gateway, so it works whether or not the model calls tools.

    Cancels only on a certain id match. With several plausible schedules the real list goes
    back, so the chat can ask which one instead of guessing."""
    if not _schedule_cancel_request(messages):
        return None
    available = {tool.get('fn') for tool in mcp_tools or []}
    # With the lazy tier on, naota_schedule sits behind naota_run_tool; call_route still reaches it.
    if not available & {'naota_schedule', 'naota_run_tool'}:
        return {
            'handled': False,
            'error': 'naota_schedule không có trong MCP của phiên',
            'calls': [],
        }
    import mcp_client as _hub

    listing = _clip_tool_result(await _hub.call_route(mcp_route, 'naota_schedule', {'op': 'list'}))
    listed_only = ['naota_schedule:list']
    if listing.startswith('ERROR:'):
        return {'handled': False, 'error': listing, 'calls': listed_only}
    if not _listed_schedules(listing):
        return {'handled': False, 'not_found': True, 'list_result': listing, 'calls': listed_only}
    target = _pick_schedule_to_cancel(messages, listing)
    if not target:
        return {
            'handled': False,
            'needs_choice': True,
            'list_result': listing,
            'calls': listed_only,
        }
    outcome = await _hub.call_route(mcp_route, 'naota_schedule', {'op': 'cancel', 'id': target})
    outcome = _clip_tool_result(outcome)
    failed = outcome.startswith('ERROR:')
    return {
        'handled': not failed,
        'error': outcome if failed else '',
        'result': outcome,
        'id': target,
        'calls': [*listed_only, 'naota_schedule:cancel'],
    }


# ---- Trimming OLD tool results in a long turn ----
# With up to 500 rounds, context becomes the limit: every round resends every tool result of the
# turn. The model needs recent results verbatim; for older ones the opening lines are enough to
# remember what was done. Once the results outgrow the budget, older ones (all but up to
# TRIM_KEEP_RECENT of the newest) are cut to their head with a note, until the total is under 60%
# of the budget, all in one go so the prompt cache does not break every round.
# NAOTA_TOOL_LOOP_BUDGET_CHARS sets the budget (default 200,000 characters, 0 turns it off).
TRIM_BUDGET_CHARS = 200_000
TRIM_KEEP_RECENT = 8
TRIM_HEAD_CHARS = 1200
_GON_DAU_HIEU = '[Naota đã rút gọn kết quả tool cũ này'


def _trim_budget() -> int:
    try:
        budget = int(os.getenv('NAOTA_TOOL_LOOP_BUDGET_CHARS', str(TRIM_BUDGET_CHARS)))
    except (TypeError, ValueError):
        budget = TRIM_BUDGET_CHARS
    return budget if budget > 0 else 0


def _tool_result_slots(conversation) -> list:
    """(holder, key) of every string tool result, oldest first, in all three formats: Chat
    Completions (role=tool), Responses (function_call_output), Anthropic (tool_result block)."""
    slots = []
    for item in conversation or []:
        if not isinstance(item, dict):
            continue
        if item.get('role') == 'tool' and isinstance(item.get('content'), str):
            slots.append((item, 'content'))
        elif item.get('type') == 'function_call_output' and isinstance(item.get('output'), str):
            slots.append((item, 'output'))
        elif item.get('role') == 'user' and isinstance(item.get('content'), list):
            slots.extend(
                (block, 'content')
                for block in item['content']
                if isinstance(block, dict)
                and block.get('type') == 'tool_result'
                and isinstance(block.get('content'), str)
            )
    return slots


def _recent_kept(slots, budget) -> int:
    """How many of the newest results stay verbatim: up to TRIM_KEEP_RECENT while they fit in
    half the budget, and never fewer than two (eight 60,000-character file reads would not fit)."""
    kept = used = 0
    for holder, key in reversed(slots):
        size = len(holder[key])
        if kept >= TRIM_KEEP_RECENT or (kept >= 2 and used + size > budget // 2):
            break
        kept += 1
        used += size
    return kept


def _gon_ket_qua_cu(conversation, budget: int | None = None) -> int:
    """Trim old tool results in place once their total exceeds the budget; returns how many."""
    if budget is None:
        budget = _trim_budget()
    if budget <= 0:
        return 0
    slots = _tool_result_slots(conversation)
    total = sum(len(holder[key]) for holder, key in slots)
    if total <= budget:
        return 0
    goal = int(budget * 0.6)
    trimmed = 0
    for holder, key in slots[: len(slots) - _recent_kept(slots, budget)]:
        if total <= goal:
            break
        original = holder[key]
        if len(original) <= 2 * TRIM_HEAD_CHARS or _GON_DAU_HIEU in original:
            continue
        # A stored result keeps its reference in its first lines: the model reads it back
        # instead of calling the source again (slow, and a tool that acts would act twice).
        if 'naota_stored_result' in original[:TRIM_HEAD_CHARS]:
            how_back = (
                'Cần lại thì đọc bằng naota_query(ref=...) với ref ở trên, đừng gọi lại tool nguồn.'
            )
        else:
            how_back = 'Cần lại thì gọi lại tool.'
        dropped = len(original) - TRIM_HEAD_CHARS
        shorter = (
            f'{original[:TRIM_HEAD_CHARS]}\n\n… {_GON_DAU_HIEU} để lượt dài không tràn ngữ '
            f'cảnh: bỏ {dropped:,} ký tự. {how_back}] …'
        )
        total -= len(original) - len(shorter)
        holder[key] = shorter
        trimmed += 1
    return trimmed


_GATE_NOTES = (
    (
        'handled',
        'result',
        'Naota gateway đã thao tác lịch bằng dữ liệu thật. Xác nhận ngắn gọn kết quả sau, không nói '
        'rằng thiếu tool:\n\n',
    ),
    (
        'not_found',
        'list_result',
        'Naota đã đọc kho lịch thật và không có lịch đang chạy để xoá. Báo đúng kết quả này, không '
        'nói thiếu tool:\n\n',
    ),
    (
        'needs_choice',
        'list_result',
        'Naota đã đọc danh sách lịch thật nhưng có nhiều mục và chưa đủ chắc chắn để xoá. Hãy hỏi '
        'user chọn đúng tên hoặc ID trong danh sách dưới đây; KHÔNG nói thiếu tool và KHÔNG xác '
        'nhận đã xoá:\n\n',
    ),
)
_LIVE_SCHEDULE_NOTE = (
    'DỮ LIỆU THẬT vừa đọc bằng naota_schedule(op=list). Trả lời dựa trên dữ liệu này, không dùng '
    'memory để thay thế:\n\n'
)
_MUST_CALL_TOOL_NOTE = (
    'Yêu cầu này cần dữ liệu đang chạy. BẮT BUỘC gọi tool được cung cấp ngay bây giờ; không trả '
    'lời từ memory, không tự nhận là không có tool.'
)


async def _cc_preflight(
    messages, mcp_tools, mcp_route, requirement, history, state
) -> AsyncIterator[dict]:
    """Schedule work done by the server before the first model round of a Chat Completions turn.

    A cancel request goes through schedule_cancel_gateway; a read-only schedule question is
    answered by dispatching naota_schedule(op=list) directly (its arguments are fully known), so
    even a model without function calling summarises real data instead of memory. Notes for the
    model go into `history`; `state.pending` drops once data is in, `state.stopped` ends the turn."""
    import mcp_client as _hub

    gate = await schedule_cancel_gateway(messages, mcp_tools, mcp_route)
    if gate:
        for call in gate.get('calls') or []:
            yield {'type': 'tool_call', 'name': call}
        if gate.get('error'):
            state.stopped = True
            yield {'type': 'error', 'content': gate['error']}
            return
        for flag, field, intro in _GATE_NOTES:
            if gate.get(flag):
                history.append({'role': 'system', 'content': intro + gate.get(field, '')})
                state.pending = False
                break
    if requirement == 'naota_schedule' and _schedule_read_request(messages):
        yield {'type': 'tool_call', 'name': 'naota_schedule'}
        listing = _clip_tool_result(
            await _hub.call_route(mcp_route, 'naota_schedule', {'op': 'list'})
        )
        if listing.startswith('ERROR:'):
            state.stopped = True
            yield {'type': 'error', 'content': listing}
            return
        history.append({'role': 'system', 'content': _LIVE_SCHEDULE_NOTE + listing})
        state.pending = False


class _PreviewRelay:
    """Passes the text of streamed rounds on as `delta` previews and keeps the collected reply.
    A blank line separates the previews of two rounds."""

    def __init__(self) -> None:
        self.any_shown = False
        self.reply = None
        self.text = ''

    async def run(self, round_events):
        self.reply, self.text = None, ''
        async for item in round_events:
            if item['type'] != 'delta':
                self.reply = item['r']
                continue
            if self.any_shown and not self.text:
                yield {'type': 'delta', 'content': '\n\n'}
            self.text += item['content']
            self.any_shown = True
            yield item


def _drop_streaming_for(key, label, reply) -> bool:
    """True (and streaming switched off for `key`) when the endpoint refused a streamed round."""
    if reply.status_code == 200 or not _refuses_streaming(reply.status_code, reply.text):
        return False
    _KHONG_STREAM_VONG.add(key)
    print(
        f'[vòng stream] {label} không nhận stream, lui về non-stream: {(reply.text or "")[:160]}',
        file=sys.stderr,
    )
    return True


def _round_wrapup(guard, calls, outputs, round_no, rounds):
    """Bookkeeping after a round of tool calls: feed the loop guard and return
    (note for the last tool result, owner messages that arrived meanwhile)."""
    guard.ghi(calls, outputs)
    nudge = guard.loi_nhac() + _nhac_sap_het(round_no, rounds)
    return nudge, steer_inbox.INBOX.take_note_current()


def _usage_event(tokens_in, tokens_out):
    if tokens_in or tokens_out:
        return {'type': 'usage', 'input': tokens_in, 'output': tokens_out}
    return None


def _quota_wait_note(seconds) -> dict:
    return {
        'type': 'tool_call',
        'name': 'naota_wait_quota',
        'content': _c(
            f'⚙ Hạn mức phút này đã đầy, chờ {seconds:.0f}s rồi thử lại...',
            f"⚙ This minute's rate limit is full, waiting {seconds:.0f}s before retrying...",
        ),
    }


def _detailed_limit_event(provider, model, fact) -> dict:
    """`_limit_event` plus how much was used, whether the window is full and the wait asked for."""
    event = _limit_event(provider, model, fact)
    tail = {k: event.pop(k) for k in ('shrink_to', 'remedy', 'raw')}
    event.update(used=fact.used, window_full=fact.window_full, retry_after=fact.retry_after)
    event.update(tail)
    return event


async def _cc_tool_loop(
    url,
    headers,
    model,
    messages,
    mcp_tools,
    mcp_route,
    reasoning_extra,
    label,
    cache_system=False,
    thinking_fallback=None,
    transport=None,
):
    """Chat Completions tool loop shared by every OpenAI-style provider.

    Yields tool_call events while tools run and the final text at the end. `cache_system`
    (OpenRouter with a Claude model) puts cache_control on the system prompt; OpenAI and Gemini
    cache on their own.

    `thinking_fallback` (DeepSeek with thinking on) holds the fields that turn thinking off. Its
    presence means `reasoning_extra` turned thinking on, so: assistant tool-call messages keep
    their reasoning_content (DeepSeek rejects a thinking request with tools without it); a turn
    that must force a tool starts with thinking off (a forced tool_choice is a 400 while
    thinking); and a 400 about thinking itself switches thinking off for the rest of the turn.

    `transport` (Muse) is an httpx transport every round goes through. Muse Gateway has no
    `tools` field, so muse.ToolTextTransport writes tools into the prompt and parses calls back,
    and this loop sees a normal endpoint. Such rounds are never streamed."""
    tools = _openai_tool_specs(mcp_tools)
    history = _or_mark_system(messages) if cache_system else list(messages)
    tokens_in = tokens_out = 0
    thinking_on = thinking_fallback is not None
    guard = _LapGuard()
    reuse = tool_result_reuse.RepeatResults()
    _note_question(messages)
    # Wait for a rate window at most once per turn; twice leaves people staring at a frozen screen.
    waited_for_window = False
    # Invented tool-call syntax: first time retry, second time drop the tools, then give up.
    syntax_slips = 0
    requirement = _tool_requirement(messages, mcp_tools)
    state = SimpleNamespace(pending=bool(requirement), stopped=False)
    if thinking_on and state.pending and tools:
        thinking_on, reasoning_extra = False, thinking_fallback
    ignored_requirement = 0
    async for event in _cc_preflight(messages, mcp_tools, mcp_route, requirement, history, state):
        yield event
    if state.stopped:
        return
    relay = _PreviewRelay()
    rounds = _max_tool_rounds()
    for round_no in range(rounds):
        _gon_ket_qua_cu(history)
        reuse.after_trim()
        payload = {'model': model, 'messages': history, 'stream': False}
        # No "tools" key at all when empty: some compatible endpoints reject an empty list, and
        # the syntax-slip rescue below relies on dropping it.
        if tools:
            payload['tools'] = tools
            if state.pending:
                forced = {'type': 'function', 'function': {'name': requirement}}
                payload['tool_choice'] = 'required' if requirement == 'required' else forced
        payload.update(reasoning_extra or {})

        async def send(body=payload):
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(180, connect=15), transport=transport
            ) as client:
                reply = await _observed_post(lambda: client.post(url, headers=headers, json=body))
                # Some compatible endpoints accept "required" but not a named tool choice.
                named = state.pending and requirement not in (None, 'required')
                if named and reply.status_code in (400, 422):
                    body['tool_choice'] = 'required'
                    reply = await _observed_post(
                        lambda: client.post(url, headers=headers, json=body)
                    )
            return reply

        # A round that forces a tool is not previewed: its text may be thrown away.
        stream_round = stream_vong_bat(label) and not state.pending and transport is None
        previewed = ''
        extra = reasoning_extra or {}
        try:
            if stream_round:
                async for event in relay.run(_stream_round(None, url, headers, payload, 'cc')):
                    yield event
                reply, previewed = relay.reply, relay.text
                if _drop_streaming_for(label, label, reply):
                    continue
            else:
                reply = await _send_round(send, label)
            if reply.status_code == 200 and extra.get('service_tier'):
                fast_mode.remember(str(label).lower(), 'on')
            if reply.status_code != 200:
                body_text = reply.text or ''
                if extra.get('service_tier') and fast_mode.refused(
                    reply.status_code, body_text, 'service_tier'
                ):
                    # Fast mode refused: drop service_tier and send the round again.
                    reasoning_extra = {k: v for k, v in extra.items() if k != 'service_tier'}
                    fast_mode.remember(str(label).lower(), 'fallback', body_text[:160])
                    continue
                if thinking_on and _thinking_rejected(reply.status_code, body_text):
                    thinking_on, reasoning_extra = False, thinking_fallback
                    for item in history:
                        if isinstance(item, dict):
                            item.pop('reasoning_content', None)
                    yield {
                        'type': 'tool_call',
                        'name': 'naota_thinking_off',
                        'content': _c(
                            f'⚙ {label} không nhận chế độ suy nghĩ cho cuộc trò chuyện này, trả lời ở chế độ thường...',
                            f'⚙ {label} refused thinking mode for this conversation, answering in normal mode...',
                        ),
                    }
                    continue
                # A weak model invented its own call syntax (Llama's "<function=name{...}"), which
                # is a one-off slip, not the user's fault or a limit. Retry as is (generation is
                # random), and if it slips again drop the tools so at least a spoken answer comes.
                if syntax_slips < 2 and _is_tool_syntax_failure(body_text):
                    syntax_slips += 1
                    if syntax_slips == 2:
                        tools = []
                        state.pending = False  # forcing a removed tool would 400 at once
                        yield {
                            'type': 'tool_call',
                            'name': 'naota_no_tools',
                            'content': _c(
                                '⚙ Model vấp cú pháp gọi công cụ, trả lời không dùng công cụ...',
                                '⚙ The model fumbled the tool-call syntax, answering without tools...',
                            ),
                        }
                    continue
                fact = limit_learner.parse_limit_error(reply.status_code, body_text)
                if fact:
                    limit_learner.remember(label, model, fact)
                    # A full window is not fixed by shrinking: this request already fits, the
                    # earlier ones just have not expired. Waiting the few seconds the provider
                    # named and answering beats an error.
                    if not waited_for_window and fact.remedy == 'wait' and fact.retry_after:
                        if fact.retry_after <= _WINDOW_WAIT_MAX:
                            waited_for_window = True
                            yield _quota_wait_note(fact.retry_after)
                            await asyncio.sleep(fact.retry_after + 0.5)
                            continue
                    yield _detailed_limit_event(label, model, fact)
                yield ev_loi_http(label, reply.status_code, body_text, reply.headers, fact)
                return
            data = reply.json()
        except Exception as exc:
            yield ev_loi_exc(_c(f'{label} lỗi', f'{label} error'), exc)
            return
        counts = data.get('usage') or {}  # every round counts, tool rounds included
        tokens_in += counts.get('prompt_tokens', 0) or 0
        tokens_out += counts.get('completion_tokens', 0) or 0
        answer = (data.get('choices') or [{}])[0].get('message') or {}
        calls = answer.get('tool_calls') or []
        if calls:
            state.pending = False
            turn = {
                'role': 'assistant',
                'content': answer.get('content') or '',
                'tool_calls': calls,
            }
            if thinking_on and answer.get('reasoning_content'):
                turn['reasoning_content'] = answer['reasoning_content']
            history.append(turn)
            for call in calls:
                function = call.get('function')
                name = (function or {}).get('name')
                args, args_error = tool_args_repair.parse_tool_arguments(
                    (function or {}).get('arguments')
                )
                if isinstance(function, dict):
                    # keep valid JSON in the history; strict APIs reject the next request otherwise
                    function['arguments'] = tool_args_repair.wire_arguments(
                        function.get('arguments'), args
                    )
                if args_error:
                    history.append(
                        {'role': 'tool', 'tool_call_id': call.get('id'), 'content': args_error}
                    )
                    continue
                if _schedule_tool_allowed(messages, name, args):
                    yield {'type': 'tool_call', 'name': name, 'input': args}
                    result = await _call_tool_for_model(mcp_route, name, args)
                else:
                    result = _schedule_block_note()
                text = _result_text_for_model(result, name, args, reuse)
                history.append({'role': 'tool', 'tool_call_id': call.get('id'), 'content': text})
                reuse.remember(name, args, history[-1], 'content')
            signature = [
                (
                    (c.get('function') or {}).get('name'),
                    (c.get('function') or {}).get('arguments') or '',
                )
                for c in calls
            ]
            outputs = [item.get('content') for item in history[-len(calls) :]]
            nudge, steer = _round_wrapup(guard, signature, outputs, round_no, rounds)
            # appended to the last tool result: the one place the model surely reads next
            history[-1]['content'] += nudge
            if steer:
                history[-1]['content'] += steer
            if guard.ket():
                usage = _usage_event(tokens_in, tokens_out)
                if usage:
                    yield usage
                yield {'type': 'text', 'content': _loi_ket_vong()}
                return
            continue
        if state.pending:
            ignored_requirement += 1
            if ignored_requirement < 2:
                history.append({'role': 'system', 'content': _MUST_CALL_TOOL_NOTE})
                continue
            yield {
                'type': 'error',
                'content': _c(
                    f"{label} model '{model}' đã bỏ qua tool bắt buộc nên Naota không dùng câu trả lời "
                    'có nguy cơ bịa dữ liệu. Hãy chọn model có hỗ trợ tool/function calling.',
                    f"{label} model '{model}' skipped a required tool, so Naota did not use an answer "
                    'that risks made-up data. Pick a model that supports tool/function calling.',
                ),
            }
            return
        usage = _usage_event(tokens_in, tokens_out)
        if usage:
            yield usage
        reply_text = answer.get('content') or ''
        if reply_text:
            # streamed: already shown piece by piece where `delta` is understood
            yield {
                'type': 'text',
                'content': reply_text,
                'streamed': bool(previewed) and previewed == reply_text,
            }
        elif answer.get('reasoning') or answer.get('reasoning_content'):
            yield _thought_without_answer(label)
        else:
            yield {
                'type': 'error',
                'content': _c(f'{label} trả về rỗng.', f'{label} returned nothing.'),
            }
        return
    yield {'type': 'text', 'content': _het_vong_msg()}


# ---- Round limits of the API tool loops (Claude Code and Codex run their own loops) ----
# One round is one model call plus the tools it asked for. The real danger is a model stuck
# repeating the SAME calls, which _LapGuard catches early; the round cap is only a distant net.
# Two caps, by who the turn works for:
#   - the owner (every owner chat, the Coding page, and background tasks, loops, workflows,
#     teams): 500 by default, 1 to 2000, 0 means no cap (only _LapGuard remains). Set with
#     NAOTA_MAX_TOOL_ROUNDS_CODING (old name kept for machines that already set it). An owner who
#     plugs in an API key must get real work done, as with the CLI engines, which have no cap.
#   - a bot talking to customers and any turn of unknown owner: 30, clamped to 1-120, set with
#     NAOTA_MAX_TOOL_ROUNDS. Strangers must not make Naota burn hundreds of rounds.
# The flag is switched on by `chay_trong_phien_coding`: main.py for owner chats, aux_engine for
# background work with tools.
_OWNER_TURN: contextvars.ContextVar = contextvars.ContextVar('naota_phien_coding', default=False)
OWNER_ROUNDS_DEFAULT = 500
OWNER_ROUNDS_MAX = 2000
KHONG_TRAN = 1_000_000  # owner cap set to 0: the loop ends only when the model finishes or _LapGuard stops it
CAT_KET_QUA_CODING = 60_000
CAT_RONG = frozenset(
    {
        'naota_read_file',
        'naota_terminal',
        'naota_process',
        'naota_search_files',
        'naota_edit_file',
        'naota_web_fetch',
        'naota_web_search',
        'naota_run_command',
        'naota_query',  # pages by whole records and honours max_chars (tool_result_tools)
        'naota_wiki',  # cuts its own answer to max_chars and says what it left out (wiki_recall)
    }
)
# Adapted from Hermes Agent (MIT, Nous Research): tools/results.py, where skill_view is never
# spilled to a preview. A loaded skill reaches the model whole, because the middle of a long
# skill holds its templates and rules. The hub already caps a skill at 60,000 characters plus
# its base line; WHOLE_RESULT_MAX is only a net for a section load, which the hub does not cap.
WHOLE_RESULT = frozenset({'naota_use_skill'})
WHOLE_RESULT_MAX = 100_000
# With this many rounds left the model is told to wrap up, so the turn ends with a summary.
ROUNDS_LEFT_NUDGE = 10


def _env_int(name, fallback):
    try:
        return int(os.getenv(name, str(fallback)))
    except (TypeError, ValueError):
        return None


def _max_tool_rounds():
    """Round cap of the current turn (see the note above)."""
    if not _OWNER_TURN.get():
        wanted = _env_int('NAOTA_MAX_TOOL_ROUNDS', 30)
        # clamped: 0 would run no tool at all, a huge value defeats the cap
        return 30 if wanted is None else min(max(wanted, 1), 120)
    wanted = _env_int('NAOTA_MAX_TOOL_ROUNDS_CODING', OWNER_ROUNDS_DEFAULT)
    if wanted is None:
        return OWNER_ROUNDS_DEFAULT
    return KHONG_TRAN if wanted <= 0 else min(wanted, OWNER_ROUNDS_MAX)


def _nhac_sap_het(vong, tong):
    """Note added to a tool result when exactly ROUNDS_LEFT_NUDGE rounds remain; '' otherwise."""
    if tong > 2 * ROUNDS_LEFT_NUDGE and tong - vong - 1 == ROUNDS_LEFT_NUDGE:
        return (
            f'\n\n⚠ [Naota] Lượt này chỉ còn {ROUNDS_LEFT_NUDGE} vòng gọi tool. Chốt việc: làm nốt '
            'bước quan trọng nhất, rồi trả lời người dùng bằng bản tóm tắt đã làm gì, còn gì dở, và '
            'bước tiếp theo nên là gì.'
        )
    return ''


async def chay_trong_phien_coding(tao_gen) -> AsyncIterator[dict]:
    """Wrap a tool-loop generator so every round inside counts as owner work (owner round cap,
    see `_max_tool_rounds`). The name dates from when only the Coding page used it.

    The flag is set inside the generator body, so it follows the task that iterates it and is
    reset when the turn ends instead of leaking into the next turn on the same WebSocket."""
    token = _OWNER_TURN.set(True)
    try:
        inner = tao_gen()
        if asyncio.iscoroutine(inner):
            inner = await inner
        async for event in inner:
            yield event
    finally:
        try:
            _OWNER_TURN.reset(token)
        except ValueError:  # cleaned up in another context: the flag dies with that context
            pass


def _het_vong_msg():
    """What to say when the round cap is reached, including what the person can do about it."""
    used = _max_tool_rounds()
    opening_vi = (
        f'\n\n⚠ Đã chạy hết {used} vòng gọi tool cho lượt này nên phải dừng, câu trả lời ở trên '
        'có thể còn dở. Cách xử lý: '
    )
    opening_en = (
        f'\n\n⚠ All {used} tool-call rounds for this turn were used, so it had to stop; the answer '
        'above may be incomplete. To fix: '
    )
    if _OWNER_TURN.get():
        return _c(
            opening_vi + 'nhắn "làm tiếp" để Naota chạy nốt phần còn lại, hoặc nâng trần bằng biến '
            f'môi trường NAOTA_MAX_TOOL_ROUNDS_CODING (tối đa {OWNER_ROUNDS_MAX}, đặt 0 là không '
            'giới hạn) rồi khởi động lại Naota.',
            opening_en + 'reply "continue" so Naota finishes the rest, or raise the limit with the '
            f'environment variable NAOTA_MAX_TOOL_ROUNDS_CODING (up to {OWNER_ROUNDS_MAX}, 0 means '
            'no limit) and restart Naota.',
        )
    return _c(
        opening_vi + 'chia nhỏ yêu cầu thành từng bước, hoặc nâng trần bằng biến môi trường '
        'NAOTA_MAX_TOOL_ROUNDS (tối đa 120) rồi khởi động lại Naota.',
        opening_en + 'split the request into steps, or raise the limit with the environment '
        'variable NAOTA_MAX_TOOL_ROUNDS (up to 120) and restart Naota.',
    )


class _LapGuard(object):
    """Stops a model that is stuck calling the same tools with the same arguments round after
    round, which is what a round cap was meant to catch, but without punishing real multi-step work.

    Each round with tool calls reports `ghi(calls, results)`: calls as (tool name, argument text)
    pairs, results in the same order (optional). On the NHAC-th identical round `loi_nhac()` gives
    a note to append to the last tool result (the one place the model surely reads, valid in all
    three formats); on the DUNG-th, `ket()` turns True and the loop ends with `_loi_ket_vong()`.

    Only exact consecutive repeats count, so read-edit-read of one file is never caught. Two more
    cases matter since owner turns may run 500 rounds:
      - polling with progress: the same call with a CHANGING result (a render job's status) is
        waiting on real work; it is not counted toward DUNG, but stops after DUNG_THAM_DO in a row;
      - rotation: A, B, A, B (or a cycle of three) with unchanged results, CHU_KY_LAP times over."""

    NHAC = 3  # third identical round: a note goes into the tool result
    DUNG = 5  # fifth identical round: the turn stops
    DUNG_THAM_DO = 30  # longest run of identical calls whose result keeps changing
    CHU_KY_LAP = 4  # repetitions of a 2- or 3-round cycle (results included) that mean stuck

    def __init__(self) -> None:
        self.lap = self.tham_do = 0
        self._last_call = None
        self._last_result = None
        self._trail = []

    @staticmethod
    def _digest(results) -> str:
        if results is None:
            return ''
        joined = '\x00'.join(map(str, results))
        return _sha1(joined.encode('utf-8', 'replace')).hexdigest()

    def ghi(self, calls, ket_qua=None):
        signature = json.dumps(
            sorted((str(name), str(args)) for name, args in calls), ensure_ascii=False
        )
        digest = self._digest(ket_qua)
        if signature != self._last_call:
            self.lap, self.tham_do = 1, 0
        elif ket_qua is not None and self._last_result is not None and digest != self._last_result:
            # same call, new result: polling something that is still running
            self.lap = 1
            self.tham_do += 1
        else:
            self.lap += 1
        self._last_call = signature
        self._last_result = None if ket_qua is None else digest
        self._trail = (self._trail + [f'{signature}|{digest}'])[-12:]

    def _rotating(self) -> bool:
        for period in (2, 3):
            span = period * self.CHU_KY_LAP
            if len(self._trail) < span:
                continue
            window = self._trail[-span:]
            pattern = window[:period]
            if len(set(pattern)) > 1 and window == pattern * self.CHU_KY_LAP:
                return True
        return False

    def loi_nhac(self):
        if self.tham_do == self.DUNG_THAM_DO - 5:
            return (
                f'\n\n⚠ [Naota] Bạn đã gọi lại đúng lời gọi này {self.tham_do} lần để chờ một việc '
                'đang chạy. Nếu việc còn lâu, hãy chuyển nó chạy nền (naota_job op=then) rồi trả lời '
                'người dùng thay vì ngồi chờ tiếp.'
            )
        if self.lap == self.NHAC:
            return (
                f'\n\n⚠ [Naota] Bạn vừa gọi đúng tool này với đúng tham số này {self.NHAC} vòng '
                'liên tiếp - kết quả sẽ không đổi. ĐỪNG gọi lại nữa: trả lời ngay bằng dữ liệu '
                'đã có, hoặc đổi tham số nếu thật sự cần dữ liệu khác.'
            )
        return ''

    def ket(self):
        if self.lap >= self.DUNG or self.tham_do >= self.DUNG_THAM_DO:
            return True
        return self._rotating()


def _loi_ket_vong():
    return _c(
        '\n\n⚠ Model cứ gọi lại cùng tool với cùng tham số mà không tiến triển (kẹt vòng lặp) nên '
        'Naota dừng lượt này để không đốt token vô ích. Câu trả lời ở trên có thể còn dở - nhắn '
        '"làm tiếp", nói rõ hơn yêu cầu, hoặc đổi model ở trang Models.',
        '\n\n⚠ The model kept calling the same tool with the same arguments without making '
        'progress (stuck in a loop), so Naota stopped this turn to avoid burning tokens. The answer '
        'above may be incomplete - reply "continue", state the request more clearly, or switch '
        'model on the Models page.',
    )


def _effort_if(reasoning, takes_it) -> dict:
    """reasoning_effort for an OpenAI-style payload when a level is set and the model takes it."""
    if reasoning in (None, '', 'off') or not takes_it:
        return {}
    return {'reasoning_effort': api_effort(reasoning)}


async def openai_chat_with_mcp(
    api_key, model, messages, reasoning, mcp_tools, mcp_route
) -> AsyncIterator[dict]:
    """OpenAI with the MCP tool loop."""
    extra = _effort_if(reasoning, _openai_is_reasoning(model))
    extra.update(fast_mode.compat_params('openai', fast_mode.current()))
    yield {'type': 'meta', 'model': model}
    loop = _cc_tool_loop(
        OPENAI_URL,
        _bearer_headers(api_key),
        model or 'gpt-4o-mini',
        messages,
        mcp_tools,
        mcp_route,
        extra,
        'OpenAI',
    )
    async for event in loop:
        yield event


async def groq_chat_with_mcp(
    api_key, model, messages, reasoning, mcp_tools, mcp_route
) -> AsyncIterator[dict]:
    """Groq with the MCP tool loop: the full Naota toolkit, like OpenAI and Gemini."""
    extra = _effort_if(reasoning, _groq_is_reasoning(model))
    yield {'type': 'meta', 'model': model}
    loop = _cc_tool_loop(
        GROQ_URL,
        _bearer_headers(api_key),
        model or GROQ_DEFAULT_MODEL,
        messages,
        mcp_tools,
        mcp_route,
        extra,
        'Groq',
    )
    async for event in loop:
        yield event


async def deepseek_chat_with_mcp(
    api_key, model, messages, reasoning, mcp_tools, mcp_route
) -> AsyncIterator[dict]:
    """DeepSeek with the MCP tool loop. DeepSeek thinks by default, so 'off' is sent explicitly;
    with thinking on, the loop gets `thinking_fallback` for DeepSeek's thinking-mode rules."""
    extra = _deepseek_thinking(reasoning)
    fallback = dict(_DEEPSEEK_THINKING_OFF) if extra != _DEEPSEEK_THINKING_OFF else None
    yield {'type': 'meta', 'model': model}
    loop = _cc_tool_loop(
        DEEPSEEK_URL,
        _bearer_headers(api_key),
        model or DEEPSEEK_DEFAULT_MODEL,
        messages,
        mcp_tools,
        mcp_route,
        extra,
        'DeepSeek',
        thinking_fallback=fallback,
    )
    async for event in loop:
        yield event


async def ollama_chat_with_mcp(
    api_key, model, messages, reasoning, mcp_tools, mcp_route
) -> AsyncIterator[dict]:
    """Ollama Cloud with the MCP tool loop, for models that call tools (gpt-oss, qwen3-coder...)."""
    yield {'type': 'meta', 'model': model}
    loop = _cc_tool_loop(
        OLLAMA_URL, _bearer_headers(api_key), model, messages, mcp_tools, mcp_route, {}, 'Ollama'
    )
    async for event in loop:
        yield event


async def gemini_chat_with_mcp(
    api_key, model, messages, reasoning, mcp_tools, mcp_route
) -> AsyncIterator[dict]:
    """Google Gemini (OpenAI-compatible endpoint) with the MCP tool loop."""
    extra = _effort_if(reasoning, _gemini_is_reasoning(model))
    extra.update(fast_mode.compat_params('gemini', fast_mode.current()))
    yield {'type': 'meta', 'model': model}
    loop = _cc_tool_loop(
        GEMINI_URL,
        _bearer_headers(api_key),
        model or 'gemini-2.5-flash',
        messages,
        mcp_tools,
        mcp_route,
        extra,
        'Gemini',
    )
    async for event in loop:
        yield event


async def openrouter_chat_with_mcp(
    api_key, model, messages, reasoning, mcp_tools, mcp_route
) -> AsyncIterator[dict]:
    """OpenRouter with the MCP tool loop; Claude models get their system prompt cached."""
    extra = (
        {} if reasoning in (None, '', 'off') else {'reasoning': {'effort': api_effort(reasoning)}}
    )
    extra.update(fast_mode.compat_params('openrouter', fast_mode.current()))
    yield {'type': 'meta', 'model': model}
    loop = _cc_tool_loop(
        OPENROUTER_URL,
        {**_bearer_headers(api_key), **_OPENROUTER_EXTRA_HEADERS},
        model or 'openai/gpt-4o-mini',
        messages,
        mcp_tools,
        mcp_route,
        extra,
        'OpenRouter',
        cache_system=_is_claude_model(model),
    )
    async for event in loop:
        yield event


async def responses_with_mcp(
    access_token, account_id, model, messages, reasoning, mcp_tools, mcp_route
):
    """ChatGPT plan tool loop; bot turns rotate plan accounts, the hub's permissions are kept."""
    import bot_oauth_rotation as _rotation

    async def on_account(token, account):
        loop = _responses_with_mcp_account(
            token, account, model, messages, reasoning, mcp_tools, mcp_route
        )
        async for event in loop:
            yield event

    async for event in _rotation.stream(on_account, access_token, account_id):
        yield event


def _dedupe_calls(output):
    """Output items with repeated function calls (same call id) removed, so no tool runs twice."""
    seen = set()
    kept = []
    for item in output:
        call_id = (
            item.get('call_id') or item.get('id') if item.get('type') == 'function_call' else None
        )
        if call_id:
            if call_id in seen:
                continue
            seen.add(call_id)
        kept.append(item)
    return kept


def _responses_text(output) -> str:
    """Answer text of a Responses output: the text parts of its message items."""
    pieces = []
    for item in output:
        if item.get('type') != 'message':
            continue
        pieces.extend(
            part.get('text', '')
            for part in item.get('content') or []
            if part.get('type') in ('output_text', 'text')
        )
    return ''.join(pieces)


async def _responses_with_mcp_account(
    access_token, account_id, model, messages, reasoning, mcp_tools, mcp_route
):
    """The ChatGPT plan (Codex Responses API) with MCP tools, on one account.

    The Codex backend may answer a tool request with nothing at all; callers must treat an
    empty result as a real outcome with a fallback, not as a rare event."""
    if not access_token:
        yield {
            'type': 'error',
            'content': _c('Chưa đăng nhập ChatGPT (OAuth).', 'Not signed in to ChatGPT (OAuth).'),
        }
        return
    tools = [{'type': 'function', **spec['function']} for spec in _openai_tool_specs(mcp_tools)]
    instructions, items = _codex_input(messages)
    headers = _codex_headers(access_token, account_id)
    model = model or 'gpt-5-codex'
    fast_extra = fast_mode.responses_params(fast_mode.current())
    yield {'type': 'meta', 'model': model}
    async with httpx.AsyncClient(timeout=httpx.Timeout(180, connect=15)) as client:
        tokens_in = tokens_out = 0
        guard = _LapGuard()
        reuse = tool_result_reuse.RepeatResults()
        _note_question(messages)
        rounds = _max_tool_rounds()
        for round_no in range(rounds):
            _gon_ket_qua_cu(items)
            reuse.after_trim()
            # The Codex backend only streams: read the SSE and take response.completed.output.
            payload = {
                'model': model,
                'instructions': instructions,
                'input': items,
                'tools': tools,
                'stream': True,
                'store': False,
            }
            if reasoning not in (None, '', 'off'):
                payload['reasoning'] = {'effort': api_effort(reasoning)}
            payload.update(fast_extra)
            output = []
            round_text = ''
            by_item = {}
            completed = False
            try:
                request = _observed_stream(
                    client, 'POST', CODEX_RESPONSES_URL, headers=headers, json=payload
                )
                async with request as (reply, attempt_id):
                    if reply.status_code != 200:
                        body_text = await _read_body(reply)
                        if fast_extra and fast_mode.refused(
                            reply.status_code, body_text, 'service_tier'
                        ):
                            fast_extra = {}  # Fast mode refused: send the round again without it
                            fast_mode.remember('openai-oauth', 'fallback', body_text[:160])
                            continue
                        fact = limit_learner.parse_limit_error(reply.status_code, body_text)
                        if fact:
                            limit_learner.remember('openai-oauth', model, fact)
                            yield _limit_event('ChatGPT', model, fact)
                        yield ev_loi_http(
                            'ChatGPT', reply.status_code, body_text, reply.headers, fact
                        )
                        return
                    if fast_extra:
                        fast_mode.remember('openai-oauth', 'on')
                    async for obj in _sse_objects(reply):
                        kind = obj.get('type')
                        if kind in ('response.failed', 'error', 'response.error'):
                            problem = (
                                (obj.get('response') or {}).get('error') or obj.get('error') or {}
                            )
                            yield ev_stream_error('ChatGPT', problem)
                            return
                        if kind == 'response.output_text.delta':
                            # the backend emits citation markers on this path too
                            round_text += strip_provider_markers(obj.get('delta') or '')
                        elif kind == 'response.output_item.done':
                            item = obj.get('item') or {}
                            if isinstance(item, dict) and item.get('type'):
                                key = (
                                    item.get('id') or item.get('call_id') or obj.get('output_index')
                                )
                                if key is not None:
                                    by_item[key] = item
                        elif kind == 'response.completed':
                            completed = True
                            finished = obj.get('response') or {}
                            output = finished.get('output') or []
                            counts = finished.get('usage') or {}
                            _notify_observer(_usage_record(finished, attempt_id))
                            tokens_in += counts.get('input_tokens', 0) or 0
                            tokens_out += counts.get('output_tokens', 0) or 0
            except Exception as exc:
                yield ev_loi_exc(_c('ChatGPT lỗi', 'ChatGPT error'), exc)
                return
            if not completed:
                # A cut stream is the classic passing failure; thu_lai_khi_tam_thoi reruns the
                # turn only while nothing (text or tool call) has gone out, so no tool runs twice.
                yield {
                    'type': 'error',
                    'tam_thoi': True,
                    'content': _c(
                        'ChatGPT: luồng phản hồi chưa hoàn tất.',
                        'ChatGPT: response stream did not complete.',
                    ),
                }
                return
            if not output:
                # Fall back to the items streamed one by one. A streamed reasoning item has no
                # encrypted content (not requested, store is off) and may be rejected as input.
                output = [
                    item
                    for item in by_item.values()
                    if item.get('type') != 'reasoning' or item.get('encrypted_content')
                ]
            output = _dedupe_calls(output)
            calls = [item for item in output if item.get('type') == 'function_call']
            if not calls:
                usage = _usage_event(tokens_in, tokens_out)
                if usage:
                    yield usage
                answer = _responses_text(output) or round_text
                if answer:
                    yield {'type': 'text', 'content': answer}
                else:
                    yield {
                        'type': 'error',
                        'content': _c(
                            'ChatGPT trả về rỗng (backend Codex có thể chưa hỗ trợ tool).',
                            'ChatGPT returned nothing (the Codex backend may not support tools yet).',
                        ),
                    }
                return
            items.extend(
                item
                for item in output
                if item.get('type') in ('message', 'function_call', 'reasoning')
            )
            for call in calls:
                name = call.get('name')
                args, args_error = tool_args_repair.parse_tool_arguments(call.get('arguments'))
                # keep valid JSON in the history; the API rejects the next request otherwise
                call['arguments'] = tool_args_repair.wire_arguments(call.get('arguments'), args)
                if args_error:
                    items.append(
                        {
                            'type': 'function_call_output',
                            'call_id': call.get('call_id'),
                            'output': args_error,
                        }
                    )
                    continue
                if _schedule_tool_allowed(messages, name, args):
                    yield {'type': 'tool_call', 'name': name, 'input': args}
                    result = await _call_tool_for_model(mcp_route, name, args)
                else:
                    result = _schedule_block_note()
                text = _result_text_for_model(result, name, args, reuse)
                items.append(
                    {'type': 'function_call_output', 'call_id': call.get('call_id'), 'output': text}
                )
                reuse.remember(name or '', args, items[-1], 'output')
            signature = [(call.get('name'), call.get('arguments') or '') for call in calls]
            outputs = [item.get('output') for item in items[-len(calls) :]]
            nudge, steer = _round_wrapup(guard, signature, outputs, round_no, rounds)
            items[-1]['output'] += nudge
            if steer:
                items[-1]['output'] += steer
            if guard.ket():
                usage = _usage_event(tokens_in, tokens_out)
                if usage:
                    yield usage
                yield {'type': 'text', 'content': _loi_ket_vong()}
                return
        yield {'type': 'text', 'content': _het_vong_msg()}


async def anthropic_compat_chat_with_mcp(
    api_key, model, messages, reasoning, mcp_tools, mcp_route
) -> AsyncIterator[dict]:
    """Tool loop of provider 'anthropic-compat': the Anthropic loop sent to the owner's gateway.
    Kept as its own name so callers and tests can tell the two providers apart."""
    loop = anthropic_chat_with_mcp(
        api_key, model, messages, reasoning, mcp_tools, mcp_route, compat=True
    )
    async for event in loop:
        yield event


def _anthropic_tool_specs(mcp_tools):
    """MCP tools as Messages API tools; the last one carries cache_control (the list is a stable
    prefix, caching it once is enough)."""
    specs = [
        {
            'name': tool['fn'],
            'description': (tool.get('description') or tool['fn'])[:1024],
            'input_schema': tool.get('schema') or {'type': 'object', 'properties': {}},
        }
        for tool in mcp_tools
    ]
    if specs:
        specs[-1]['cache_control'] = {'type': 'ephemeral'}
    return specs


async def anthropic_chat_with_mcp(
    api_key, model, messages, reasoning, mcp_tools, mcp_route, compat=False
):
    """Anthropic Messages API with the MCP tool loop; yields meta, tool_call, text and error
    events like the other loops.

    Takes an API key only, for the same reason as `anthropic_stream`; the Claude Code plan runs
    its tool loop in the real Claude Code engine (`main._claude_sub_stream_tools`)."""
    system_text, turns = _anthropic_conversation(messages, keep_empty=True)
    headers = anthropic_headers(api_key, compat)
    if compat:
        url, label, provider = anthropic_compat_url(), 'Anthropic Compatible', 'anthropic-compat'
    else:
        url, label, provider = ANTHROPIC_URL, 'Anthropic', 'anthropic'
    tools = _anthropic_tool_specs(mcp_tools)
    yield {'type': 'meta', 'model': model}
    thinking = _anthropic_reasoning(model, reasoning)
    fast_headers, fast_body = fast_mode.anthropic_params(
        model or 'claude-sonnet-4-6', fast_mode.current()
    )
    if compat:
        fast_headers, fast_body = {}, {}  # an Anthropic beta header that a reseller may reject
    async with httpx.AsyncClient(timeout=httpx.Timeout(180, connect=15)) as client:
        tokens_in = tokens_out = 0
        guard = _LapGuard()
        reuse = tool_result_reuse.RepeatResults()
        _note_question(messages)
        relay = _PreviewRelay()
        rounds = _max_tool_rounds()
        for round_no in range(rounds):
            _gon_ket_qua_cu(turns)
            reuse.after_trim()
            # Caching without mutation (system rebuilt each round, the last turn tagged on a
            # copy), so markers never pile up: at most three breakpoints, the API allows four.
            payload = {
                'model': model or 'claude-sonnet-4-6',
                'max_tokens': 4096,
                'messages': _anthropic_mark_last(turns),
                'tools': tools,
                'stream': False,
            }
            payload.update(thinking or {})
            payload.update(fast_body)
            if system_text:
                payload['system'] = [
                    {'type': 'text', 'text': system_text, 'cache_control': {'type': 'ephemeral'}}
                ]
            round_headers = {**headers, **fast_headers}
            if provider not in _THINKING_BINDING_OFF:
                round_headers = _with_beta(
                    round_headers, _anthropic_thinking_binding(payload, model, compat)
                )
            previewed = ''
            try:
                if stream_vong_bat(provider):
                    stream = _stream_round(client, url, round_headers, payload, 'anthropic')
                    async for event in relay.run(stream):
                        yield event
                    reply, previewed = relay.reply, relay.text
                    if _drop_streaming_for(provider, label, reply):
                        continue
                else:

                    def send(sent_headers=round_headers, body=payload):
                        return _observed_post(
                            lambda: client.post(url, headers=sent_headers, json=body)
                        )

                    reply = await _send_round(send, label)
            except Exception as exc:
                yield ev_loi_exc(_c(f'{label} lỗi', f'{label} error'), exc)
                return
            body_text = reply.text or ''
            if fast_body and fast_mode.refused(reply.status_code, body_text, 'speed'):
                fast_headers, fast_body = (
                    {},
                    {},
                )  # Fast mode refused: send the round again without it
                fast_mode.remember('anthropic-api', 'fallback', body_text[:160])
                continue
            if fast_body and reply.status_code == 200:
                fast_mode.remember('anthropic-api', 'on')
            asked_binding = 'block_binding' in json.dumps(payload.get('thinking') or {})
            if (
                provider not in _THINKING_BINDING_OFF
                and asked_binding
                and _binding_refused(reply.status_code, reply.text)
            ):
                _THINKING_BINDING_OFF.add(
                    provider
                )  # no drop_block on this endpoint: resend without it
                print(
                    f'[thinking] {label} refused block_binding, continuing without it: {body_text[:160]}',
                    file=sys.stderr,
                )
                continue
            if _thinking_bound_elsewhere(reply.status_code, reply.text) and _strip_thinking(turns):
                continue  # a thinking block no longer matches its history: all dropped, round resent
            if thinking and reply.status_code == 400 and 'thinking' in body_text.lower():
                thinking = {}  # thinking does not fit this payload or these tools: resend without it
                continue
            if reply.status_code != 200:
                for event in _http_failure_events(
                    label, provider, model, reply.status_code, body_text, reply.headers
                ):
                    yield event
                return
            try:
                data = reply.json()
            except Exception:
                yield {
                    'type': 'error',
                    'content': _c(
                        f'{label} trả về không phải JSON.', f'{label} did not return JSON.'
                    ),
                }
                return
            counts = data.get('usage') or {}  # every round counts
            tokens_in += sum(
                counts.get(k) or 0
                for k in ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens')
            )
            tokens_out += counts.get('output_tokens') or 0
            blocks = data.get('content') or []
            uses = [block for block in blocks if block.get('type') == 'tool_use']
            if not uses or data.get('stop_reason') != 'tool_use':
                usage = _usage_event(tokens_in, tokens_out)
                if usage:
                    yield usage
                answer = ''.join(
                    block.get('text', '') for block in blocks if block.get('type') == 'text'
                )
                if answer:
                    yield {
                        'type': 'text',
                        'content': answer,
                        'streamed': bool(previewed) and previewed == answer,
                    }
                else:
                    yield {
                        'type': 'error',
                        'content': _c(
                            f'{label} trả về rỗng. Thử model khác trong Models.',
                            f'{label} returned nothing. Try another model in Models.',
                        ),
                    }
                return
            # the blocks go back unchanged (thinking included), as the API requires after tool_use
            turns.append({'role': 'assistant', 'content': blocks})
            results = []
            for use in uses:
                name = use.get('name')
                args = use.get('input') or {}
                if _schedule_tool_allowed(messages, name, args):
                    yield {'type': 'tool_call', 'name': name, 'input': args}
                    outcome = await _call_tool_for_model(mcp_route, name, args)
                else:
                    outcome = _schedule_block_note()
                text = _result_text_for_model(outcome, name, args, reuse)
                results.append(
                    {'type': 'tool_result', 'tool_use_id': use.get('id'), 'content': text}
                )
                reuse.remember(name or '', args, results[-1], 'content')
            signature = [
                (
                    use.get('name'),
                    json.dumps(use.get('input') or {}, sort_keys=True, ensure_ascii=False),
                )
                for use in uses
            ]
            nudge, steer = _round_wrapup(
                guard, signature, [r.get('content') for r in results], round_no, rounds
            )
            results[-1]['content'] += nudge
            if steer:
                results.append({'type': 'text', 'text': steer})
            turns.append({'role': 'user', 'content': results})
            if guard.ket():
                usage = _usage_event(tokens_in, tokens_out)
                if usage:
                    yield usage
                yield {'type': 'text', 'content': _loi_ket_vong()}
                return
        yield {'type': 'text', 'content': _het_vong_msg()}
