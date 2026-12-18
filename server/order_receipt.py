"""Orders a customer bot really placed in a POS during a chat, kept for that customer's profile.

The customer profile (customer_profile.py) is written from the chat text, so "Đã mua" there is what the chat SAID:
a customer saying "I'll take two" or a bot saying "order created" reads the same as an order that exists. The one
proof that an order exists is the POS answering an order-creating tool with the order's id. So when a bot's turn calls
such a tool (a connection or plugin tool whose name says create + order: `create_order`, `pos_create_order`,
`createOrder`, `orders_add`), the outcome is noted here, and the turn hands the confirmed ones to the customer's profile
(`customer_profile.add_orders`) as one dated line each: the order id, what was ordered, the total.

What it never does:

  - It never changes what the tool returns: the bot reads the POS answer exactly as before.
  - It keeps nothing outside a dedicated bot's turn (the owner's own chat, a background job, a Kanban task).
  - It records only an order the POS confirmed with an id. A refusal, an error, a timeout or an answer without an id is
    left out: the profile must never say a customer bought something that may not exist.

Orders the bot LOOKED UP (radar weapon 1, part C): a customer who bought at the counter or on another channel has
orders in the POS that no bot placed. When a bot's turn calls a tool that reads orders (`list_orders`, `search_orders`,
`getOrders`, `orders_find`), each order in the answer that carries an id and a phone number is noted too, as kind
"found". The customer's profile then takes only those whose phone is the customer's own (`customer_profile.add_orders`
compares it with the phone the chat holds and the phones written in the profile), so a search that also returns other
people's orders never puts a stranger's order in this customer's profile. An order without a phone is never kept: it
cannot be told apart from someone else's.

Memory only and bounded, the same way send_receipt.py keeps sends for the turn that made them.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections import deque
from typing import Any, Awaitable, Callable, List

MAX_KEPT = 100  # outcomes held for bot turns, all bots together
MAX_PER_TURN = 5  # orders one turn may hand on
ITEMS_MAX = 3  # items named in one order line, the rest become "..."
TEXT_MAX = 60  # one item name, one order id, one total

_ORDER_WORDS = frozenset({'order', 'orders', 'invoice', 'invoices', 'bill', 'bills'})
_CREATE_WORDS = frozenset({'create', 'add', 'place', 'new', 'submit', 'make', 'insert', 'post'})
_NOT_AN_ORDER = frozenset(
    {
        'draft',
        'cart',
        'quote',
        'quotation',
        'note',
        'comment',
        'tag',
        'tags',
        'status',
        'item',
        'items',
        'line',
        'lines',
        'payment',
        'refund',
        'return',
        'cancel',
        'shipment',
    }
)
_ORDER_ID_KEYS = (
    'order_code',
    'orderCode',
    'order_number',
    'orderNumber',
    'display_id',
    'displayId',
    'order_id',
    'orderId',
)
_PLAIN_ID_KEYS = (
    'code',
    'number',
    'id',
)  # also an API's status code ({"code": 200, "data": {...}}): inner block first
_TOTAL_KEYS = (
    'total_price',
    'totalPrice',
    'total_amount',
    'totalAmount',
    'grand_total',
    'grandTotal',
    'total',
    'amount',
    'cod',
)
_NEST_KEYS = ('order', 'data', 'result', 'invoice')
_LIST_KEYS = ('items', 'line_items', 'lineItems', 'order_items', 'orderItems', 'products', 'lines')
_NAME_KEYS = ('name', 'product_name', 'productName', 'title', 'variation_name', 'product', 'sku')
_QTY_KEYS = ('quantity', 'qty', 'count')

_LOOKUP_WORDS = frozenset(
    {'get', 'list', 'search', 'find', 'lookup', 'query', 'fetch', 'history', 'show', 'read'}
)
_NOT_A_LOOKUP = frozenset(
    {
        'status',
        'statuses',
        'count',
        'stats',
        'statistics',
        'report',
        'summary',
        'tag',
        'tags',
        'note',
        'notes',
        'source',
        'sources',
        'item',
        'items',
        'line',
        'lines',
    }
)
_PHONE_KEYS = (
    'phone',
    'phone_number',
    'phoneNumber',
    'customer_phone',
    'customerPhone',
    'bill_phone_number',
    'billPhoneNumber',
    'receiver_phone',
    'receiverPhone',
    'recipient_phone',
    'shipping_phone',
    'mobile',
    'tel',
)
_PHONE_NEST = (
    'customer',
    'shipping_address',
    'shippingAddress',
    'billing_address',
    'billingAddress',
    'receiver',
    'recipient',
    'buyer',
    'contact',
    'address',
)
_DATE_KEYS = (
    'created_at',
    'createdAt',
    'inserted_at',
    'insertedAt',
    'order_date',
    'orderDate',
    'created',
    'date',
    'time',
)
_ORDER_LIST_KEYS = ('orders', 'data', 'results', 'result', 'items', 'records', 'list', 'rows')
MAX_FOUND = 20  # orders noted from one lookup answer

_lock = threading.Lock()
_kept: deque = deque(maxlen=MAX_KEPT)


def _words(name: Any) -> set:
    s = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', str(name or ''))
    return set(w for w in re.split(r'[^a-z0-9]+', s.lower()) if w)


def is_order_tool(name: Any) -> bool:
    """True for a tool that creates an order, judged by the words of its name (create/add/place... + order/invoice)."""
    words = _words(name)
    return (
        bool(words & _ORDER_WORDS) and bool(words & _CREATE_WORDS) and not (words & _NOT_AN_ORDER)
    )


def is_order_lookup_tool(name: Any) -> bool:
    """True for a tool that reads orders (get/list/search/find... + order), judged by the words of its name. A tool
    that creates an order or reads only a status, a count or a report is not one."""
    words = _words(name)
    return (
        bool(words & _ORDER_WORDS)
        and bool(words & _LOOKUP_WORDS)
        and not (words & _CREATE_WORDS)
        and not (words & _NOT_AN_ORDER)
        and not (words & _NOT_A_LOOKUP)
    )


def phone_key(value: Any) -> str:
    """The last nine digits of a phone number, so 0912345678, +84 912 345 678 and 84912345678 compare equal; "" for
    anything shorter than nine digits."""
    d = re.sub(r'\D', '', str(value or ''))
    return d[-9:] if len(d) >= 9 else ''


def _phone(order: dict) -> str:
    """The phone number on an order: its own phone key, else one in its customer/shipping/billing block."""
    for k in _PHONE_KEYS:
        if _scalar(order.get(k)) and phone_key(order.get(k)):
            return _short(order.get(k))
    for k in _PHONE_NEST:
        v = order.get(k)
        if isinstance(v, dict):
            for kk in _PHONE_KEYS:
                if _scalar(v.get(kk)) and phone_key(v.get(kk)):
                    return _short(v.get(kk))
    return ''


def _when(order: dict) -> float:
    """When the order was made, from its date field (epoch seconds or milliseconds, or an ISO date), else 0."""
    for k in _DATE_KEYS:
        v = order.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            return float(v) / 1000 if v > 1e11 else float(v)
        if isinstance(v, str) and v.strip():
            t = v.strip()
            if re.fullmatch(r'\d{9,13}', t):
                n = float(t)
                return n / 1000 if n > 1e11 else n
            m = re.match(r'(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}))?', t)
            if m:
                try:
                    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
                    hh, mm = int(m.group(4) or 12), int(m.group(5) or 0)
                    return time.mktime((y, mo, d, hh, mm, 0, 0, 0, -1))
                except (ValueError, OverflowError):
                    return 0.0
    return 0.0


def _order_rows(data: Any, depth: int = 0) -> list:
    """The order objects in a lookup answer: a bare list, or the list under orders/data/results... (two levels)."""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if not isinstance(data, dict) or depth > 2:
        return []
    for k in _ORDER_LIST_KEYS:
        v = data.get(k)
        if isinstance(v, list) and v and isinstance(v[0], dict):
            return [x for x in v if isinstance(x, dict)]
        if isinstance(v, dict):
            rows = _order_rows(v, depth + 1)
            if rows:
                return rows
    if isinstance(data.get('order'), dict):
        return [data['order']]
    return [data] if (order_id(data) and _phone(data)) else []


def found_orders(result: Any) -> List[dict]:
    """The orders in an order-lookup answer that carry an id and a phone: `[{"order_id", "total", "items", "phone",
    "at"}]` (`at` = when the order was made, 0 when the answer does not say). At most `MAX_FOUND`."""
    text = (
        result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
    )
    s = str(text or '').strip()
    if not s or s.startswith('ERROR:'):
        return []
    data = _parsed(s)
    if isinstance(data, dict) and (data.get('success') is False or data.get('ok') is False):
        return []
    out = []
    for row in _order_rows(data):
        oid = _first(row, _ORDER_ID_KEYS) or next(
            (_short(row[k]) for k in _PLAIN_ID_KEYS if _scalar(row.get(k))), ''
        )
        phone = _phone(row)
        if not oid or not phone:
            continue
        out.append(
            {
                'order_id': oid,
                'total': _total(
                    next((_short(row[k]) for k in _TOTAL_KEYS if _scalar(row.get(k))), '')
                ),
                'items': items_of(row),
                'phone': phone,
                'at': _when(row),
            }
        )
        if len(out) >= MAX_FOUND:
            break
    return out


def _parsed(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        pass
    a, b = text.find('{'), text.rfind('}')
    if 0 <= a < b:
        try:
            return json.loads(text[a : b + 1])
        except ValueError:
            return None
    return None


def _short(value: Any) -> str:
    return ' '.join(str(value or '').split())[:TEXT_MAX]


def _scalar(v: Any) -> bool:
    return isinstance(v, (str, int, float)) and not isinstance(v, bool) and str(v).strip() != ''


def _first(data: Any, keys, depth: int = 0, inner_first: bool = False) -> str:
    """The first of `keys` with a plain value, in `data` or in its order/data/result block (two levels at most).
    `inner_first`: look in the inner block before `data` itself."""
    if not isinstance(data, dict) or depth > 2:
        return ''

    def own() -> str:
        for k in keys:
            if _scalar(data.get(k)):
                return _short(data.get(k))
        return ''

    found = '' if inner_first else own()
    if found:
        return found
    for k in _NEST_KEYS:
        v = data.get(k)
        if isinstance(v, list) and v and isinstance(v[0], dict):
            v = v[0]
        found = _first(v, keys, depth + 1, inner_first)
        if found:
            return found
    return own() if inner_first else ''


def order_id(data: Any) -> str:
    """The order's id in a POS answer: an order-named key anywhere first, then a plain id/code/number, inner block first."""
    return _first(data, _ORDER_ID_KEYS) or _first(data, _PLAIN_ID_KEYS, inner_first=True)


def _total(value: str) -> str:
    """A total as people read it: 450000 -> "450.000"; anything that is not a plain number stays as it was."""
    s = str(value or '').strip()
    if re.fullmatch(r'\d+(?:\.0+)?', s):
        return f'{int(float(s)):,}'.replace(',', '.')
    return s


def items_of(args: Any) -> str:
    """What was ordered, from the tool's arguments: "2 x Áo khoác, 1 x Mũ, ..." or "" when the arguments name nothing."""
    if not isinstance(args, dict):
        return ''
    rows = None
    for k in _LIST_KEYS:
        if isinstance(args.get(k), list):
            rows = args[k]
            break
    if rows is None and isinstance(args.get('order'), dict):
        return items_of(args['order'])
    out = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        name = next((_short(row[k]) for k in _NAME_KEYS if _scalar(row.get(k))), '')
        if not name:
            continue
        qty = next((_short(row[k]) for k in _QTY_KEYS if _scalar(row.get(k))), '')
        out.append(f'{qty} x {name}' if qty else name)
    more = len(out) > ITEMS_MAX
    text = ', '.join(out[:ITEMS_MAX])
    return text + (', ...' if more else '')


def outcome(args: Any, result: Any) -> dict:
    """`{"ok": bool, "order_id", "total", "items"}` of one order-creating call. `ok` only when the POS answered with
    an order id and no sign of refusal."""
    text = (
        result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
    )
    s = str(text or '').strip()
    none = {'ok': False, 'order_id': '', 'total': '', 'items': ''}
    if not s or s.startswith('ERROR:'):
        return none
    data = _parsed(s)
    if isinstance(data, list) and data and isinstance(data[0], dict):
        data = data[0]
    if not isinstance(data, dict):
        return none
    if (
        data.get('success') is False
        or data.get('ok') is False
        or (
            bool(data.get('error') or data.get('errors'))
            and data.get('success') is not True
            and data.get('ok') is not True
        )
    ):
        return none
    oid = order_id(data)
    if not oid:
        return none
    return {
        'ok': True,
        'order_id': oid,
        'total': _total(_first(data, _TOTAL_KEYS, inner_first=True)),
        'items': items_of(args),
    }


def _turn() -> dict:
    try:
        import turn_context

        return turn_context.current() or {}
    except Exception:  # noqa: BLE001 - the record must never cost the order its result
        return {}


def _note(tool: str, args: Any, result: Any) -> None:
    """Keep a confirmed order for the bot turn that placed it (nothing is kept outside a bot's turn)."""
    turn = _turn()
    bot = str(turn.get('bot_id') or '')
    if not bot:
        return
    o = outcome(args, result)
    if not o['ok']:
        return
    with _lock:
        _kept.append(
            {
                'at': time.time(),
                'bot_id': bot,
                'chat_id': str(turn.get('chat_id') or ''),
                'tool': str(tool or '')[:80],
                'order_id': o['order_id'],
                'total': o['total'],
                'items': o['items'],
                'kind': 'created',
                'phone': '',
                'made_at': 0.0,
            }
        )


def _note_found(tool: str, result: Any) -> None:
    """Keep the orders a bot's turn looked up (each with its phone, matched to the customer later)."""
    turn = _turn()
    bot = str(turn.get('bot_id') or '')
    if not bot:
        return
    found = found_orders(result)
    if not found:
        return
    now = time.time()
    with _lock:
        for o in found:
            _kept.append(
                {
                    'at': now,
                    'bot_id': bot,
                    'chat_id': str(turn.get('chat_id') or ''),
                    'tool': str(tool or '')[:80],
                    'order_id': o['order_id'],
                    'total': o['total'],
                    'items': o['items'],
                    'kind': 'found',
                    'phone': o['phone'],
                    'made_at': o['at'],
                }
            )


def take(bot_id: Any, chat_id: Any, since: float) -> List[dict]:
    """The orders a bot's turn placed in `chat_id` since `since`, oldest first, and forget them."""
    bot, chat = str(bot_id or ''), str(chat_id or '')
    out, rest = [], []
    with _lock:
        for e in _kept:
            if e['bot_id'] == bot and e['chat_id'] == chat and e['at'] >= since:
                out.append(
                    {
                        k: e[k]
                        for k in (
                            'at',
                            'tool',
                            'order_id',
                            'total',
                            'items',
                            'kind',
                            'phone',
                            'made_at',
                        )
                    }
                )
            else:
                rest.append(e)
        _kept.clear()
        _kept.extend(rest)
    created = [o for o in out if o['kind'] == 'created'][-MAX_PER_TURN:]
    return created + [o for o in out if o['kind'] == 'found'][-MAX_FOUND:]


def wrap(call: Callable[[Any], Awaitable[Any]], tool: str) -> Callable[[Any], Awaitable[Any]]:
    """A route's `call` that notes a confirmed order. The result goes back untouched."""

    async def _call(args):
        result = await call(args)
        try:
            _note(tool, args, result)
        except Exception:  # noqa: BLE001
            pass
        return result

    return _call


def wrap_lookup(
    call: Callable[[Any], Awaitable[Any]], tool: str
) -> Callable[[Any], Awaitable[Any]]:
    """A route's `call` that notes the orders an order-lookup tool returned. The result goes back untouched."""

    async def _call(args):
        result = await call(args)
        try:
            _note_found(tool, result)
        except Exception:  # noqa: BLE001
            pass
        return result

    return _call
