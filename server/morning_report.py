"""One-tap morning report (radar weapon 3, part A).

The owner ticks one box on the Stats tab of the Chatbot page and, every morning at the time picked (07:00 unless
changed), gets yesterday's numbers of the customer inbox against the day before, plus what waits for them right now:

  - customers who wrote, new customers, customer messages, answers by the A.I. and by the owner (yesterday vs the day
    before, from `conversations.insights`, the same counts as the Stats tab);
  - chats where a customer waits for the owner now (the Stats tab's "Needs you" count);
  - draft orders waiting for approval, and approved ones not pushed to the POS yet (order_draft.py).

No model call: every number is counted from the inbox store, so the report costs nothing. It goes out like any other
notice of Naota (`notify`, wired by main.py): the bell, and the owner's Telegram when it is connected.

Off by default (a new message every morning is a change the owner opts into). Kept in the inbox store's `sync_state`
under `morning_report`. `NAOTA_MORNING_REPORT=0` turns the sender off for the whole machine.

Part B: yesterday's orders and revenue from the shop's POS, against the day before. A second box ("with POS sales"),
also off by default, because it calls the POS: the brain's order-reading tool, listed at the hub's read-only level
(pos_sales.py reads the tool's schema for the date range, counts the answer, never guesses). A POS that cannot be read
is one plain line in the report with the reason; the inbox numbers still go.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime, timedelta
from typing import Optional

import conversations
import localefmt

STATE_KEY = "morning_report"
DEFAULT_AT = "07:00"
# A report later than this would no longer be a morning report (the server was down all morning): skip the day.
SEND_UNTIL = "12:00"
EARLIEST = "04:00"
TICK_S = 60

_HM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

_deps: dict = {"notify": None, "needs_you": None, "pos_specs": None, "pos_call": None, "task": None}


def wire(**kw) -> None:
    """main.py gives `notify(text, day)` (async, sends one notice), `pos_specs()` (async, the default brain's tools at
    the read-only level) and `pos_call(name, args)` (async, one call through the hub); the inbox routes give
    `needs_you()` (how many chats wait for the owner now). Each call only sets what it passes."""
    for k, v in kw.items():
        if k in ("notify", "needs_you", "pos_specs", "pos_call"):
            _deps[k] = v


def allowed() -> bool:
    return str(os.environ.get("NAOTA_MORNING_REPORT", "1")).strip().lower() not in ("0", "false", "off", "no")


def clean_at(value) -> str:
    """A send time "HH:MM" between EARLIEST and SEND_UNTIL, else the default."""
    v = str(value or "").strip()
    if len(v) == 4 and v[1] == ":":
        v = "0" + v
    if not _HM.match(v) or not (EARLIEST <= v < SEND_UNTIL):
        return DEFAULT_AT
    return v


def settings() -> dict:
    """`{"on": bool, "at": "HH:MM", "sent": "YYYY-MM-DD" or "", "pos": bool}`. Off unless the owner turned it on;
    `pos` (POS sales in the report) is off unless the owner ticked it too."""
    try:
        raw = json.loads(conversations.doc_trang_thai(STATE_KEY, "") or "{}")
    except ValueError:
        raw = {}
    raw = raw if isinstance(raw, dict) else {}
    return {"on": raw.get("on") is True, "at": clean_at(raw.get("at")), "sent": str(raw.get("sent") or ""),
            "pos": raw.get("pos") is True}


def _store(st: dict) -> None:
    conversations.ghi_trang_thai(STATE_KEY, json.dumps(
        {"on": bool(st.get("on")), "at": clean_at(st.get("at")), "sent": str(st.get("sent") or ""),
         "pos": bool(st.get("pos"))}))


def save(on=None, at=None, now: Optional[datetime] = None, pos=None) -> dict:
    """Change the switch and/or the time. Turning it on after today's time has passed does not send a late report
    for today: the first one comes tomorrow morning (the owner can press "Send now" to see one)."""
    st = settings()
    if on is not None:
        was = st["on"]
        st["on"] = bool(on)
        if st["on"] and not was:
            now = now or localefmt.now()
            if now.strftime("%H:%M") >= clean_at(at if at is not None else st["at"]):
                st["sent"] = now.date().isoformat()
    if at is not None:
        st["at"] = clean_at(at)
    if pos is not None:
        st["pos"] = bool(pos)
    _store(st)
    return settings()


def due(st: dict, now: datetime) -> bool:
    """The report should go now: switched on, today's time reached but still morning, not sent today."""
    hm = now.strftime("%H:%M")
    return bool(st.get("on")) and st.get("at", DEFAULT_AT) <= hm < SEND_UNTIL and st.get("sent") != now.date().isoformat()


def day_bounds(now: datetime) -> tuple:
    """(start of the day before yesterday, start of yesterday, start of today) as epoch seconds, local time zone."""
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    y = today - timedelta(days=1)
    yy = today - timedelta(days=2)
    return yy.timestamp(), y.timestamp(), today.timestamp()


def collect(now: Optional[datetime] = None) -> dict:
    """Every number of the report. Reads the inbox store only (no network, no model)."""
    now = now or localefmt.now()
    t0, t1, t2 = day_bounds(now)
    cur = conversations.insights(t1, t2)
    prev = conversations.insights(t0, t1)
    needs = None
    if _deps.get("needs_you"):
        try:
            needs = int(_deps["needs_you"]())
        except Exception:      # noqa: BLE001 - the line is left out, the report still goes
            needs = None
    return {"day": datetime.fromtimestamp(t1, now.tzinfo).date().isoformat(), "today": now.date().isoformat(),
            "now": cur, "before": prev, "needs_you": needs, "drafts": conversations.order_draft_counts()}


async def pos_sales_of(now: datetime) -> dict:
    """Yesterday's and the day before's POS sales (pos_sales.read_days), or `{"ok": False, "error"}`. Never raises."""
    specs_fn, call = _deps.get("pos_specs"), _deps.get("pos_call")
    if not specs_fn or not call:
        return {"ok": False, "error": "not_wired"}
    import pos_sales
    aware = now if now.tzinfo else now.astimezone()
    today = aware.replace(hour=0, minute=0, second=0, microsecond=0)
    y, yy = today - timedelta(days=1), today - timedelta(days=2)
    try:
        specs = await specs_fn()
        return await pos_sales.read_days(specs, call, [(yy, y), (y, today)])
    except Exception as e:      # noqa: BLE001 - one plain line in the report, the inbox numbers still go
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:160]}


def _num(n) -> str:
    return f"{int(n or 0):,}".replace(",", ".")


def _vs(now_v, before_v) -> str:
    """"(hôm kia 18, +28%)" or "(hôm kia 0)" / "(bằng hôm kia)"."""
    a, b = int(now_v or 0), int(before_v or 0)
    if a == b:
        return localefmt.chu("(bằng hôm kia)", "(same as the day before)")
    if not b:
        return localefmt.chu("(hôm kia {b})", "(day before: {b})", b=_num(b))
    p = round((a - b) / b * 100)
    sign = "+" if p > 0 else ""
    return localefmt.chu("(hôm kia {b}, {p}%)", "(day before: {b}, {p}%)", b=_num(b), p=f"{sign}{p}")


def _ddmm(iso: str) -> str:
    try:
        d = datetime.strptime(iso, "%Y-%m-%d")
        return d.strftime("%d/%m")
    except ValueError:
        return iso


def _pos_lines(pos: dict) -> list:
    """The report's POS lines: yesterday's orders and revenue against the day before, or why they are missing."""
    head = localefmt.chu("Bán hàng hôm qua (POS):", "Sales yesterday (POS):")
    if not pos.get("ok"):
        err = str(pos.get("error") or "")
        if err == "no_tool":
            why = localefmt.chu("chưa thấy công cụ đọc đơn của POS trong bộ não chính",
                                "no order-reading tool of a POS in the main brain")
        elif err == "needs":
            why = localefmt.chu("công cụ đọc đơn cần thêm ô Naota không tự điền được ({f})",
                                "the order tool needs fields Naota cannot fill ({f})", f=", ".join(pos.get("needs") or []))
        elif err == "no_dates":
            why = localefmt.chu("đơn POS trả về không có ngày tạo", "the POS orders carry no creation date")
        else:
            why = localefmt.chu("POS trả lỗi: {e}", "the POS answered: {e}", e=err[:120])
        return [localefmt.chu("Bán hàng (POS): chưa đọc được, {why}.", "Sales (POS): not read, {why}.", why=why)]
    days = pos.get("days") or []
    before, cur = (days[0], days[1]) if len(days) >= 2 else ({}, days[0] if days else {})
    if not cur.get("ok"):
        return [head, "- " + localefmt.chu("chưa đọc được số của hôm qua", "yesterday's numbers could not be read")]
    some = localefmt.chu("ít nhất ", "at least ") if cur.get("partial") else ""
    b_ok = bool(before.get("ok"))
    lines = [head]
    lines.append("- " + localefmt.chu("Đơn: {some}{n} {vs}", "Orders: {some}{n} {vs}", some=some, n=_num(cur.get("orders")),
                                      vs=_vs(cur.get("orders"), before.get("orders")) if b_ok else ""))
    lines.append("- " + localefmt.chu("Doanh thu: {some}{n} {vs}", "Revenue: {some}{n} {vs}", some=some,
                                      n=_num(cur.get("revenue")),
                                      vs=_vs(cur.get("revenue"), before.get("revenue")) if b_ok else ""))
    if cur.get("no_total"):
        lines.append("- " + localefmt.chu("{n} đơn không ghi tổng tiền, chưa tính vào doanh thu",
                                          "{n} orders carry no total, left out of the revenue", n=_num(cur["no_total"])))
    if cur.get("cancelled"):
        lines.append("- " + localefmt.chu("{n} đơn huỷ hoặc hoàn, không tính", "{n} cancelled or returned orders, not counted",
                                          n=_num(cur["cancelled"])))
    return [x.rstrip() for x in lines]


def compose(data: dict) -> str:
    """The message itself: plain lines that read well on a phone, in Telegram and in the bell."""
    n, b = data.get("now") or {}, data.get("before") or {}
    lines = [localefmt.chu("☀️ Báo cáo sáng {d}", "☀️ Morning report {d}", d=_ddmm(data.get("today", ""))),
             localefmt.chu("Hôm qua ({d}) trong Hộp thư:", "Yesterday ({d}) in the inbox:", d=_ddmm(data.get("day", "")))]
    lines.append("- " + localefmt.chu("Khách nhắn: {n} {vs}", "Customers who wrote: {n} {vs}",
                                      n=_num(n.get("chats")), vs=_vs(n.get("chats"), b.get("chats"))))
    lines.append("- " + localefmt.chu("Khách mới: {n} {vs}", "New customers: {n} {vs}",
                                      n=_num(n.get("new_chats")), vs=_vs(n.get("new_chats"), b.get("new_chats"))))
    lines.append("- " + localefmt.chu("Tin khách gửi: {n} {vs}", "Customer messages: {n} {vs}",
                                      n=_num(n.get("customer")), vs=_vs(n.get("customer"), b.get("customer"))))
    lines.append("- " + localefmt.chu("A.I. trả lời {ai} tin, bạn trả lời {you} tin",
                                      "AI answers: {ai}, your answers: {you}",
                                      ai=_num(n.get("ai")), you=_num(n.get("human"))))
    if data.get("pos") is not None:
        lines.append("")
        lines += _pos_lines(data["pos"])
    now_lines = []
    needs = data.get("needs_you")
    if needs:
        now_lines.append("- " + localefmt.chu("{n} khách đang chờ bạn trả lời", "{n} customers waiting for your answer",
                                              n=_num(needs)))
    dr = data.get("drafts") or {}
    if dr.get("draft"):
        now_lines.append("- " + localefmt.chu("{n} đơn nháp chờ bạn duyệt", "{n} draft orders waiting for approval",
                                              n=_num(dr["draft"])))
    if dr.get("approved"):
        now_lines.append("- " + localefmt.chu("{n} đơn đã duyệt chưa đẩy sang POS", "{n} approved orders not sent to the POS",
                                              n=_num(dr["approved"])))
    lines.append("")
    if now_lines:
        lines.append(localefmt.chu("Bây giờ:", "Right now:"))
        lines += now_lines
    elif needs == 0:
        lines.append(localefmt.chu("Bây giờ: không khách nào đang chờ bạn.", "Right now: no customer is waiting for you."))
    return "\n".join(lines).rstrip()


async def send_now(now: Optional[datetime] = None) -> dict:
    """Count, write and send the report once (the "Send now" button and the morning tick). `{ok, text, error}`."""
    notify = _deps.get("notify")
    try:
        data = await asyncio.to_thread(collect, now)
    except Exception as e:      # noqa: BLE001
        return {"ok": False, "text": "", "error": f"{type(e).__name__}: {e}"[:200]}
    if settings()["pos"]:
        data["pos"] = await pos_sales_of(now or localefmt.now())
    text = compose(data)
    if not notify:
        return {"ok": False, "text": text, "error": "no_channel"}
    try:
        await notify(text, data["today"])
    except Exception as e:      # noqa: BLE001
        return {"ok": False, "text": text, "error": f"{type(e).__name__}: {e}"[:200]}
    return {"ok": True, "text": text, "error": ""}


async def tick(now: Optional[datetime] = None) -> bool:
    """Send today's report when it is due. The day is marked before sending, so a slow or failed send never sends
    twice; a failure is logged and the next morning tries again. Returns True when a report went out."""
    if not allowed():
        return False
    now = now or localefmt.now()
    st = settings()
    if not due(st, now):
        return False
    st["sent"] = now.date().isoformat()
    _store(st)
    r = await send_now(now)
    if not r["ok"]:
        print(f"[morning-report] not sent: {r['error']}")
    return bool(r["ok"])


async def _loop() -> None:
    while True:
        try:
            await tick()
        except Exception as e:      # noqa: BLE001 - one bad pass must not stop tomorrow's report
            print(f"[morning-report] {type(e).__name__}: {e}")
        await asyncio.sleep(TICK_S)


def start() -> None:
    """Start the once-a-minute check on the running event loop (once). Switched off it reads one small row a minute."""
    t = _deps.get("task")
    if (t is not None and not t.done()) or not allowed():
        return
    _deps["task"] = asyncio.get_running_loop().create_task(_loop())
