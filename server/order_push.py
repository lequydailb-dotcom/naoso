"""Push an approved draft order to the shop's POS, when the POS lets Naota create orders.

Radar weapon 2, part B (13/12/2026). Part A (order_draft.py) fills a draft order from a chat and the owner approves it;
the owner then still had to copy it into the POS by hand. Now, when one of the brain's connections (or plugins) has an
order-creating tool (`create_order`, `pos_create_order`, `orders_add`, judged by `order_receipt.is_order_tool`), the
Info panel shows "Đẩy sang POS": the owner sees exactly what the POS will get, then taps "Gửi sang POS".

How the draft becomes the tool's arguments: every POS names its fields differently, so the tool's own input schema is
read and each property is matched by the words of its name (`customer_name`, `bill_phone_number`, `shipping_address`,
`items[].quantity`...). Code does this, not a model: nothing is guessed. A field the schema REQUIRES that the draft
cannot fill (a product id, a province id, a shop id) stops the push and is named to the owner, instead of sending a
half order the POS would refuse or, worse, accept wrong.

What it never does:
  - It never runs by itself: one tool call per "Gửi sang POS" tap, after the owner saw the preview.
  - It never pushes a draft that is not approved, and never pushes the same draft twice once the POS gave an order id.
  - It never sends anything to the customer.
  - An answer that does not say clearly yes or no (the call broke, the POS answered without an order id) is told to
    the owner as "check the POS before sending again", never as success.

An order the POS confirmed with an id goes into the customer's profile the same way an order the bot placed does
(`customer_profile.add_orders`, line "Đơn đã tạo trên POS"), and onto the draft as `pos` so the panel shows its id.
"""

from __future__ import annotations

import json
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import conversations
import order_draft
import order_receipt

MAX_DEPTH = 2  # objects inside objects the mapping walks into (customer.address.phone)
DETAIL_MAX = 300  # the POS answer shown to the owner when it refused

_PHONE_W = frozenset({'phone', 'mobile', 'tel', 'telephone', 'cellphone'})
_NOTE_W = frozenset({'note', 'notes', 'comment', 'comments', 'remark', 'remarks', 'memo'})
_ITEMS_W = frozenset({'items', 'item', 'products', 'product', 'lines', 'line', 'details', 'skus'})
_QTY_W = frozenset({'quantity', 'qty', 'count', 'quantities'})
_NOT_ADDRESS_W = frozenset({'email', 'mail', 'ip', 'mac', 'wallet', 'web', 'url'})
_NOT_PERSON_W = frozenset(
    {
        'product',
        'item',
        'shop',
        'store',
        'sku',
        'variation',
        'variant',
        'brand',
        'category',
        'tag',
        'file',
        'page',
        'user',
        'username',
        'warehouse',
        'carrier',
        'partner',
        'company',
        'seller',
        'staff',
        'employee',
        'source',
        'channel',
        'promotion',
        'coupon',
    }
)
_PERSON_W = frozenset({'customer', 'receiver', 'recipient', 'buyer', 'consignee'})
_ITEM_NAME_W = frozenset({'name', 'title', 'product', 'description', 'label'})

_busy: set = set()


def _words(key: Any) -> set:
    return order_receipt._words(key)


def _type(prop: Any) -> str:
    """The JSON type of a schema property ("" when unknown); a list of types takes its first non-null one."""
    if not isinstance(prop, dict):
        return ''
    t = prop.get('type')
    if isinstance(t, list):
        t = next((x for x in t if x != 'null'), '')
    if not t and isinstance(prop.get('properties'), dict):
        return 'object'
    if not t and isinstance(prop.get('items'), dict):
        return 'array'
    return str(t or '')


def _role(key: str, prop: Any) -> str:
    """What a top-level or nested property of the order is: name, phone, address, note, items, object or ""."""
    w = _words(key)
    typ = _type(prop)
    if typ == 'array':
        return 'items' if w & _ITEMS_W else ''
    if typ == 'object':
        return 'object'
    if typ not in ('', 'string'):
        return ''
    if w & _PHONE_W:
        return 'phone'
    if any(x.startswith('address') or x == 'addr' for x in w) and not (w & _NOT_ADDRESS_W):
        return 'address'
    if w & _NOTE_W:
        return 'note'
    if ('name' in w or 'fullname' in w or w <= _PERSON_W) and not (w & _NOT_PERSON_W):
        return 'name'
    return ''


def _fits(prop: Any, value: Any) -> bool:
    """False when the schema lists the allowed values and this one is not among them."""
    enum = prop.get('enum') if isinstance(prop, dict) else None
    return not (isinstance(enum, list) and enum and value not in enum)


def _number(prop: Any, n: int) -> Any:
    return str(n) if _type(prop) == 'string' else n


def _item_args(item: dict, schema: Any, path: str, missing: List[str]) -> Any:
    """One order line in the shape the tool wants: an object of name + quantity, or a plain "2 x Áo" string."""
    name, qty = str(item.get('name') or ''), int(item.get('qty') or 1)
    typ = _type(schema)
    if typ == 'string':
        return f'{qty} x {name}'
    props = schema.get('properties') if isinstance(schema, dict) else None
    if not isinstance(props, dict) or not props:
        return {'name': name, 'quantity': qty}
    out, named = {}, False
    for key, prop in props.items():
        w = _words(key)
        if w & _QTY_W and _type(prop) in ('integer', 'number', 'string', ''):
            out[key] = _number(prop, qty)
        elif (
            not named
            and w & _ITEM_NAME_W
            and _type(prop) in ('string', '')
            and not (w & {'id', 'code', 'sku', 'barcode'})
            and _fits(prop, name)
        ):
            out[key] = name
            named = True
    for key in schema.get('required') or []:
        if key not in out:
            missing.append(f'{path}[].{key}')
    return out


def _fill(
    schema: Any,
    values: Dict[str, str],
    items: List[dict],
    path: str,
    depth: int,
    missing: List[str],
    used: set,
) -> dict:
    """The tool's arguments for one object of its schema. `used` collects the roles placed (to know items got in)."""
    props = schema.get('properties') if isinstance(schema, dict) else None
    out: Dict[str, Any] = {}
    if not isinstance(props, dict):
        return out
    for key, prop in props.items():
        role = _role(key, prop)
        where = f'{path}.{key}' if path else key
        if role == 'object':
            if depth >= MAX_DEPTH:
                continue
            sub_missing: List[str] = []
            sub = _fill(prop, values, items, where, depth + 1, sub_missing, used)
            if sub:
                out[key] = sub
                missing.extend(sub_missing)
            elif key in (schema.get('required') or []):
                missing.extend(sub_missing or [where])
        elif role == 'items':
            if items:
                rows = [_item_args(it, prop.get('items') or {}, where, []) for it in items]
                row_missing: List[str] = []
                _item_args(items[0], prop.get('items') or {}, where, row_missing)
                missing.extend(row_missing)
                out[key] = rows
                used.add('items')
        elif role and values.get(role) and _fits(prop, values[role]):
            out[key] = values[role]
            used.add(role)
    for key in schema.get('required') or []:
        where = f'{path}.{key}' if path else key
        if key not in out and not any(
            m == where or m.startswith((where + '.', where + '[')) for m in missing
        ):
            missing.append(where)
    return out


def draft_values(draft: dict) -> Tuple[Dict[str, str], List[dict]]:
    """The draft's field values (name, phone, address, note) and items [{name, qty}], blanks left out."""
    fields = (draft or {}).get('fields') or {}
    values = {k: str((fields.get(k) or {}).get('value') or '').strip() for k in order_draft.FIELDS}
    values = {k: v for k, v in values.items() if v}
    items = [
        {'name': str(it.get('name') or '').strip(), 'qty': int(it.get('qty') or 1)}
        for it in (draft or {}).get('items') or []
        if isinstance(it, dict) and str(it.get('name') or '').strip()
    ]
    return values, items


def build_args(draft: dict, schema: Any) -> Tuple[dict, List[str]]:
    """The order-creating tool's arguments from an approved draft, and the required fields the draft cannot fill
    (empty when it can be sent). A schema with no field for the items cannot take the order: "items" is missing."""
    values, items = draft_values(draft)
    missing: List[str] = []
    used: set = set()
    args = _fill(schema if isinstance(schema, dict) else {}, values, items, '', 0, missing, used)
    if 'items' not in used:
        missing.insert(0, 'items')
    return args, list(dict.fromkeys(missing))


def pos_tools(specs: Any) -> List[dict]:
    """The order-creating tools among the hub's tool specs, as [{"fn", "description", "schema"}]."""
    out = []
    for t in specs or []:
        if isinstance(t, dict) and order_receipt.is_order_tool(t.get('fn')):
            out.append(
                {
                    'fn': str(t['fn']),
                    'description': str(t.get('description') or '')[:300],
                    'schema': t.get('schema') if isinstance(t.get('schema'), dict) else {},
                }
            )
    return out


def rows_of(args: Any, path: str = '') -> List[dict]:
    """The arguments as flat rows [{"key", "value"}] for the owner's preview."""
    out = []
    if isinstance(args, dict):
        for k, v in args.items():
            out += rows_of(v, f'{path}.{k}' if path else str(k))
    elif isinstance(args, list):
        for i, v in enumerate(args):
            out += rows_of(v, f'{path}[{i + 1}]')
    else:
        out.append({'key': path, 'value': str(args)})
    return out


def _pick(tools: List[dict], name: str) -> Optional[dict]:
    if name:
        return next((t for t in tools if t['fn'] == name), None)
    return tools[0] if tools else None


def _draft(conversation_id: int) -> Tuple[Optional[dict], Optional[dict], str]:
    conv = conversations.chi_tiet(conversation_id)
    if not conv:
        return None, None, 'not_found'
    draft = order_draft.draft_of(conv)
    if not draft:
        return conv, None, 'no_draft'
    if (draft.get('pos') or {}).get('order_id'):
        return conv, draft, 'already'
    if draft.get('status') != 'approved':
        return conv, draft, 'not_approved'
    return conv, draft, ''


def preview(conversation_id: int, specs: Any, tool: str = '') -> dict:
    """What "Gửi sang POS" would send: `{"ok": True, "tools": [names], "tool", "rows", "missing"}`, or `{"ok": False,
    "code": "not_found" | "no_draft" | "already" | "not_approved" | "no_pos" | "no_tool"}`."""
    _, draft, code = _draft(conversation_id)
    if code:
        return {'ok': False, 'code': code}
    tools = pos_tools(specs)
    if not tools:
        return {'ok': False, 'code': 'no_pos'}
    t = _pick(tools, tool)
    if not t:
        return {'ok': False, 'code': 'no_tool'}
    args, missing = build_args(draft, t['schema'])
    return {
        'ok': True,
        'tools': [x['fn'] for x in tools],
        'tool': t['fn'],
        'rows': rows_of(args),
        'missing': missing,
    }


def _refused(text: str) -> bool:
    """True when the POS answer clearly says no (nothing was created); False when it may have been."""
    s = text.strip()
    if s.startswith('ERROR: gọi tool lỗi'):
        return False  # the call broke after it was sent: it may have acted
    if s.startswith('ERROR:'):
        return True
    data = order_receipt._parsed(s)
    if isinstance(data, list) and data and isinstance(data[0], dict):
        data = data[0]
    return isinstance(data, dict) and (
        data.get('success') is False
        or data.get('ok') is False
        or bool(
            (data.get('error') or data.get('errors'))
            and data.get('success') is not True
            and data.get('ok') is not True
        )
    )


def _detail(text: str) -> str:
    """The POS's own words when it refused: its message/error field when the answer is JSON, else the answer."""
    data = order_receipt._parsed(text.strip())
    if isinstance(data, dict):
        for k in ('message', 'error', 'errors', 'detail', 'msg', 'reason'):
            v = data.get(k)
            if isinstance(v, (str, int, float)) and str(v).strip():
                return ' '.join(str(v).split())[:DETAIL_MAX]
            if isinstance(v, (dict, list)) and v:
                return ' '.join(json.dumps(v, ensure_ascii=False).split())[:DETAIL_MAX]
    return ' '.join(str(text).split())[:DETAIL_MAX]


def items_text(items: List[dict]) -> str:
    rows = [f"{it['qty']} x {it['name']}" for it in items]
    return ', '.join(rows[: order_receipt.ITEMS_MAX]) + (
        ', ...' if len(rows) > order_receipt.ITEMS_MAX else ''
    )


async def push(
    conversation_id: int,
    specs: Any,
    call: Callable[[str, dict], Awaitable[Any]],
    tool: str = '',
    now: Optional[float] = None,
) -> dict:
    """Send the approved draft to the POS tool. Returns `{"ok": True, "order_id", "total"}` or `{"ok": False, "code":
    ... | "missing" | "busy" | "refused" | "unsure", "detail"?, "missing"?}`. The arguments are built here from the
    stored draft, never taken from the page."""
    cid = int(conversation_id)
    _, draft, code = _draft(cid)
    if code:
        return {'ok': False, 'code': code}
    tools = pos_tools(specs)
    if not tools:
        return {'ok': False, 'code': 'no_pos'}
    t = _pick(tools, tool)
    if not t:
        return {'ok': False, 'code': 'no_tool'}
    args, missing = build_args(draft, t['schema'])
    if missing:
        return {'ok': False, 'code': 'missing', 'missing': missing}
    if cid in _busy:
        return {'ok': False, 'code': 'busy'}
    _busy.add(cid)
    at = now if now is not None else time.time()
    try:
        try:
            res = await call(t['fn'], args)
            text = res if isinstance(res, str) else json.dumps(res, ensure_ascii=False, default=str)
        except Exception as e:  # noqa: BLE001
            text = f'ERROR: gọi tool lỗi: {type(e).__name__}'
        o = order_receipt.outcome(args, text)
        if o['ok']:
            _, items = draft_values(draft)
            draft = dict(
                draft,
                status='pushed',
                pos={'tool': t['fn'], 'order_id': o['order_id'], 'total': o['total'], 'at': at},
            )
            draft.pop('pos_try', None)
            conversations.set_order_draft(cid, draft)
            try:
                import customer_profile

                customer_profile.add_orders(
                    cid,
                    [
                        {
                            'at': at,
                            'tool': t['fn'],
                            'order_id': o['order_id'],
                            'total': o['total'],
                            'items': items_text(items),
                            'kind': 'created',
                            'phone': '',
                            'made_at': 0.0,
                        }
                    ],
                )
            except Exception:  # noqa: BLE001 - the order exists; the profile line is extra
                pass
            return {'ok': True, 'order_id': o['order_id'], 'total': o['total']}
        result = 'refused' if _refused(text) else 'unsure'
        detail = _detail(text)
        conversations.set_order_draft(
            cid,
            dict(draft, pos_try={'tool': t['fn'], 'result': result, 'at': at, 'detail': detail}),
        )
        return {'ok': False, 'code': result, 'detail': detail}
    finally:
        _busy.discard(cid)
