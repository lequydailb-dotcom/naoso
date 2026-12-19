"""Plain verdicts on what a send to another person or chat actually did.

The incident: a customer bot was asked to forward a customer's details to a staff member and told
the customer it "could not pass them on", yet nothing showed a failed send, and the owner's own
attempt from their chat went through moments later. The model had guessed from a raw tool result
(a JSON blob, a long error, or an empty reply).

Every tool that delivers a message somewhere (Zalo `zalo_send_*`, a connector's `send_message`,
`send_email`, `forward_*`; a "typing..." signal is not a message) therefore ends what the model
reads with one actionable line:

    `DELIVERY: sent - message id <id>.`
    `DELIVERY: failed - <reason from the tool>. Nothing was delivered.`
    `DELIVERY: unknown - <why>. It may or may not have arrived...`

Rules: `sent` requires proof (a message id or an explicit success flag). A timeout is `unknown`,
never `failed`, because the message may have left; a result proving nothing either way is
`unknown` as well. The line is only appended when a model is the reader
(`tool_result_shaper.audience() == "model"`); internal callers, the permission guard and plugin
hooks still see the untouched result. Bot prompts include `PROMPT_RULE`, which tells the bot to
claim a failure only after `failed` and a success only after `sent`.

During a dedicated bot's turn the outcome is also remembered here (in memory, bounded) so the turn
can attach it to the bot's reply in the inbox through `take`, showing the owner what was passed on.
"""

from __future__ import annotations

import contextlib
import json
import re
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

SENT = 'sent'
FAILED = 'failed'
UNKNOWN = 'unknown'
STATUSES = (SENT, FAILED, UNKNOWN)

MAX_KEPT = 200  # outcomes remembered for bot turns, across all bots
MAX_PER_TURN = 10  # outcomes attached to a single reply
REASON_LIMIT = 200

_SEND_WORDS = frozenset(('send', 'forward'))
_NOT_A_MESSAGE = frozenset(('typing', 'seen'))
_TIMEOUT = re.compile(r'timed?\s?out|deadline exceeded|không phản hồi sau', re.I)
_CAMEL_BOUNDARY = re.compile(r'([a-z0-9])([A-Z])')
_NON_WORD = re.compile(r'[^a-z0-9]+')
_ID_KEYS = ('messageId', 'msgId', 'message_id', 'msg_id', 'globalMsgId', 'id')
_TO_KEYS = tuple(
    'threadId thread_id chatId chat_id groupId group_id to recipient recipient_id userId user_id '
    'email'.split()
)
_ERROR_PREFIX = 'ERROR:'
_NO_ID_REASON = 'the platform did not confirm the message (no message id)'
_UNCONFIRMED_REASON = (
    'the tool returned no message id and no success flag, so delivery is not confirmed'
)

# Rule appended to the prompt of every dedicated bot (chatbot_runtime).
PROMPT_RULE = (
    '\n## Passing something on\n\nA tool that sends to another person or chat ends its result with a '
    'line `DELIVERY: sent`, `DELIVERY: failed` or\n`DELIVERY: unknown`. Tell the customer something '
    'was passed on only after `DELIVERY: sent`. Tell them it did not go\nthrough only after '
    '`DELIVERY: failed`. After `DELIVERY: unknown`, say neither and do not send it again. Never '
    'claim a\nsend you did not make, and never claim a failure no tool reported.\n'
)

# A route's tool call: takes the arguments, resolves to the tool result.
_AsyncCall = Callable[[Any], Awaitable[Any]]

_store_lock = threading.Lock()
_recent: deque = deque(maxlen=MAX_KEPT)


def is_send_tool(name: object) -> bool:
    """Whether a tool name says it delivers a message to someone's chat or inbox."""
    snake = _CAMEL_BOUNDARY.sub(r'\1_\2', str(name or '')).lower()
    words = {part for part in _NON_WORD.split(snake) if part}
    if words & _NOT_A_MESSAGE:
        return False
    return bool(words & _SEND_WORDS)


def _as_text(result: Any) -> str:
    if isinstance(result, str):
        return result
    return json.dumps(result, ensure_ascii=False, default=str)


def _decode(text: str) -> Any:
    """JSON of the whole text, else of the outermost {...} inside it, else None."""
    attempts = [text]
    first, last = text.find('{'), text.rfind('}')
    if 0 <= first < last:
        attempts.append(text[first : last + 1])
    for candidate in attempts:
        with contextlib.suppress(ValueError):
            return json.loads(candidate)
    return None


def _squash(text: Any) -> str:
    collapsed = ' '.join(str(text or '').split())
    return collapsed[:REASON_LIMIT]


def _scalar_text(value: Any) -> str:
    """A non-empty string or number as stripped text; '' for anything else (bools included)."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return ''
    return str(value).strip()


def _find_message_id(data: Any, depth: int = 0) -> str:
    """The first message id found in a result, looking at most three levels deep."""
    if depth > 2 or not isinstance(data, (dict, list)):
        return ''
    nested = data[:5] if isinstance(data, list) else []
    if isinstance(data, dict):
        direct = next((t for t in (_scalar_text(data.get(k)) for k in _ID_KEYS) if t), '')
        if direct:
            return direct[:80]
        nested = [v for v in data.values() if isinstance(v, (dict, list))]
    deeper = (_find_message_id(child, depth + 1) for child in nested)
    return next((hit for hit in deeper if hit), '')


def _verdict(status: str, reason: str = '', message_id: str = '') -> dict:
    return {'status': status, 'message_id': message_id, 'reason': reason}


def _timeout_or_failed(reason_source: str) -> str:
    return UNKNOWN if _TIMEOUT.search(reason_source) else FAILED


def outcome(result: Any) -> dict[str, str]:
    """Classify one send tool result as {"status", "message_id", "reason"}."""
    raw = str(_as_text(result) or '').strip()
    if raw.startswith(_ERROR_PREFIX):
        return _verdict(_timeout_or_failed(raw), _squash(raw[len(_ERROR_PREFIX) :]))

    data = _decode(raw) if raw else None
    if not isinstance(data, dict):
        return _verdict(UNKNOWN, _UNCONFIRMED_REASON)

    success, ok = data.get('success'), data.get('ok')
    confirmed = success is True or ok is True
    explicit_no = success is False or ok is False
    if explicit_no or (data.get('error') and not confirmed):
        detail = data.get('error') or data.get('message') or data.get('description') or 'refused'
        reason = _squash(detail)
        return _verdict(_timeout_or_failed(reason), reason)
    if success is True and 'messageId' in data and not data.get('messageId'):
        # naota-zalo reports success but Zalo handed back no message id, so Zalo never confirmed it
        # (the bot's own reply path reads it the same way, see channels/zalo_personal.py).
        return _verdict(FAILED, _NO_ID_REASON)
    found_id = _find_message_id(data)
    if found_id or confirmed:
        return _verdict(SENT, '', found_id)
    return _verdict(UNKNOWN, _UNCONFIRMED_REASON)


def line(o: dict[str, str]) -> str:
    """The single DELIVERY line a model reads under the result."""
    status = o.get('status')
    if status == SENT:
        ident = o.get('message_id')
        return f'DELIVERY: sent - message id {ident}.' if ident else 'DELIVERY: sent.'
    if status == FAILED:
        why = o.get('reason') or 'refused'
        return f'DELIVERY: failed - {why}. Nothing was delivered.'
    why = o.get('reason') or 'no confirmation'
    return (
        f'DELIVERY: unknown - {why}. It may or may not have arrived: do not report it as failed '
        'or as delivered, and do not send it again.'
    )


def recipient(args: object) -> str:
    """Who a send was addressed to, from the usual argument names; '' when none is given."""
    given = args if isinstance(args, dict) else {}
    for key in _TO_KEYS:
        target = _scalar_text(given.get(key))
        if target:
            return target[:120]
    return ''


def _remember(tool: str, args: Any, o: dict) -> None:
    """Remember the outcome for the bot turn that made the call; outside a bot turn, do nothing."""
    try:
        import turn_context

        context = turn_context.current() or {}
    except Exception:  # noqa: BLE001 - bookkeeping must never cost the send its result
        context = {}
    bot_id = str(context.get('bot_id') or '')
    if not bot_id:
        return
    record = dict(
        at=time.time(),
        bot_id=bot_id,
        chat_id=str(context.get('chat_id') or ''),
        status=o['status'],
        tool=str(tool or '')[:80],
        to=recipient(args),
        message_id=o.get('message_id') or '',
        reason=o.get('reason') or '',
    )
    with _store_lock:
        _recent.append(record)


_PUBLIC_FIELDS = ('status', 'tool', 'to', 'message_id', 'reason')


def take(bot_id: Any, chat_id: Any, since: float) -> list[dict]:
    """Remove and return the sends of a bot turn in `chat_id` since `since`, oldest first."""
    bot, chat = str(bot_id or ''), str(chat_id or '')

    def matches(rec: dict) -> bool:
        return rec['bot_id'] == bot and rec['chat_id'] == chat and rec['at'] >= since

    with _store_lock:
        picked = [rec for rec in _recent if matches(rec)]
        kept = [rec for rec in _recent if not matches(rec)]
        _recent.clear()
        _recent.extend(kept)
    trimmed = [{field: rec[field] for field in _PUBLIC_FIELDS} for rec in picked]
    return trimmed[-MAX_PER_TURN:]


def attach(tool: str, args: Any, result: Any) -> Any:
    """`result` followed by its DELIVERY line. Never raises; on any error the result comes back as is."""
    try:
        verdict = outcome(result)
        _remember(tool, args, verdict)
        return _as_text(result) + '\n\n' + line(verdict)
    except Exception:  # noqa: BLE001
        return result


def _model_is_reading() -> bool:
    try:
        import tool_result_shaper

        return tool_result_shaper.audience() == 'model'
    except Exception:  # noqa: BLE001
        return False


def wrap(call: _AsyncCall, tool: str) -> _AsyncCall:
    """Wrap a route's `call` so a model reader gets the receipt and every other reader does not."""

    async def with_receipt(args):
        raw = await call(args)
        return attach(tool, args, raw) if _model_is_reading() else raw

    return with_receipt
