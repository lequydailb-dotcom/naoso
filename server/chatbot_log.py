"""Per-bot log of customer conversations, plus the list of questions the bot could not answer.

That list is the real reason this module exists. A log is nice to have, but the questions a bot
got stuck on point straight at what the owner's documents are missing, in the customer's own
words, so the owner knows what to add to the brain instead of guessing.

Why a separate JSONL file instead of the shared session store:

- The session store already keeps the whole conversation (channel `bot:<slug>`); copying it
  again would be waste. What it lacks are flags only known while a turn runs: were documents
  found, was the chat passed to a person. Adding columns to a shared table for one feature makes
  that table grow without control.
- This log is trimmed to a line ceiling. Data that expires on its own should not sit next to
  data people expect to keep forever.

Lines are appended, so one broken line never spoils the others, and reading skips broken lines.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Dict, List

from config import STATE_DIR

THU_MUC = STATE_DIR / 'chatbot-logs'

_LINE_CEILING = 2_000  # lines kept per bot before the oldest ones are cut
_TRIM_TO = 1_500  # a trim goes all the way down to this, not one line at a time
_TEXT_CEILING = 2_000  # longest question or answer stored
_CHEAP_SIZE_CHECK = 200_000  # bytes; below this the file cannot exceed the line ceiling

_write_lock = threading.Lock()


def _path(bot_id: str) -> Path:
    safe = re.sub(r'[^A-Za-z0-9_-]', '', str(bot_id or ''))[:64]
    return THU_MUC / ((safe or 'khong-ten') + '.jsonl')


def _text(rec: dict, key: str, limit: int | None = None, default: str = '') -> str:
    value = str(rec.get(key) or default)
    return value if limit is None else value[:limit]


def _flag(rec: dict, key: str) -> bool:
    return bool(rec.get(key))


def _record(rec: dict, now: float) -> Dict[str, Any]:
    sources = [str(item)[:200] for item in rec.get('nguon') or []]
    return {
        'ts': now,
        'chat_id': _text(rec, 'chat_id'),
        'chat_type': _text(rec, 'chat_type'),
        'user_name': _text(rec, 'user_name', 80),
        'hoi': _text(rec, 'hoi', _TEXT_CEILING),
        'dap': _text(rec, 'dap', _TEXT_CEILING),
        # Technical cause of a broken turn (engine error, quota, missing setup). The customer only
        # sees a generic apology, so this is the one place the owner can learn why the bot went
        # quiet; that exact case has happened.
        'loi': _text(rec, 'loi', 500),
        'co_tai_lieu': _flag(rec, 'co_tai_lieu'),
        'nguon': sources[:8],
        'chuyen_nguoi': _flag(rec, 'chuyen_nguoi'),
        'bi': _flag(rec, 'bi'),
        # The permission level this turn REALLY ran with, not whatever the config says when the
        # log is read later. They differ as soon as the owner lowers it after an incident, and
        # reviewing "what did the bot do that day" needs the level of that day.
        'muc_quyen': _text(rec, 'muc_quyen', 20, 'suggest'),
        # The turn worked but not the way the owner set it up. Unlike `loi`, the person asking
        # still got a proper answer; only the owner needs to hear it ran short of permissions.
        # Kept apart because `loi` also feeds the stuck counter and calls the person on duty.
        'canh_bao': _text(rec, 'canh_bao', 500),
        # The bot CHOSE not to answer (Auto-judge dropped it, or the Agent wrote [IM_LANG]): a
        # short reason code, empty for a normal answered turn. These rows are not answered turns;
        # counting them in `tom_tat` would inflate the stuck-rate denominator and make the card
        # look healthier than it is.
        'bo_qua': _text(rec, 'bo_qua', 40),
    }


def ghi(bot_id: str, rec: dict) -> None:
    """Append one turn. Every error is swallowed: a broken log costs at most some statistics, it
    must never break the answer a customer is waiting for."""
    try:
        line = json.dumps(_record(rec, time.time()), ensure_ascii=False) + '\n'
        target = _path(bot_id)
        with _write_lock:
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open('a', encoding='utf-8') as handle:
                handle.write(line)
            _trim(target)
    except Exception as exc:
        print(f'[chatbot log] {exc}', file=sys.stderr)


def _trim(target: Path) -> None:
    """Drop the oldest lines once the file is too long. Caller holds _write_lock."""
    try:
        # The size check is cheap and spares reading the whole file on every turn.
        if target.stat().st_size >= _CHEAP_SIZE_CHECK:
            lines = target.read_text(encoding='utf-8', errors='replace').splitlines()
            if len(lines) > _LINE_CEILING:
                scratch = target.with_suffix('.jsonl.tmp')
                scratch.write_text('\n'.join(lines[-_TRIM_TO:]) + '\n', encoding='utf-8')
                os.replace(scratch, target)
    except Exception as exc:
        print(f'[chatbot log cắt] {exc}', file=sys.stderr)


def _nap(bot_id: str) -> List[dict]:
    """Every logged turn of the bot, oldest first; unreadable lines are skipped."""
    try:
        raw = _path(bot_id).read_text(encoding='utf-8', errors='replace')
    except FileNotFoundError:
        return []
    except Exception as exc:
        print(f'[chatbot log đọc] {exc}', file=sys.stderr)
        return []
    parsed = (_parse_line(line) for line in raw.splitlines() if line.strip())
    return [turn for turn in parsed if turn is not _DAMAGED]


_DAMAGED = object()


def _parse_line(line: str) -> Any:
    # One damaged line must not cost the whole log: it comes back as _DAMAGED and is dropped.
    try:
        return json.loads(line.strip())
    except Exception:
        return _DAMAGED


def _clamp(value: Any, fallback: int, ceiling: int) -> int:
    return max(1, min(int(value or fallback), ceiling))


def doc(bot_id: str, limit: int = 50) -> List[dict]:
    """The latest turns, NEWEST first."""
    turns = _nap(bot_id)
    turns.reverse()
    return turns[: _clamp(limit, 50, 500)]


def _fold(text: str) -> str:
    """Question key for grouping: no accents, no case, no punctuation. "Giá bao nhiêu?" and
    "gia bao nhieu" are ONE question; counting them twice hides how often it is asked."""
    decomposed = unicodedata.normalize('NFD', str(text or '').lower())
    bare = ''.join(ch for ch in decomposed if unicodedata.category(ch) != 'Mn')
    return re.sub(r'[^a-z0-9]+', ' ', bare.replace('đ', 'd')).strip()


def lo_hong(bot_id: str, limit: int = 30) -> List[dict]:
    """Questions the bot could not answer, grouped, MOST ASKED first.

    Ordered by count, not by time: the document worth writing first is the one most customers
    need, not the one asked a minute ago.
    """
    groups: Dict[str, dict] = {}
    for turn in _nap(bot_id):
        # A BROKEN turn also has bi=True (the bot really did not answer), but it says nothing
        # about missing documents: the bot itself failed. Mixed in here, the "write more docs"
        # list fills with technical errors and the owner fixes the wrong thing. Broken turns are
        # shown on the Conversations tab.
        countable = turn.get('bi') and not turn.get('loi')
        key = _fold(turn.get('hoi')) if countable else ''
        if not key:
            continue
        group = groups.get(key)
        if group is None:
            group = {'hoi': turn.get('hoi') or '', 'lan': 0, 'lan_cuoi': 0.0, 'chuyen_nguoi': 0}
            groups[key] = group
        group['lan'] += 1
        stamp = turn.get('ts') or 0
        # `>=`, not `>`: the Windows clock moves in ~15 ms steps, so close turns often share a
        # timestamp, and `>` would keep the OLDER one. Later lines in the file are newer (_nap
        # keeps write order), so on a tie the later wins. The newest wording usually has the
        # fullest accents too.
        if stamp >= group['lan_cuoi']:
            group['lan_cuoi'] = stamp
            group['hoi'] = turn.get('hoi') or group['hoi']
        if turn.get('chuyen_nguoi'):
            group['chuyen_nguoi'] += 1
    ranked = sorted(groups.values(), key=lambda item: (-item['lan'], -item['lan_cuoi']))
    return ranked[: _clamp(limit, 30, 200)]


def tom_tat(bot_id: str) -> dict:
    """A few numbers for the bot card. Reads the whole file, so keep it out of list loops."""
    turns = _nap(bot_id)
    if not turns:
        return dict(luot=0, bi=0, chuyen_nguoi=0, ty_le_bi=0.0, lan_cuoi=0.0, bo_qua=0)
    # Skipped rows (`bo_qua`) are not answered turns: counted on their own, outside luot/bi/rate.
    answered = [turn for turn in turns if not turn.get('bo_qua')]
    stuck = len([turn for turn in answered if turn.get('bi')])
    handed = len([turn for turn in answered if turn.get('chuyen_nguoi')])
    rate = round(stuck * 100.0 / len(answered), 1) if answered else 0.0
    return dict(
        luot=len(answered),
        bi=stuck,
        chuyen_nguoi=handed,
        ty_le_bi=rate,
        lan_cuoi=max(turn.get('ts') or 0 for turn in turns),
        bo_qua=len(turns) - len(answered),
    )


def xoa(bot_id: str) -> None:
    """Delete a bot's log, called when the bot is deleted: nobody can read the log of a bot that
    no longer exists, so it should not linger on disk."""
    try:
        _path(bot_id).unlink(missing_ok=True)
    except Exception as exc:
        print(f'[chatbot log xoá] {exc}', file=sys.stderr)


def _latest(bot_id: str, key: str) -> str:
    turns = _nap(bot_id)
    if not turns:
        return ''
    return str(turns[-1].get(key) or '')


def loi_gan_nhat(bot_id: str) -> str:
    """Technical cause of the latest turn when it BROKE, '' when that turn worked.

    For the bot card on the Chatbot page. The poller state says nothing about this: it can be
    "running" happily while every answer fails because the model cannot be reached, so the card
    shows a green dot while customers only get apologies, which really happened.

    Only the LATEST turn counts: once a fault is fixed the card must clear at once.
    """
    return _latest(bot_id, 'loi')


def canh_bao_gan_nhat(bot_id: str) -> str:
    """The latest turn worked but NOT at the level the owner set; '' when all is as set.

    Separate from `loi_gan_nhat` because the two are fixed differently: `loi` means the bot broke
    (switch engine, reload a token), this means it answered properly with fewer permissions
    (switch engine, connect a source, or lower the level so nobody is misled). One shared field
    would report the wrong kind of problem and send the owner the wrong way.
    """
    return _latest(bot_id, 'canh_bao')
