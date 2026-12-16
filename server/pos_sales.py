"""Yesterday's sales from the shop's POS, for the morning report (radar weapon 3, part B).

The morning report (morning_report.py) counts the inbox. Owners also want the money: how many orders and how much
revenue yesterday, against the day before. Naota has no POS code of its own; the POS is a connection (MCP) or a
plugin, and every POS names its tools and fields differently. So, like order_push.py, code reads the tool's own
schema and nothing is guessed by a model:

  - the tool: one that reads orders by its name (`list_orders`, `search_orders`, `orders_list`, judged by
    `order_receipt.is_order_lookup_tool`), "list" and "search" first, one whose required fields Naota can fill;
  - the arguments: the schema's date range fields (`from`/`to`, `start_date`/`end_date`, `created_at_min`...) in the
    shape the schema asks for (a date, a date and time, epoch seconds), and the largest page size it allows;
  - the answer: the order rows (`order_receipt._order_rows`), each counted on the day its creation date falls on,
    cancelled or returned ones left out by their status words, revenue from their total field.

Read only: the tools are listed at the hub's read-only level, so a tool that writes is never even offered. One or two
calls per report (one per day when the tool filters by date, else one call split by the orders' own dates).

Honest numbers: a full page means there may be more orders ("at least N"); orders without a total are counted and
said; a POS that cannot be read is said plainly with the reason, never filled with a guess.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, List, Optional, Tuple

import order_receipt

PAGE_MAX = 100
DETAIL_MAX = 160

_FROM_W = frozenset({"from", "start", "since", "after", "begin", "min", "gte", "gt"})
_TO_W = frozenset({"to", "end", "until", "before", "max", "lte", "lt"})
_DATE_W = frozenset({"date", "time", "at", "created", "inserted", "day", "datetime", "timestamp", "ordered"})
_NOT_ORDER_DATE_W = frozenset({"updated", "modified", "delivered", "shipped", "paid", "due", "birthday", "birth",
                               "expire", "expired", "expiry", "deleted", "cancelled", "canceled", "price", "amount",
                               "total", "page", "id", "ids", "sku", "phone", "qty", "quantity"})
_PAGE_EXACT = frozenset({"limit", "page_size", "pageSize", "per_page", "perPage", "size", "max_results", "maxResults",
                         "take", "count", "first", "top", "page_limit", "pageLimit"})
_CANCEL_RE = re.compile(r"cancel|refund|return|void|reject|fail|hu[yỷ]|hủy|hoàn|trả hàng|đã xoá|đã xóa|deleted",
                        re.IGNORECASE)
_STATUS_KEYS = ("status_name", "statusName", "status_text", "status", "state", "order_status", "orderStatus")
_TOTAL_KEYS = ("total_price", "totalPrice", "total_amount", "totalAmount", "grand_total", "grandTotal", "total",
               "amount", "final_amount", "finalAmount", "money", "cod")
_COUNT_KEYS = ("total_entries", "totalEntries", "total_count", "totalCount", "total_items", "totalItems",
               "total_records", "totalRecords", "total")


def _words(key: Any) -> set:
    return order_receipt._words(key)


def _type(prop: Any) -> str:
    if not isinstance(prop, dict):
        return ""
    t = prop.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), "")
    return str(t or "")


def _side(key: str) -> str:
    """"from", "to" or "" for one schema property: is it the start or the end of an order-date range?"""
    w = _words(key)
    if w & _NOT_ORDER_DATE_W:
        return ""
    # A bare "after"/"before" is a paging cursor in many APIs, not a date.
    plain = str(key).lower() in ("from", "to", "since", "until", "start", "end")
    if not plain and not (w & _DATE_W):
        return ""
    if w & _FROM_W:
        return "from"
    if w & _TO_W:
        return "to"
    return ""


def _is_page_size(key: str, prop: Any) -> bool:
    if _type(prop) not in ("integer", "number", "string", ""):
        return False
    if key in _PAGE_EXACT:
        return True
    w = _words(key)
    return bool(w & {"limit", "pagesize", "perpage"}) or {"page", "size"} <= w or {"per", "page"} <= w


def _date_value(key: str, prop: Any, when: datetime, end: bool) -> Any:
    """`when` in the shape the property asks for. `end`: the last moment of the day (for a date, the same day)."""
    typ, fmt, w = _type(prop), str((prop or {}).get("format") or "").lower(), _words(key)
    moment = when - timedelta(seconds=1) if end else when
    if typ in ("integer", "number"):
        ts = int(moment.timestamp())
        return ts * 1000 if (w & {"ms", "millis", "milliseconds"}) else ts
    if fmt == "date" or (fmt != "date-time" and "date" in w and not (w & {"time", "datetime", "at", "timestamp"})):
        return moment.date().isoformat()
    return moment.replace(microsecond=0).isoformat()


def plan(schema: Any, start: datetime, end: datetime) -> Tuple[dict, bool, List[str]]:
    """The arguments that ask one order tool for the orders made in [start, end), whether the tool filters by date at
    all, and the required fields Naota cannot fill (the tool is then not used)."""
    props = schema.get("properties") if isinstance(schema, dict) else None
    props = props if isinstance(props, dict) else {}
    args: dict = {}
    sides = set()
    for key, prop in props.items():
        side = _side(key)
        if side and side not in sides and _type(prop) in ("string", "integer", "number", ""):
            args[key] = _date_value(key, prop, start if side == "from" else end, side == "to")
            sides.add(side)
        elif _is_page_size(key, prop):
            n = PAGE_MAX
            mx = (prop or {}).get("maximum")
            if isinstance(mx, (int, float)) and not isinstance(mx, bool) and 0 < mx < n:
                n = int(mx)
            args[key] = str(n) if _type(prop) == "string" else n
    missing = [k for k in (schema or {}).get("required") or [] if k not in args] if isinstance(schema, dict) else []
    ranged = "from" in sides
    if not ranged:       # a lone "to" would only cut the newest orders: leave it out
        for key in [k for k in args if _side(k) == "to"]:
            args.pop(key)
    return args, ranged, missing


def page_size(args: dict) -> int:
    for key, v in args.items():
        if _side(key) == "" and str(v).isdigit():
            return int(v)
    return 0


def lookup_tools(specs: Any) -> List[dict]:
    """The order-reading tools among the hub's tool specs, best first: list, then search, then the rest."""
    out = []
    for t in specs or []:
        if isinstance(t, dict) and order_receipt.is_order_lookup_tool(t.get("fn")):
            w = _words(t["fn"])
            rank = 0 if "list" in w else (1 if w & {"search", "find", "query"} else 2)
            out.append((rank, {"fn": str(t["fn"]), "schema": t.get("schema") if isinstance(t.get("schema"), dict)
                               else {}}))
    out.sort(key=lambda x: x[0])
    return [t for _, t in out]


def pick(specs: Any, start: datetime, end: datetime) -> Tuple[Optional[dict], List[str]]:
    """The tool to read with and its plan; when none can be used, the required fields that stopped them."""
    stopped: List[str] = []
    best = None
    for t in lookup_tools(specs):
        args, ranged, missing = plan(t["schema"], start, end)
        if missing:
            stopped += [f"{t['fn']}.{m}" for m in missing]
            continue
        cand = dict(t, args=args, ranged=ranged)
        if ranged:
            return cand, []
        best = best or cand
    return best, ([] if best else stopped)


def money(value: Any) -> Optional[float]:
    """An order total as a number: 450000, "450000", "450.000đ", "1,200,000 VND", "99.50". None when not a number."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = re.sub(r"[^\d.,]", "", str(value or ""))
    if not s or not re.search(r"\d", s):
        return None
    m = re.fullmatch(r"(\d+)[.,](\d{1,2})", s)
    if m:
        return float(f"{m.group(1)}.{m.group(2)}")
    digits = re.sub(r"[.,]", "", s)
    return float(digits) if digits.isdigit() else None


def _total(row: dict) -> Optional[float]:
    for k in _TOTAL_KEYS:
        v = row.get(k)
        if isinstance(v, (str, int, float)) and not isinstance(v, bool) and str(v).strip() != "":
            n = money(v)
            if n is not None:
                return n
    return None


def cancelled(row: dict) -> bool:
    for k in _STATUS_KEYS:
        v = row.get(k)
        if isinstance(v, str) and _CANCEL_RE.search(v):
            return True
    return row.get("cancelled") is True or row.get("canceled") is True or bool(row.get("cancelled_at") or
                                                                               row.get("canceled_at"))


def _made(row: dict, tz) -> Optional[datetime]:
    """When the order was made, in the report's time zone. An ISO date with its own offset keeps it; one without an
    offset is taken as the shop's local time; epoch seconds or milliseconds are absolute."""
    for k in order_receipt._DATE_KEYS:
        v = row.get(k)
        if isinstance(v, bool) or v in (None, ""):
            continue
        if isinstance(v, (int, float)) or (isinstance(v, str) and re.fullmatch(r"\d{9,13}", v.strip())):
            n = float(v)
            if n <= 0:
                continue
            return datetime.fromtimestamp(n / 1000 if n > 1e11 else n, tz)
        if isinstance(v, str):
            s = v.strip().replace("Z", "+00:00")
            m = re.match(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[+-]\d{2}:?\d{2})?)?", s)
            if not m:
                continue
            try:
                d = datetime.fromisoformat(m.group(0).replace(" ", "T"))
            except ValueError:
                continue
            return d.astimezone(tz) if d.tzinfo else d.replace(tzinfo=tz)
    return None


def _claimed(data: Any) -> int:
    """How many orders the answer says match in all (its total count field), 0 when it does not say."""
    if not isinstance(data, dict):
        return 0
    for block in (data, data.get("meta"), data.get("pagination"), data.get("paging"), data.get("data")):
        if isinstance(block, dict):
            for k in _COUNT_KEYS:
                v = block.get(k)
                if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                    return v
    return 0


def tally(result: Any, start: datetime, end: datetime, ranged: bool, asked: int) -> dict:
    """Count one tool answer for the day [start, end): `{"ok", "orders", "revenue", "no_total", "cancelled",
    "partial", "error"}`. Orders dated outside the day are left out; undated ones count only when the tool itself
    filtered by date (else the day cannot be told: error "no_dates")."""
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
    s = str(text or "").strip()
    if not s:
        return {"ok": False, "error": "empty"}
    if s.startswith("ERROR"):
        return {"ok": False, "error": " ".join(s.split())[:DETAIL_MAX]}
    data = order_receipt._parsed(s)
    if data is None:
        return {"ok": False, "error": "not_json"}
    if isinstance(data, dict) and (data.get("success") is False or data.get("ok") is False):
        msg = next((str(data[k]) for k in ("message", "error", "msg", "detail") if data.get(k)), "refused")
        return {"ok": False, "error": " ".join(msg.split())[:DETAIL_MAX]}
    rows = order_receipt._order_rows(data)
    if isinstance(data, dict) and not rows and order_receipt.order_id(data):
        rows = [data]
    tz = start.tzinfo
    n = cancel = no_total = undated = 0
    revenue = 0.0
    for row in rows:
        made = _made(row, tz)
        if made is None:
            if not ranged:
                undated += 1
                continue
        elif not (start <= made < end):
            continue
        if cancelled(row):
            cancel += 1
            continue
        n += 1
        tot = _total(row)
        if tot is None:
            no_total += 1
        else:
            revenue += tot
    if rows and undated == len(rows):
        return {"ok": False, "error": "no_dates"}
    claimed = _claimed(data) if ranged else 0
    partial = bool(asked and len(rows) >= asked) or bool(claimed and claimed > len(rows))
    return {"ok": True, "orders": n, "revenue": round(revenue), "no_total": no_total, "cancelled": cancel,
            "partial": partial, "error": ""}


async def read_days(specs: Any, call: Callable[[str, dict], Awaitable[Any]], days: List[Tuple[datetime, datetime]]
                    ) -> dict:
    """Sales for each day of `days` (oldest first): `{"ok": True, "tool", "days": [tally...]}` or `{"ok": False,
    "error": "no_tool" | "needs" | <the POS's words>, "needs"?: [...]}`."""
    if not days:
        return {"ok": False, "error": "no_days"}
    first, last = days[0][0], days[-1][1]
    tool, needs = pick(specs, first, last)
    if not tool:
        return {"ok": False, "error": "needs" if needs else "no_tool", "needs": needs[:5]}

    async def one(args: dict) -> str:
        try:
            res = await call(tool["fn"], args)
        except Exception as e:      # noqa: BLE001 - said in the report, the inbox numbers still go
            return f"ERROR: {type(e).__name__}: {e}"
        return res if isinstance(res, str) else json.dumps(res, ensure_ascii=False, default=str)

    out = []
    if tool["ranged"]:
        for start, end in days:
            args, _, _ = plan(tool["schema"], start, end)
            out.append(tally(await one(args), start, end, True, page_size(args)))
    else:
        text = await one(tool["args"])
        asked = page_size(tool["args"])
        out = [tally(text, start, end, False, asked) for start, end in days]
        # One unfiltered page that already holds an order older than the window holds the whole window.
        if out and all(d.get("ok") for d in out):
            older = _has_older(text, first)
            for d in out:
                d["partial"] = d["partial"] and not older
    bad = next((d for d in out if not d.get("ok")), None)
    if bad and all(not d.get("ok") for d in out):
        return {"ok": False, "error": bad.get("error") or "unknown", "tool": tool["fn"]}
    return {"ok": True, "tool": tool["fn"], "days": out}


def _has_older(text: str, before: datetime) -> bool:
    data = order_receipt._parsed(str(text or "").strip())
    for row in order_receipt._order_rows(data):
        made = _made(row, before.tzinfo)
        if made is not None and made < before:
            return True
    return False
