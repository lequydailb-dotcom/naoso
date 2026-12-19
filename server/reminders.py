"""Scheduled reminders and jobs.

Every reminder lives in <brain>/Naota/reminders.json. The background scheduler
(main._scheduler_loop) calls `RemindersFeature.tick` about every 30 seconds and each reminder
whose time has come is fired in one of three ways:

- notify: the reminder text is posted to the chat that set it.
- task:   an engine does the written job and posts its answer. The permission level
          (`muc_quyen`: suggest, auto or full; full by default) bounds what the run may touch.
          An answer that opens or closes with [SILENT] is stored but not posted.
- script: no model. A file the owner placed in <brain>/Naota/scripts runs and its stdout is
          posted; a non-zero exit posts a warning, empty output or [SILENT] posts nothing.

A reminder fires once (delay_min, at or due_at, all worked out here in the owner's timezone, so
the engine never needs the current time in its prompt) or repeats (a 5-field cron expression,
see cron_util.py, or repeat_min). A repeating one computes its next due time after each firing.

notify and task jobs exist to tell somebody something. Creating one while no delivery channel is
set up raises NotifyNotReady; the endpoint then answers with can_force, and the caller asks the
owner before trying again with allow_no_channel=true.

A task job is one chat instruction moved to a later time, which is why it gets the same reach as
chat by default (see MUC_QUYEN_MAC_DINH).

main.py is never imported here (it imports this module); its helpers come in through
RemindersDeps.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import inspect
import json
import os
import re
import shutil
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, List, Optional

from fastapi import APIRouter, Body, Form, Query

import aux_engine
import channel_context
import cron_util
import job_recipes
import job_scorecard
import kept
import localefmt
import memory_control
import notice_text
import once_ledger
import turn_context
import winproc
import work_log
from claude_cli import _empty_mcp_file, cancel_all, claude_engine


def _nhan_kw(func, keyword: str) -> bool:
    """Whether `func` takes the keyword argument `keyword`, by name or through **kwargs.

    A delivery adds card data only for senders that understand it, so a sender that takes just
    (chat_id, text) keeps working."""
    try:
        params = inspect.signature(func).parameters.values()
    except (TypeError, ValueError):
        return False
    for param in params:
        if param.kind is param.VAR_KEYWORD or param.name == keyword:
            return True
    return False


def VN_TZ():
    """The owner's timezone as set in Settings.

    The name is historical: it is no longer pinned to Vietnam, so "7am" means 7am where the owner
    lives. It is a function, not a constant, so a timezone change applies on the next tick."""
    return localefmt.tz()


_MODES = frozenset(('notify', 'task', 'script'))
_RECIPE_REPLAY_TIMEOUT_S = 120

# Set only while a RECURRING job runs: the once-only ledger key whose recipe `_run_task` replays.
# A context variable rather than a parameter, because `_run_task` has other callers and test
# stand-ins that keep the old signature.
_RECIPE_JOB = contextvars.ContextVar('naota_reminder_recipe_job', default='')

# Permission levels of a task job, the same words loops use.
VALID_MUC_QUYEN = {'suggest', 'auto', 'full'}

# Full by default, on purpose. A loop invents its own work each round; a reminder does exactly the
# one thing the owner wrote and scheduled. Holding it tighter than the chat it came from made every
# "send the link to the group at 10" wake up on time only to report that it was not allowed to.
# Lighter levels are still there per reminder (muc_quyen="suggest" or "auto").
MUC_QUYEN_MAC_DINH = 'full'

LEVEL_LABELS = {'suggest': 'chỉ đọc', 'auto': 'được ghi file', 'full': 'toàn quyền'}


def _normalize_level(value) -> str:
    level = str(value or '').strip().lower()
    if level in VALID_MUC_QUYEN:
        return level
    return MUC_QUYEN_MAC_DINH


def muc_quyen_cua(rem: dict) -> str:
    """The permission level a reminder runs at; a record older than the field gets the default.

    The card and the run both read it here, so what the page shows is what the run does."""
    return _normalize_level((rem or {}).get('muc_quyen'))


_MIN_LEAD_S = 3  # a one-shot time is pushed at least this far ahead, never into the past
_MAX_AHEAD_S = 366 * 86400  # one-shot reminders only; cron schedules have no horizon
_FIRES_PER_TICK = 6  # a server coming back up does not flood the chat with a backlog

# The reminder whose task run is in progress. The engine is tagged "reminder:<id>" from it, so
# POST /reminders/stop can end that run alone. A context variable: tests replace `_run_task`.
_RUN_RID = contextvars.ContextVar('reminder_run_id', default='')


def _engine_tag() -> str:
    current = _RUN_RID.get()
    if not current:
        return 'reminder'
    return 'reminder:' + current


_LIVE = ('pending', 'paused')  # still scheduled; the tick skips a paused one
_KEEP_MAX = 500  # stored records per brain
_SCRIPT_WALL_S = 120
_SCRIPT_POST_MAX = 3500  # characters of script output posted

# Pictures a task run made, sent on channels that need the file itself.
RUN_IMAGES_MAX = 4
RUN_IMAGE_MAX_BYTES = 10 * 1024 * 1024
_IMAGE_SUFFIXES = frozenset(('.png', '.jpg', '.jpeg', '.webp', '.gif'))
_QUIET_SEND_ERRORS = ('no file channel', 'no Telegram chat')

# A reminder that remembers its last run shows the next run at most this much of that result,
# with a line saying how much was left out.
PREVIOUS_RESULT_CAP = 2000
# How much of a result is stored on the reminder, so a long report can still be read in full.
RESULT_KEEP = 20000
# Longest schedule text. Longer is refused with its length rather than silently cut: a cut job
# used to lose its last steps and run only half of what was asked.
TEXT_MAX = 20000


def _too_long_refusal(text) -> str:
    """Why a schedule text is refused for its length, or '' when it fits."""
    size = len(str(text or ''))
    if size <= TEXT_MAX:
        return ''
    vi = (
        f'Nội dung lịch dài {size} ký tự, quá giới hạn {TEXT_MAX} ký tự. '
        'Rút gọn, hoặc tách thành nhiều lịch nối nhau.'
    )
    en = (
        f'The schedule text is {size} characters, over the {TEXT_MAX} limit. '
        'Shorten it, or split it into several schedules.'
    )
    return localefmt.chu(vi, en)


# Counting the slots a late repeating job skipped stops here, so a job paused for a month does not
# walk through tens of thousands of one-minute slots.
MISSED_COUNT_CAP = 10000
NEXT_RUNS_SHOWN = 3
_LATE_NOTICE_S = 15 * 60  # a run at least this late is told so in its prompt

# Waits before retrying a task run that failed because the network was away. Typical case: the
# machine was off at the scheduled time and the catch-up run starts before DNS or Wi-Fi is back.
RETRY_DELAYS_S = (5 * 60, 10 * 60, 20 * 60)

# Error text meaning "the network was not there". A bare "timeout" is deliberately absent: long
# tool calls and the wall-clock cap time out too, and repeating an hour-long run is worse than
# reporting it once.
_NETWORK_ERROR_WORDS = (
    r'getaddrinfo',
    r'name resolution',
    r'name or service not known',
    r'nodename nor servname',
    r'no address associated',
    r'temporary failure in name',
    r'dns (?:error|lookup|resolution|failure)',
    r'ENOTFOUND',
    r'EAI_AGAIN',
    r'ECONNREFUSED',
    r'ECONNRESET',
    r'ENETUNREACH',
    r'EHOSTUNREACH',
    r'ETIMEDOUT',
    r'connect(?:ion)?\s*time(?:d)?\s*out',
    r'connecttimeout',
    r'connecterror',
    r'connectionerror',
    r'connection (?:refused|reset|aborted|error|failed)',
    r'network (?:is )?unreachable',
    r'network error',
    r'failed to establish a new connection',
    r'cannot connect to host',
    r'could not connect',
    r'unable to connect',
    r'no route to host',
    r'socket hang up',
    r'server ?disconnected',
    r'no internet',
    r'mạng lỗi',
    r'rớt mạng',
    r'mất mạng',
    r'lỗi mạng',
)
_NETWORK_ERROR = re.compile('|'.join(_NETWORK_ERROR_WORDS), re.IGNORECASE)

# Failures a retry cannot cure, even when a network word appears in the same text.
_LASTING_ERROR_WORDS = (
    r'not logged in',
    r'unauthori[sz]ed',
    r'\b401\b',
    r'\b403\b',
    r'api[ _-]?key',
    r'invalid token',
    r'usage limit',
    r'limit reached',
    r'hit your (?:\w+ )?limit',
    r'quota',
    r'hết lượt',
    r'insufficient',
    r'billing',
    r'not installed',
    r'chưa cài',
)
_LASTING_ERROR = re.compile('|'.join(_LASTING_ERROR_WORDS), re.IGNORECASE)


def is_transient_error(err: str) -> bool:
    """True when a failed run's error reads like a short network outage (DNS, refused or reset
    connection, unreachable host), so the same run a few minutes later may well succeed."""
    message = str(err or '')
    if not _NETWORK_ERROR.search(message):
        return False
    return not _LASTING_ERROR.search(message)


def ledger_job(rid: str, slot) -> str:
    """The once-only ledger key (once_ledger.py) of one firing of a reminder.

    The first attempt, its network retries and an incident retry all share it, so an outside action
    that already went through is not repeated. The next scheduled slot gets a new key."""
    try:
        slot_key = format(float(slot), '.0f')
    except (TypeError, ValueError):
        slot_key = str(slot or '')
    return f'reminder:{rid}:{slot_key}'


# Runner per script extension. Only files the owner put in <brain>/Naota/scripts are ever run;
# chat cannot hand in a command line, so an injected prompt cannot schedule something harmful.
_RUNNERS = {
    '.py': (sys.executable,),
    '.sh': ('bash',),
    '.ps1': ('powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File'),
    '.js': ('node',),
    '.bat': ('cmd', '/c'),
    '.cmd': ('cmd', '/c'),
}


class NotifyNotReady(ValueError):
    """No way to deliver a result yet (Telegram bot off, or no token or Chat ID).

    A separate class so the endpoint can add can_force: this is a missing precondition, not bad
    input, and the owner may still choose to create the job (its result then stays in NAOSO)."""

    def __init__(self, reason: str):
        self.reason = reason
        vi = (
            f'Chưa gửi được kết quả về đâu: {reason}. Vào trang Kênh đấu bot Telegram '
            '(dán bot token + Chat ID) rồi tạo lại. Nếu vẫn muốn tạo, đặt allow_no_channel=true '
            '- việc sẽ chạy nhưng không ai được báo.'
        )
        en = (
            f'There is nowhere to send the result yet: {reason}. Connect a Telegram bot on the '
            'Channels page (paste the bot token + Chat ID), then create it again. To create it '
            'anyway, set allow_no_channel=true - it will run but nobody will be notified.'
        )
        super().__init__(localefmt.chu(vi, en))


SILENT_MARK = '[SILENT]'


def _last_line(text) -> str:
    rows = [row for row in str(text or '').strip().splitlines() if row.strip()]
    return rows[-1] if rows else ''


def _bell_notice(outcome: str, name: str, text: str, meta: dict, at: str = '') -> dict:
    """The bell entry for one firing of a scheduled job: {"title", "summary", "group", "level"}
    for main._notify_owner.

    The owner asked (2026-11-19) for fewer, clearer notices. A job that ran fine is a result: it is
    filed as already read unless the run itself says the owner must act (`act` in its NAOTA_NOTIFY
    block). A failure the owner has to fix rings; a network error NAOSO retries on its own does
    not. Only a plain notify reminder uses the "reminder" group."""
    name = name or localefmt.chu('Việc theo lịch', 'Scheduled job')
    meta = meta or {}
    if outcome == 'done':
        fallback = localefmt.chu(f'{name}: đã chạy xong', f'{name}: done')
        title = meta.get('title') or notice_text.headline(text, fallback)
        return {
            'title': title,
            'summary': meta.get('line') or notice_text.summary(text, title),
            'group': 'job',
            'level': 'urgent' if meta.get('act') else 'info',
        }
    if outcome == 'retrying':
        title = localefmt.chu(
            f'{name}: lỗi mạng, tự thử lại lúc {at}', f'{name}: network error, retrying at {at}'
        )
        summary, level = notice_text.clean_line(_last_line(text))[:160], 'info'
    elif outcome == 'empty':
        title = localefmt.chu(
            f'{name}: chạy xong nhưng không có kết quả', f'{name}: ran but returned nothing'
        )
        summary, level = '', 'important'
    else:
        title = localefmt.chu(f'{name}: chưa chạy được', f'{name}: could not run')
        summary, level = notice_text.clean_line(_last_line(text))[:160], 'urgent'
    return {'title': title, 'summary': summary, 'group': 'job', 'level': level}


def _now() -> float:
    return time.time()


def _vnow() -> datetime:
    return datetime.now(VN_TZ())


def previous_result_text(result: str, cap: int = PREVIOUS_RESULT_CAP) -> str:
    """The last result as the next run sees it: at most `cap` characters, plus a line saying how
    much was cut, so a partial report is never taken for the whole one."""
    whole = str(result or '')
    hidden = len(whole) - cap
    if hidden <= 0:
        return whole
    note = f'\n(... cut here: {hidden} more characters of the previous result are not shown)'
    return whole[:cap] + note


def missed_slots(rem: dict, slot: float, now: float) -> int:
    """Regular firings of a repeating reminder that fell after `slot` (the one that just ran) and at
    or before `now`; they are skipped when the next time is set from now. 0 for a one-shot."""
    if not slot or slot >= now:
        return 0
    expr = rem.get('cron')
    if not expr:
        minutes = int(rem.get('repeat_min') or 0)
        if minutes <= 0:
            return 0
        return min(int((now - slot) // (minutes * 60.0)), MISSED_COUNT_CAP)
    count, moment = 0, slot
    try:
        while count < MISSED_COUNT_CAP:
            moment = float(cron_util.cron_next(expr, moment, VN_TZ()))
            if moment > now:
                break
            count += 1
    except Exception:
        return 0
    return count


def _clock_text(ts, tz=None) -> str:
    """`ts` as "HH:MM dd/mm/YYYY" in the owner's timezone, "?" when it is not a time.

    Pass `tz` when formatting many times in one request: every VN_TZ() decodes the whole settings
    file, and a list of 500 reminders once cost 536 lookups."""
    try:
        moment = datetime.fromtimestamp(float(ts), tz or VN_TZ())
    except Exception:
        return '?'
    return moment.strftime('%H:%M %d/%m/%Y')


# Accepted spellings of `at`, after lower-casing and turning the Vietnamese "8g30" into "8h30".
_CLOCK_HM = re.compile(r'^(\d{1,2})[:h](\d{2})$')  # 8:30, 8h30
_CLOCK_H = re.compile(r'^(\d{1,2})h$')  # 8h
_DATE_CLOCK = re.compile(r'^(\d{4})-(\d{1,2})-(\d{1,2})[ t](\d{1,2})[:h](\d{2})$')
_EPOCH = re.compile(r'\d{9,}(\.\d+)?')  # seconds since 1970, from about 2001 on
_LOCAL_FORMATS = ('%Y-%m-%d %H:%M', '%Y-%m-%dT%H:%M', '%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S')


def _parse_local_datetime(value: str) -> Optional[datetime]:
    """A date-time string read in the owner's timezone when it names none; None if unreadable."""
    for pattern in _LOCAL_FORMATS:
        try:
            parsed = datetime.strptime(value, pattern)
        except ValueError:
            continue
        return parsed.replace(tzinfo=VN_TZ())
    try:
        parsed = datetime.fromisoformat(value)
    except Exception:
        return None
    if parsed.tzinfo is not None:
        return parsed
    return parsed.replace(tzinfo=VN_TZ())


def _blank(value) -> bool:
    return value in (None, '')


def _due_from_delay(delay_min, delay_sec) -> Optional[float]:
    if not _blank(delay_sec):
        seconds = float(delay_sec)
    elif not _blank(delay_min):
        seconds = float(delay_min) * 60.0
    else:
        return None
    if seconds < 0:
        raise ValueError(localefmt.chu('delay không được âm', 'delay cannot be negative'))
    return _now() + max(seconds, _MIN_LEAD_S)


def _due_from_absolute(due_at) -> float:
    raw = str(due_at).strip()
    if _EPOCH.fullmatch(raw):
        return float(raw)
    parsed = _parse_local_datetime(raw)
    if not parsed:
        raise ValueError(
            localefmt.chu(f'due_at không hiểu: {due_at}', f'due_at not understood: {due_at}')
        )
    return parsed.timestamp()


def _due_from_clock(at) -> float:
    spoken = str(at).strip().lower().replace('g', 'h')
    dated = _DATE_CLOCK.match(spoken)
    if dated:
        year, month, day, hour, minute = map(int, dated.groups())
        try:
            return datetime(year, month, day, hour, minute, tzinfo=VN_TZ()).timestamp()
        except ValueError as exc:
            raise ValueError(
                localefmt.chu(f'ngày giờ sai: {at}', f'invalid date/time: {at}')
            ) from exc
    hour = minute = None
    found = _CLOCK_HM.match(spoken)
    if found:
        hour, minute = int(found.group(1)), int(found.group(2))
    else:
        found = _CLOCK_H.match(spoken)
        if found:
            hour, minute = int(found.group(1)), 0
    if hour is None or hour > 23 or minute > 59:
        raise ValueError(
            localefmt.chu(
                f'at không hiểu (dùng HH:MM hoặc YYYY-MM-DD HH:MM): {at}',
                f'at not understood (use HH:MM or YYYY-MM-DD HH:MM): {at}',
            )
        )
    today = _vnow().replace(hour=hour, minute=minute, second=0, microsecond=0)
    # A time of day already gone (or about to be) means tomorrow.
    if today.timestamp() <= _now() + _MIN_LEAD_S:
        today += timedelta(days=1)
    return today.timestamp()


def resolve_due(delay_min=None, delay_sec=None, at=None, due_at=None) -> float:
    """Epoch seconds of when a reminder is due. A relative delay wins over due_at, which wins over
    at. Raises ValueError when nothing usable was given."""
    relative = _due_from_delay(delay_min, delay_sec)
    if relative is not None:
        return relative
    if not _blank(due_at):
        return _due_from_absolute(due_at)
    if not _blank(at):
        return _due_from_clock(at)
    raise ValueError(
        localefmt.chu(
            'Thiếu thời điểm: cần delay_min HOẶC at HOẶC due_at',
            'Missing time: need delay_min OR at OR due_at',
        )
    )


def _beyond_horizon(due: float) -> bool:
    return due > _now() + _MAX_AHEAD_S


def _too_far() -> str:
    return localefmt.chu('Hẹn quá xa (giới hạn ~1 năm)', 'Too far ahead (limit ~1 year)')


_SLUG_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,119}')
_BOT_ID_RE = re.compile(r'bot_[A-Za-z0-9_-]{1,64}')


def agent_slug(value) -> str:
    """A stored assistant slug (agents/<slug>.md), or '' when `value` is not one. Never a path."""
    slug = str(value or '').strip()
    if '..' in slug or not _SLUG_RE.fullmatch(slug):
        return ''
    return slug


# update(agent=AGENT_CLEAR) hands a job back to NAOSO itself. An empty form field cannot mean
# that (FastAPI reads "" as the default, None, which keeps the assistant), and "-" can never be a
# slug, so no assistant is ever hidden behind it.
AGENT_CLEAR = '-'


# update(agent=AGENT_CLEAR) takes a job off its assistant, so it runs as NAOSO again. An empty form field cannot say this:
# FastAPI turns "" into the field's default (None = keep). "-" can never be a slug (agent_slug needs a letter or digit
# first), so an assistant cannot be shadowed by it.
AGENT_CLEAR = "-"


@dataclass
class RemindersDeps:
    brain_root: Callable[[str], str]
    atomic_write_text: Callable[[Any, str], None]
    # async (chat_id, text, **card) -> (ok, error)
    send_telegram: Callable
    build_system_prompt: Callable[[str], str]
    aux_model: Callable[[], Optional[str]]
    safe_tools: List[str]
    readonly_tools: List[str]
    # () -> the brains the scheduler visits
    scheduler_brains: Callable[[], List[str]]
    # apply_mcp(cli, mode=, brain=): attach the MCP servers NAOSO manages, at that level
    apply_mcp: Optional[Callable] = None
    # () -> ["mcp__<server>", ...] for the allowlist of the lighter levels
    mcp_allow_patterns: Optional[Callable] = None
    # Puts a background run on the auxiliary model the owner picked; None keeps Claude.
    aux_swap: Optional[Callable] = None
    # () -> (ready, reason): whether a result can reach the owner; None skips the check.
    notify_ready: Optional[Callable[[], tuple]] = None
    # (source, ref, brain=, title=, error=, request=, chat=) -> report a broken run to NAOSO Core.
    incident_hook: Optional[Callable] = None
    # (brain, slug) -> the system prompt of a Partners-page assistant; raises when it is gone.
    # None: every task runs on the brain's plain NAOSO prompt.
    build_agent_prompt: Optional[Callable[[str, str], str]] = None
    # (brain, slug, task, output) -> output without its NAOTA_LESSON lines, which go to that
    # assistant's memory and run log. None: the output is posted as it is.
    finish_agent_run: Optional[Callable[[str, str, str, str], str]] = None
    # An assistant's own model for a job run as it. agent_job_spec(brain, slug) gives
    # {provider, model, reasoning} or None; aux_swap_spec(cli, mode, tag, spec) builds the
    # background chain with that spec first. Both are needed, otherwise the background model runs.
    agent_job_spec: Optional[Callable[[str, str], Optional[dict]]] = None
    aux_swap_spec: Optional[Callable] = None
    # async make_voice(brain, text) -> mp3 path inside the vault ('' on failure) and
    # async send_file(chat_id, abs_path, brain) -> (ok, error) for channels that need the file.
    make_voice: Optional[Callable] = None
    send_file: Optional[Callable] = None
    # register_brain(brain): keep a brain outside BRAINS_DIR in `scheduler_brains` once it holds
    # a reminder.
    register_brain: Optional[Callable[[str], None]] = None


@dataclass
class _Outcome:
    """What one firing produced and what is posted about it."""

    body: str = ''  # the run's own output, stored on the reminder
    error: str = ''
    message: str = ''  # the text posted to the chat
    post: bool = True
    notice: dict = field(default_factory=dict)  # bell entry, see _bell_notice
    failed: bool = False  # nothing usable came out of the run itself
    stopped: bool = False  # the owner pressed stop
    retry_at: float = 0.0  # > 0: the same firing runs again then


_TASK_FAILED = ('⚠ Nhắc hẹn chưa chạy được nhiệm vụ: ', '⚠ The reminder could not run its task: ')
_VOICE_LINK = '\n\n[🔊 Tin thoại]({})'


def _first_after(start: float, step: float, now: float) -> float:
    """The first point of the cycle start, start + step, ... that lies after `now`."""
    moment = start
    while moment <= now:
        moment += step
    return moment


def _whole_minutes(value) -> int:
    try:
        return max(0, int(float(value or 0)))
    except (TypeError, ValueError):
        return 0


# What each permission level tells the engine, in the job prompt.
_LEVEL_RULES = {
    'suggest': (
        'Permission level of this scheduled job: READ ONLY. You may read real data through MCP and '
        'read files; do NOT write files and do NOT act outside. Anything that needs an action, '
        'describe it for the owner to do.'
    ),
    'auto': (
        'Permission level of this scheduled job: MAY WRITE FILES. Read real data through MCP and '
        'write draft files in the vault, but do NOT create orders, spend money, run ads, publish '
        'posts or send messages outside.'
    ),
    # The owner chose this level when creating the job, so no warning speech. The one thing the
    # model cannot guess is that nobody is watching this run to answer a question.
    'full': (
        'Permission level of this scheduled job: FULL. The owner granted it, so do the job with the '
        'connected tools, outside actions included. Nobody is there to approve or answer a question '
        'at this step: if you can do it, do it and report what you did; if you cannot, say plainly '
        'it was not done and why. Never ask back and wait.'
    ),
}
_ANSWER_STYLE = (
    ' Do the work below, then WRITE a SHORT answer like a chat message to the owner (in the '
    'language the job is written in, no tables, no long dashes). Report what came out, not what '
    'you are about to do. '
)
# Added for a repeating job: a watcher with nothing new stays out of the chat.
_QUIET_RULE = (
    '\n\nThis job repeats. If its task is to watch or check for something and this run found '
    'nothing new and nothing that needs the owner, answer only [SILENT]. A job whose task is to '
    'send a report always reports.'
)


class RemindersFeature:
    def __init__(self, deps: RemindersDeps):
        self.deps = deps
        # One task run at a time (each may run an engine for up to an hour).
        self.lock = asyncio.Lock()
        # Scripts queue on their own lock: they call no model and end within the script timeout,
        # so they should not wait behind an hour-long task. They still run one at a time, since two
        # scripts may share state files.
        self.script_lock = asyncio.Lock()
        self._io = asyncio.Lock()  # one writer of reminders.json at a time
        # Ids of task/script reminders running in the background, so a tick does not fire them
        # twice; their start times (the Office page shows them); the asyncio tasks themselves, so
        # a shutdown can wait for them; and ids the owner stopped mid-run.
        self._dang_chay: set = set()
        self._started: dict = {}
        self._background: set = set()
        self._stopped: set = set()
        self.router = self._make_router()

    # ---- storage ----

    def _naota_dir(self, brain: str) -> Path:
        return Path(self.deps.brain_root(brain)) / 'Naota'

    def _path(self, brain: str) -> Path:
        return self._naota_dir(brain) / 'reminders.json'

    def _script_folder(self, brain: str) -> Path:
        return self._naota_dir(brain) / 'scripts'

    def _load(self, brain: str) -> dict:
        """The brain's store, or an empty one when the file is missing or unreadable."""
        with contextlib.suppress(Exception):
            path = self._path(brain)
            if path.exists():
                stored = json.loads(path.read_text(encoding='utf-8'))
                if isinstance(stored, dict) and isinstance(stored.get('reminders'), list):
                    return stored
        return {'reminders': [], 'updated': 0.0}

    def _save(self, brain: str, store: dict) -> None:
        store['updated'] = _now()
        text = json.dumps(store, ensure_ascii=False, indent=2)
        self.deps.atomic_write_text(self._path(brain), text)

    def _record(self, store: dict, rid: str):
        for rem in store.get('reminders', []):
            if rem.get('id') == rid:
                return rem
        return None

    def _script_path(self, brain: str, script: str) -> Path:
        """The real path of a script job's file. Only a bare file name that exists directly in
        <brain>/Naota/scripts and has a runner (or is executable) is accepted; anything else
        raises ValueError."""
        name = str(script or '').strip().replace('\\', '/')
        if not name:
            raise ValueError(
                localefmt.chu(
                    "mode 'script' cần tên file trong Naota/scripts",
                    "mode 'script' needs a file name in Naota/scripts",
                )
            )
        if name.startswith('.') or '/' in name:
            raise ValueError(
                localefmt.chu(
                    'script chỉ nhận TÊN FILE trong Naota/scripts (không đường dẫn)',
                    'script only takes a FILE NAME in Naota/scripts (no path)',
                )
            )
        folder = self._script_folder(brain)
        try:
            real = (folder / name).resolve()
            real_folder = folder.resolve()
        except Exception:
            raise ValueError(localefmt.chu('đường dẫn script không hợp lệ', 'invalid script path'))
        if real.parent != real_folder or not real.is_file():
            raise ValueError(
                localefmt.chu(
                    f"không thấy script '{name}' trong Naota/scripts",
                    f"script '{name}' not found in Naota/scripts",
                )
            )
        suffix = real.suffix
        if suffix.lower() not in _RUNNERS and not os.access(real, os.X_OK):
            raise ValueError(
                localefmt.chu(
                    f"đuôi '{suffix}' chưa hỗ trợ (dùng .py/.sh/.ps1/.js/.bat)",
                    f"extension '{suffix}' is not supported (use .py/.sh/.ps1/.js/.bat)",
                )
            )
        return real

    def notify_status(self) -> tuple:
        """(ready, reason): whether a result can reach the owner. With no check wired in (tests, a
        minimal embed) the answer is yes; the check failing is not a reason to block either."""
        check = self.deps.notify_ready
        if not check:
            return True, ''
        try:
            ready, reason = check()
            return bool(ready), str(reason or '')
        except Exception:
            return True, ''

    # ---- create, edit, remove (synchronous; async callers hold self._io) ----

    def _create(
        self,
        brain: str,
        text: str,
        *,
        delay_min=None,
        at=None,
        due_at=None,
        chat_id='',
        mode='notify',
        repeat_min=0,
        label='',
        cron=None,
        script='',
        created_by='user',
        allow_no_channel=False,
        muc_quyen=None,
        remember_last=False,
        speak=False,
        call=False,
        bot_id='',
        agent='',
    ) -> dict:
        if mode not in _MODES:
            mode = 'notify'
        level = _normalize_level(muc_quyen)
        # notify and task jobs only exist to tell somebody. With no channel they would run on time
        # and drop the result; better to say now what is missing. A script job is a monitor and
        # silence is normal for it.
        if mode != 'script' and not allow_no_channel:
            ready, reason = self.notify_status()
            if not ready:
                raise NotifyNotReady(
                    reason or localefmt.chu('chưa có kênh gửi', 'no delivery channel yet')
                )
        text = (text or '').strip()
        refusal = _too_long_refusal(text)
        if refusal:
            raise ValueError(refusal)
        script_name = ''
        if mode == 'script':
            script_name = self._script_path(brain, script).name  # fail at creation, not later
            text = text or f'chạy script {script_name}'
        elif not text:
            raise ValueError(
                localefmt.chu('Thiếu nội dung nhắc (text)', 'Missing reminder content (text)')
            )
        expr = '' if _blank(cron) else str(cron).strip()
        if expr:
            expr = cron_util.validate_cron(expr)
            due = cron_util.cron_next(expr, _now(), VN_TZ())
            every = 0  # cron replaces repeat_min
        else:
            due = resolve_due(delay_min=delay_min, at=at, due_at=due_at)
            if _beyond_horizon(due):
                raise ValueError(_too_far())
            every = _whole_minutes(repeat_min)
        voiced = mode != 'script'
        record = {
            'id': f'r_{uuid.uuid4().hex[:10]}',
            'text': text,
            'mode': mode,
            'due_at': float(due),
            'chat_id': str(chat_id or ''),
            'repeat_min': every,
            'cron': expr,
            'script': script_name,
            'label': (label or '')[:120],
            'status': 'pending',
            'muc_quyen': level,
            'remember_last': bool(remember_last),
            'speak': voiced and bool(speak),
            # rings the open dashboard as an incoming call at its time (dashboard/incoming-call.js)
            'call': voiced and bool(call),
            'created_by': created_by,
            'created_at': _now(),
            'fired_at': 0.0,
            'result': '',
            'error': '',
        }
        # Made during a dedicated chatbot's turn: the Tasks page files it under that bot.
        owner_bot = str(bot_id or '').strip()
        if _BOT_ID_RE.fullmatch(owner_bot):
            record['bot_id'] = owner_bot
        # Made in a partner chat: it runs as that assistant and is filed under it.
        partner = agent_slug(agent)
        if partner:
            record['agent'] = partner
        store = self._load(brain)
        store.setdefault('reminders', []).append(record)
        self._trim(store)
        self._save(brain, store)
        self._register(brain)
        return record

    @staticmethod
    def _trim(store: dict) -> None:
        """Keep at most _KEEP_MAX records: live ones always, then finished ones, oldest first."""
        everything = store['reminders']
        if len(everything) <= _KEEP_MAX:
            return
        everything.sort(key=lambda r: (r.get('status') not in _LIVE, float(r.get('created_at', 0))))
        live = [r for r in everything if r.get('status') in _LIVE]
        closed = [r for r in everything if r.get('status') not in _LIVE]
        store['reminders'] = (live + closed)[:_KEEP_MAX]

    def _view(self, rem: dict, tz=None) -> dict:
        """The public shape of one reminder. A caller rendering a whole list passes `tz` so the
        timezone is looked up once (see `_clock_text`)."""
        zone = tz or VN_TZ()
        expr = rem.get('cron', '') or ''
        view = {key: rem.get(key) for key in ('id', 'text', 'label', 'mode', 'status', 'due_at')}
        upcoming = []
        if expr and rem.get('status') == 'pending':
            upcoming = next_runs(expr, tz=zone)
        view.update(
            due_human=_clock_text(rem.get('due_at', 0), zone),
            chat_id=rem.get('chat_id'),
            repeat_min=rem.get('repeat_min', 0),
            cron=expr,
            # "0 7 * * *" in words: a bare expression does not tell the owner when it runs.
            cron_human=cron_util.describe_cron(expr) if expr else '',
            script=rem.get('script', ''),
            fired_at=rem.get('fired_at', 0),
            # A record made before levels existed shows the level it will actually run at.
            muc_quyen=muc_quyen_cua(rem),
            remember_last=bool(rem.get('remember_last')),
            speak=bool(rem.get('speak')),
            call=bool(rem.get('call')),
            # bot_id: the chatbot whose turn made it ('' = the owner or NAOSO Core).
            created_by=rem.get('created_by', ''),
            bot_id=rem.get('bot_id', ''),
            # the Partners-page assistant it runs as ('' = NAOSO)
            agent=rem.get('agent', ''),
            next_runs=upcoming,
            result=(rem.get('result') or '')[:500],
            error=rem.get('error', ''),
            # slots skipped because an earlier run was late or long
            missed_total=int(rem.get('missed_total') or 0),
            missed_last=int(rem.get('missed_last') or 0),
            # a pending network retry: which one comes next, out of how many
            retry_count=int(rem.get('retry_count') or 0),
            retry_max=len(RETRY_DELAYS_S),
            # the Tasks page turns the run button into a stop button while this is true
            running=rem.get('id') in self._dang_chay,
        )
        return view

    def update(
        self,
        brain: str,
        rid: str,
        *,
        text=None,
        label=None,
        mode=None,
        chat_id=None,
        cron=None,
        at=None,
        delay_min=None,
        due_at=None,
        muc_quyen=None,
        remember_last=None,
        speak=None,
        call=None,
        agent=None,
    ) -> dict:
        """Edit a live reminder; returns {"ok", "error", "reminder"}. Only the fields passed change
        (None keeps one), so a partial edit works. A new time recomputes due_at at once.

        `agent` hands the job to a Partners-page assistant (a slug); AGENT_CLEAR gives it back to
        NAOSO Whether that assistant exists is checked by the caller, which knows the layout."""
        store = self._load(brain)
        rec = self._record(store, rid)
        if rec is None:
            return _refused('không thấy nhắc hẹn này', 'reminder not found')
        if rec.get('status') not in _LIVE:
            return _refused(
                'chỉ sửa được nhắc đang chờ (mục đã xong/đã huỷ thì tạo mới)',
                'only pending reminders can be edited (create a new one for done/cancelled items)',
            )
        if not _blank(text):
            refusal = _too_long_refusal(text)
            if refusal:
                return {'ok': False, 'error': refusal}
            rec['text'] = str(text)
        if label is not None:
            rec['label'] = str(label)[:120]
        if not _blank(mode):
            wanted = str(mode).strip().lower()
            if wanted not in _MODES:
                return _refused(f'kiểu không hợp lệ: {mode}', f'invalid type: {mode}')
            # A script job keeps its kind (switching would lose its file), but the rest of the
            # edit still applies; turning another job into a script needs a file, so a new job.
            if rec.get('mode') != 'script':
                if wanted == 'script':
                    return _refused(
                        'đổi sang job script thì tạo mới (cần chọn file script)',
                        'to switch to a script job, create a new one (a script file must be chosen)',
                    )
                rec['mode'] = wanted
        if chat_id is not None:
            rec['chat_id'] = str(chat_id)
        if not _blank(muc_quyen):
            level = str(muc_quyen).strip().lower()
            if level not in VALID_MUC_QUYEN:
                return _refused(
                    f'mức quyền không hợp lệ: {muc_quyen}', f'invalid permission level: {muc_quyen}'
                )
            rec['muc_quyen'] = level
        if not _blank(agent):
            asked = str(agent).strip()
            if asked == AGENT_CLEAR:
                rec.pop('agent', None)
            elif agent_slug(asked):
                rec['agent'] = agent_slug(asked)
            else:
                return _refused(
                    f'tên trợ lý không hợp lệ: {asked}', f'invalid assistant slug: {asked}'
                )
        # Voice and call do not apply to a script job, whatever the form sends.
        voiced = rec.get('mode') != 'script'
        switches = {'remember_last': remember_last, 'speak': speak, 'call': call}
        for key, raw in switches.items():
            if raw is not None:
                rec[key] = _truthy(raw) and (voiced or key == 'remember_last')
        retimed = not all(_blank(value) for value in (cron, at, delay_min, due_at))
        if retimed:
            refusal = _retime(rec, cron, at, delay_min, due_at)
            if refusal:
                return {'ok': False, 'error': refusal}
        rec['error'] = ''  # the last run's error no longer describes the edited job
        if retimed:
            # a new time replaces a pending network retry: the next run is a fresh firing
            _drop_retry(rec)
        self._save(brain, store)
        return {'ok': True, 'error': '', 'reminder': self._view(rec)}

    def delete(self, brain: str, rid: str) -> bool:
        """Remove a record for good (cancel keeps it in the history). True when one was removed."""
        store = self._load(brain)
        before = store.get('reminders', [])
        kept_records = [r for r in before if r.get('id') != rid]
        if len(kept_records) == len(before):
            return False
        store['reminders'] = kept_records
        self._save(brain, store)
        return True

    def cancel(self, brain: str, rid: str) -> bool:
        """Mark a live reminder cancelled. True when something changed."""
        store = self._load(brain)
        changed = False
        for rem in store.get('reminders', []):
            if rem.get('id') == rid and rem.get('status') in _LIVE:
                rem['status'] = 'cancelled'
                changed = True
        if changed:
            self._save(brain, store)
        return changed

    def _views_by_due(self, brain: str, statuses) -> list:
        chosen = [r for r in self._load(brain).get('reminders', []) if r.get('status') in statuses]
        chosen.sort(key=lambda r: float(r.get('due_at') or 0))
        zone = VN_TZ()  # once for the list
        return [self._view(r, zone) for r in chosen]

    def live_views(self, brain: str) -> list:
        """Pending and paused reminders of a brain, soonest first. The Tasks page lists both; a
        paused one shows its switch off instead of disappearing."""
        return self._views_by_due(brain, _LIVE)

    def pending_views(self, brain: str) -> list:
        """Pending reminders of a brain, soonest first, for the all-brains Tasks view (/viec/all)
        without main.py reaching into the private store helpers."""
        return self._views_by_due(brain, ('pending',))

    def _live_one(self, store: dict, rid: str):
        rem = self._record(store, rid)
        if rem is None or rem.get('status') not in _LIVE:
            return None
        return rem

    def _change_live(self, brain: str, rid: str, change) -> dict:
        """Apply `change(rec)` to one live reminder and save. `change` returns a refusal to stop
        without saving, or None; the answer then carries the updated view."""
        store = self._load(brain)
        rec = self._live_one(store, rid)
        if rec is None:
            return _refused('không thấy nhắc hẹn đang chờ', 'no live reminder with that id')
        refusal = change(rec)
        if refusal:
            return refusal
        self._save(brain, store)
        return {'ok': True, 'reminder': self._view(rec)}

    def pause(self, brain: str, rid: str, paused: bool) -> dict:
        """Pause a reminder (the tick skips it) or resume it. On resume, a due time that went by
        meanwhile moves to the next regular run, so a skipped slot does not fire at once; a
        one-shot whose time passed fires on the next tick."""

        def switch(rec):
            rec['status'] = 'paused' if paused else 'pending'
            moment = _now()
            if not paused and float(rec.get('due_at') or 0) <= moment:
                rec['due_at'] = self._next_slot(rec, moment) or rec['due_at']

        return self._change_live(brain, rid, switch)

    def skip(self, brain: str, rid: str) -> dict:
        """Move a repeating reminder's next run to the one after it."""

        def step_over(rec):
            due = float(rec.get('due_at') or _now())
            probe = {**rec, 'retry_of': None, 'due_at': due}
            following = self._next_slot(probe, max(due, _now()))
            if not following:
                return _refused(
                    'nhắc một lần không có lần sau để bỏ qua, hãy huỷ',
                    'a one-time reminder has no next run to skip; cancel it instead',
                )
            rec['due_at'] = following
            _drop_retry(rec)
            return None

        return self._change_live(brain, rid, step_over)

    async def run_now(self, brain: str, rid: str) -> dict:
        """Fire a live reminder now, off its schedule. The copy's slot is now, so the next
        scheduled run keeps its own once-only key and a repeating schedule counts from here."""
        async with self._io:
            rec = self._live_one(self._load(brain), rid)
        if rec is None:
            return _refused('không thấy nhắc hẹn đang chờ', 'no live reminder with that id')
        if rid in self._dang_chay:
            return _refused('nhắc này đang chạy', 'this reminder is already running')
        copy = {**rec, 'due_at': _now()}
        _drop_retry(copy)
        if copy.get('mode') in ('task', 'script'):
            self._chay_nen(brain, copy)
        else:
            await self._fire(brain, copy)
        return {'ok': True}

    def stop(self, rid: str) -> dict:
        """End the run of a reminder going right now. It is not retried and posts nothing; a
        repeating reminder keeps its schedule, a one-shot ends cancelled."""
        if rid not in self._dang_chay:
            return _refused('nhắc này không đang chạy', 'this reminder is not running')
        self._stopped.add(rid)
        return {'ok': True, 'cancelled': cancel_all(f'reminder:{rid}')}

    def running_now(self, brain: str) -> dict:
        """{id: started_at} of this brain's reminders running right now."""
        mine = {str(r.get('id')) for r in self._load(brain).get('reminders', [])}
        return {
            rid: float(self._started.get(rid) or 0)
            for rid in list(self._dang_chay)
            if str(rid) in mine
        }

    def move(self, from_brain: str, to_brain: str, rid: str) -> dict:
        """Move a reminder to another brain with its id and every field. The target is written
        before the source is cleaned, so a crash in between leaves a duplicate, never a loss."""
        try:
            source_root = Path(self.deps.brain_root(from_brain)).resolve()
            target_root = Path(self.deps.brain_root(to_brain)).resolve()
        except Exception:
            return _refused('brain không hợp lệ', 'invalid brain')
        if str(source_root) == str(target_root):
            return _refused(
                'brain nguồn và đích trùng nhau', 'source and target brain are the same'
            )
        source = self._load(from_brain)
        record = self._record(source, rid)
        if record is None:
            return _refused(
                'không thấy nhắc hẹn ở brain nguồn', 'reminder not found in the source brain'
            )
        target = self._load(to_brain)
        target.setdefault('reminders', []).append(record)
        self._save(to_brain, target)
        source['reminders'] = [r for r in source.get('reminders', []) if r.get('id') != rid]
        self._save(from_brain, source)
        self._register(to_brain)
        return {'ok': True}

    def _register(self, brain: str) -> None:
        hook = self.deps.register_brain
        if not hook:
            return
        try:
            hook(brain)
        except Exception as exc:
            print(
                f'[reminders] register brain {brain}: {type(exc).__name__}: {exc}', file=sys.stderr
            )

    # ---- scheduler ----

    def _tick_brains(self) -> list:
        """The brains one tick visits, one per real folder: "brain" and the default brain's path
        are the same place, and visiting it twice would read its store twice."""
        try:
            names = [*(self.deps.scheduler_brains() or []), 'brain']
        except Exception:
            names = ['brain']
        roots, chosen = set(), []
        for name in names:
            try:
                root = kept.resolved(self.deps.brain_root(name))  # cached, safe on the event loop
            except Exception:
                continue
            if root not in roots:
                roots.add(root)
                chosen.append(name)
        return chosen

    async def tick(self) -> None:
        for brain in self._tick_brains():
            try:
                await self._tick_brain(brain)
            except Exception as exc:
                print(f'[reminders tick {brain}] {type(exc).__name__}: {exc}', file=sys.stderr)

    async def _tick_brain(self, brain: str) -> None:
        now = _now()
        async with self._io:
            stored = self._load(brain).get('reminders', [])
        due = [
            r for r in stored if r.get('status') == 'pending' and float(r.get('due_at', 0)) <= now
        ]
        due.sort(key=lambda r: float(r.get('due_at', 0)))
        started = 0
        for rem in due:
            if started >= _FIRES_PER_TICK:
                break
            if rem.get('mode') not in ('task', 'script'):
                await self._fire(brain, rem)
            elif rem.get('id') in self._dang_chay or self._khoa(rem.get('mode')).locked():
                continue  # its lane is busy; the next tick picks it up (not counted)
            else:
                # In the background: a task can run for an hour, and awaiting it here would hold
                # back every notify reminder after it, plus the loops and Kanban of the same pass.
                self._chay_nen(brain, rem)
            started += 1

    def _khoa(self, mode) -> asyncio.Lock:
        """The lock a background reminder of this mode queues on (see `script_lock`)."""
        if mode == 'script':
            return self.script_lock
        return self.lock

    def _chay_nen(self, brain: str, rem: dict) -> None:
        """Start firing `rem` as a background asyncio task and keep track of it."""
        rid = rem.get('id')
        self._dang_chay.add(rid)
        self._started[rid] = time.time()

        async def runner():
            try:
                await self._fire(brain, rem)
            except Exception as exc:
                print(
                    f'[reminders] nhắc {rid} chạy nền lỗi: {type(exc).__name__}: {exc}',
                    file=sys.stderr,
                )
            finally:
                self._dang_chay.discard(rid)
                self._started.pop(rid, None)

        job = asyncio.get_running_loop().create_task(runner())
        self._background.add(job)
        job.add_done_callback(self._background.discard)

    async def cho_viec_nen(self) -> None:
        """Wait until every background reminder has finished (tests, server shutdown)."""
        while self._background:
            await asyncio.gather(*tuple(self._background), return_exceptions=True)

    # ---- one firing ----

    async def _fire(self, brain: str, rem: dict) -> None:
        mode = rem.get('mode', 'notify')
        # A network retry keeps the slot of the firing it repeats.
        slot = rem.get('retry_of') or rem.get('due_at') or ''
        attempt = int(rem.get('retry_count') or 0)
        started = _now()
        if mode == 'task':
            outcome = await self._fire_task(brain, rem, slot, attempt)
        elif mode == 'script':
            outcome = await self._fire_script(brain, rem)
        else:
            message = localefmt.chu('⏰ Nhắc bạn: ', '⏰ Reminder: ') + rem.get('text', '')
            outcome = _Outcome(
                message=message,
                notice={
                    'title': notice_text.clean_line(message)[: notice_text.TITLE_MAX],
                    'group': 'reminder',
                },
            )
        if outcome.stopped:
            outcome.post = False
        delivered, send_err = True, ''
        if outcome.post:
            delivered, send_err = await self._deliver(brain, rem, outcome, slot, attempt, started)
        if outcome.stopped:
            state = 'stopped'
        elif outcome.retry_at:
            state = 'retry'
        elif outcome.failed or not delivered:
            state = 'fail'
        else:
            state = 'ok'
        title = rem.get('label') or rem.get('text', '')
        work_log.append(
            str(self.deps.brain_root(brain)),
            'reminder',
            str(rem.get('id') or ''),
            title,
            state,
            seconds=_now() - started,
            mode=mode,
        )
        async with self._io:
            store = self._load(brain)
            rec = self._record(store, rem.get('id'))
            if rec is not None:
                rec['fired_at'] = _now()
                rec['result'] = (outcome.body or '')[:RESULT_KEEP]
                rec['error'] = (outcome.error or ('' if delivered else send_err) or '')[:400]
                status = rec.get('status')
                if status == 'pending':
                    self._reschedule(rec, outcome, slot, attempt, delivered)
                elif (
                    status == 'failed' and rem.get('retry_of') and delivered and not outcome.failed
                ):
                    # a retry of a failed firing (from NAOSO Core) worked
                    rec['status'] = 'done'
                # Any other status: the owner cancelled or paused it while it ran (a task can run
                # for an hour). Only the result is recorded; rebuilding the schedule would bring
                # a cancelled reminder back to life.
            self._save(brain, store)

    async def _fire_task(self, brain: str, rem: dict, slot, attempt: int) -> _Outcome:
        rid = str(rem.get('id') or '')
        text = rem.get('text', '')
        level = muc_quyen_cua(rem)
        options = {}
        if rem.get('remember_last') and rem.get('result') and float(rem.get('fired_at') or 0) > 0:
            stamp = _clock_text(rem.get('fired_at'))
            options['previous'] = f'[{stamp}] ' + previous_result_text(str(rem.get('result') or ''))
        lateness = _now() - float(rem.get('due_at') or _now())
        if lateness >= _LATE_NOTICE_S:
            options['late_s'] = lateness
        partner = agent_slug(rem.get('agent'))
        if partner:
            options['agent'] = partner  # runs as the assistant it was made with
        job = ledger_job(rid, slot)
        body, err = '', ''
        async with self.lock:
            # Same once-only guard as a Kanban job (once_ledger.py): an outside action that went
            # through, or whose outcome is unknown, in an earlier attempt of THIS firing is not
            # repeated by a retry.
            turn = turn_context.bind(
                turn_context.make('reminder', chat_id=str(rem.get('chat_id') or ''), job=job)
            )
            run_token = _RUN_RID.set(rid)
            try:
                body, err = await self._scored_task_run(brain, rem, text, level, job, options)
            finally:
                _RUN_RID.reset(run_token)
                turn_context.reset(turn)
        body, meta = notice_text.split_block(body)
        outcome = _Outcome(body=body, error=err, failed=not (body or '').strip())
        if rid in self._stopped:
            # stopped from the Tasks page: no retry, nothing posted
            self._stopped.discard(rid)
            outcome.stopped = True
            outcome.error = localefmt.chu('đã dừng theo lệnh của bạn', 'stopped by you')
        elif err and outcome.failed:
            outcome.retry_at, reason = self._plan_retry(rem, err, attempt, job)
            if reason:
                outcome.error = f'{reason} | {err}'
        self._compose_task_message(brain, rem, outcome, meta, attempt)
        return outcome

    async def _scored_task_run(self, brain, rem, text, level, job, options) -> tuple:
        """Run the task inside a memory-writer span and the job scorecard, and let a repeating
        job learn its read recipe afterwards. Returns (body, error)."""
        rid = rem.get('id')
        root = self.deps.brain_root(brain)
        repeating = bool(rem.get('cron') or float(rem.get('repeat_min') or 0) > 0)
        short_text = ' '.join(str(text or '').split())[:80]
        # Memories written here are not stamped with whatever chat is open at the same time. The
        # scorecard (job_scorecard.py) finds the lightest model that does this job: an empty answer
        # counts against the model, an engine error does not, a stopped run counts for nothing.
        writer = memory_control.background_writer(root, level)
        with writer, job_scorecard.run(f"reminder:{rid or ''}", 'reminder', short_text) as score:
            recipe_token = _RECIPE_JOB.set(job if repeating else '')
            try:
                body, err = await self._run_task(brain, text, level, **options)
            finally:
                _RECIPE_JOB.reset(recipe_token)
            if repeating:
                await self._learn_recipe(root, job, rem, text, level, body)
            if rid in self._stopped:
                pass
            elif (body or '').strip():
                score.ok()
            elif err:
                score.fail(job_scorecard.CAUSE_OTHER, str(err)[:120])
            else:
                score.fail(job_scorecard.CAUSE_MODEL, 'chạy xong mà không trả gì')
        return body, err

    async def _learn_recipe(self, root, job, rem, text, level, body) -> None:
        """A repeating job records the read calls it made, to replay them next time
        (job_recipes.py). Only an optimisation: any trouble here is logged, never fatal."""
        worked = bool((body or '').strip()) and rem.get('id') not in self._stopped
        try:
            recipe_note = await asyncio.to_thread(
                job_recipes.finish, root, job, ok=worked, task=text, mode=level
            )
        except Exception as exc:  # noqa: BLE001
            print(f'[recipes] finish failed: {type(exc).__name__}: {exc}', file=sys.stderr)
            return
        if recipe_note:
            print(f'[recipes] {job_recipes.base_job(job)}: {recipe_note}', file=sys.stderr)

    def _compose_task_message(self, brain, rem, outcome: _Outcome, meta: dict, attempt: int):
        """Decide what a task firing posts and what the bell shows."""
        text = rem.get('text', '')
        name = notice_text.short_name(rem.get('label') or text)
        body, err = outcome.body, outcome.error
        if body and channel_context.is_silent_report(body):
            # A watcher with nothing to report: stored for review, not posted (same rule as
            # scripts, but only when the flag opens or closes the answer, since prose may quote it).
            outcome.post = False
            return
        if body:
            # Only the result is posted. The job text is an internal prompt (paths, roles,
            # procedure) and does not belong in the chat.
            outcome.message = body.strip()
            outcome.notice = _bell_notice('done', name, body, meta)
            return
        failed_lead = localefmt.chu(*_TASK_FAILED)
        retries = len(RETRY_DELAYS_S)
        if err and outcome.retry_at:
            # Likely back in a few minutes: say so on the first failure only, stay quiet on the
            # retries in between. The final outcome is always posted.
            if attempt:
                outcome.post = False
                return
            clock = _clock_text(outcome.retry_at)[:5]
            outcome.message = (
                failed_lead
                + err[:300]
                + '\n\n'
                + localefmt.chu(
                    f'Có vẻ là lỗi mạng. NAOSO tự thử lại lúc {clock} (lần 1/{retries}), '
                    'việc đã gửi đi rồi thì không gửi lại.',
                    f'This looks like a network error. NAOSO will try again at {clock} '
                    f'(attempt 1 of {retries}); anything already sent is not sent again.',
                )
            )
            outcome.notice = _bell_notice('retrying', name, err, meta, at=clock)
            return
        if not err:
            outcome.message = localefmt.chu(
                '⚠ Nhắc hẹn đã chạy nhưng không trả về nội dung.',
                '⚠ The reminder ran but returned nothing.',
            )
            outcome.notice = _bell_notice('empty', name, '', meta)
            return
        outcome.message = failed_lead + err[:300]
        outcome.notice = _bell_notice('failed', name, err, meta)
        if 0 < attempt <= retries:
            outcome.message += '\n\n' + localefmt.chu(
                f'Đã thử lại {attempt} lần vẫn lỗi.', f'Still failing after {attempt} retries.'
            )
        report = self.deps.incident_hook
        if report:
            with contextlib.suppress(Exception):
                report(
                    'reminder',
                    str(rem.get('id') or ''),
                    brain=brain,
                    title=str(rem.get('label') or text or '')[:160],
                    error=err,
                    request=text[:1500],
                    chat=str(rem.get('chat_id') or ''),
                )

    async def _fire_script(self, brain: str, rem: dict) -> _Outcome:
        script = rem.get('script', '')
        async with self.script_lock:
            stdout, stderr, code = await self._run_script(brain, script)
        name = notice_text.short_name(rem.get('label') or rem.get('script'))
        outcome = _Outcome(body=stdout, failed=code != 0)
        if code != 0:
            outcome.error = (stderr or stdout or '').strip()
            tail = outcome.error[-1500:]
            headline = localefmt.chu(
                f"⚠ Job script '{rem.get('script')}' lỗi (exit {code})",
                f"⚠ Script job '{rem.get('script')}' failed (exit {code})",
            )
            outcome.message = headline + (':\n' + tail if tail else '')
            outcome.notice = _bell_notice('failed', name, tail, {})
            return outcome
        printed = (stdout or '').strip()
        if not printed or SILENT_MARK in stdout:
            outcome.post = False  # nothing printed, or asked for silence
            return outcome
        outcome.message, meta = notice_text.split_block(printed[:_SCRIPT_POST_MAX])
        outcome.notice = _bell_notice('done', name, outcome.message, meta)
        return outcome

    async def _deliver(self, brain, rem, outcome: _Outcome, slot, attempt, started) -> tuple:
        """Post a firing's message (with an optional voice note) and, for a task, the pictures it
        made. Returns (sent, error)."""
        mode = rem.get('mode', 'notify')
        text = rem.get('text', '')
        chat = rem.get('chat_id', '')
        message = outcome.message
        voice = ''
        if rem.get('speak') and message and not message.startswith('⚠') and self.deps.make_voice:
            # "read it to me": the same words as a voice note, linked under the message (a player
            # on the web) and sent as a file where the channel needs one (Telegram).
            try:
                voice = (
                    await self.deps.make_voice(brain, text if mode == 'notify' else message) or ''
                )
            except Exception as exc:
                print(
                    f'[reminders] voice note failed: {type(exc).__name__}: {exc}', file=sys.stderr
                )
            if voice:
                message += _VOICE_LINK.format(voice)
        is_warning = bool(outcome.error) or message.startswith('⚠')
        # The card the web chat draws (dashboard/chat-viec.js). It has its own icon and title row,
        # so the web copy drops the emoji and the "Reminder:" lead.
        card = {
            'kind': 'reminder',
            'status': 'failed' if is_warning else 'done',
            'title': str(rem.get('label') or text or '')[:160],
            'id': str(rem.get('id') or ''),
        }
        if rem.get('call') and not is_warning:
            card['call'] = '1'  # rings the open dashboard (dashboard/incoming-call.js)
        if mode == 'notify':
            web = text + (_VOICE_LINK.format(voice) if voice else '')
        elif message.startswith('⚠ '):
            web = message[2:]
        else:
            web = message
        send = self.deps.send_telegram
        try:
            extras = self._send_extras(send, brain, rem, card, web, message, outcome, slot, attempt)
            # Telegram is plain text: a task answer may carry NAOTA_* control blocks from the
            # shared system prompt, which must not show up raw.
            delivered, send_err = await send(
                chat, channel_context.strip_control_blocks(message), **extras
            )
        except Exception as exc:
            delivered, send_err = False, f'{type(exc).__name__}: {exc}'
        if voice and self.deps.send_file:
            try:
                path = str(Path(self.deps.brain_root(brain)) / voice)
                await self.deps.send_file(chat, path, brain)
            except Exception as exc:
                print(
                    f'[reminders] voice note not sent: {type(exc).__name__}: {exc}', file=sys.stderr
                )
        if mode == 'task' and delivered and not is_warning and self.deps.send_file:
            await self._post_run_pictures(brain, rem, outcome.body, started)
        return delivered, send_err

    @staticmethod
    def _send_extras(send, brain, rem, card, web, message, outcome, slot, attempt) -> dict:
        """The keyword arguments this sender understands, out of card, brain, dedup key, bell
        notice and reply buttons."""
        extras = {}
        if _nhan_kw(send, 'viec'):
            extras.update(viec=card, web=channel_context.strip_control_blocks(web))
        if _nhan_kw(send, 'brain'):
            # The reminder's own brain (an empty chat_id lands in its NAOSO Core) and one key per
            # firing, so a send repeated after a crash is filed once. A network retry posts a new
            # message about the same firing, so it gets its own key: otherwise the inbox would drop
            # the answer as a duplicate of the error posted before it.
            extras['brain'] = brain
            extras['dedup'] = f"rem:{rem.get('id', '')}:{slot}" + (
                f':r{attempt}' if attempt else ''
            )
        if outcome.notice and _nhan_kw(send, 'notice'):
            extras['notice'] = outcome.notice
        # NAOTA_ASK / NAOTA_CARD buttons become tap buttons on the owner's Telegram.
        buttons = channel_context.reply_buttons(message)
        if buttons and _nhan_kw(send, 'buttons'):
            extras['buttons'] = buttons
        return extras

    def _reschedule(
        self, rec: dict, outcome: _Outcome, slot, attempt: int, delivered: bool
    ) -> None:
        """Set what comes next for a pending reminder that just fired: a network retry of the
        same firing, the next cron or repeat slot, or the end of a one-shot."""
        expr = rec.get('cron')
        every = int(rec.get('repeat_min') or 0)
        if outcome.retry_at:
            # Same slot (and so the same once-only key) as the firing it repeats.
            rec.update(
                retry_of=slot,
                retry_count=attempt + 1,
                due_at=float(outcome.retry_at),
                status='pending',
            )
            return
        _drop_retry(rec)
        rec['last_slot'] = slot  # an incident retry reruns this firing under the same key
        # Slots that went by while this firing waited or ran are skipped, as always, but counted
        # and logged, so "every minute" quietly becoming every few minutes shows up.
        skipped = missed_slots(rec, float(slot or 0), _now())
        if skipped:
            rec['missed_last'] = skipped
            rec['missed_total'] = int(rec.get('missed_total') or 0) + skipped
            rec['missed_at'] = _now()
            print(
                f"[reminders] {rec.get('id')}: {skipped} lần chạy bị lỡ vì lượt trước trễ/chạy lâu",
                file=sys.stderr,
            )
        if expr:
            try:
                rec['due_at'] = cron_util.cron_next(expr, _now(), VN_TZ())
                rec['status'] = 'pending'
            except Exception as exc:
                rec['status'] = 'failed'
                rec['error'] = (rec.get('error', '') + f' | cron lỗi: {exc}')[:400]
        elif every > 0:
            # From the firing's own slot, not a retry's time, so retries do not shift the cycle.
            start = float(slot or rec.get('due_at') or _now())
            rec['due_at'] = _first_after(start, every * 60.0, _now())
            rec['status'] = 'pending'
        elif outcome.stopped:
            rec['status'] = 'cancelled'
        else:
            # A run with no usable answer is failed even when the warning about it went out.
            rec['status'] = 'done' if delivered and not outcome.failed else 'failed'

    def _next_slot(self, rem: dict, now: float) -> float:
        """The next regular firing of a repeating reminder after `now`; 0 for a one-shot."""
        expr = rem.get('cron')
        if expr:
            try:
                return float(cron_util.cron_next(expr, now, VN_TZ()))
            except Exception:
                return 0.0
        every = int(rem.get('repeat_min') or 0)
        if every <= 0:
            return 0.0
        start = float(rem.get('retry_of') or rem.get('due_at') or now)
        return _first_after(start, every * 60.0, now)

    def _plan_retry(self, rem: dict, err: str, attempt: int, job: str) -> tuple:
        """(retry_at, note) for a task run that failed with `err` and gave no answer.

        retry_at > 0 schedules another attempt of the same firing. There is none when the error
        is not a network one, the retries are used up, the next regular run comes about as soon,
        or an outside action of this firing has an unknown outcome; nobody is there to ask, so
        the owner checks, and `note` says why."""
        if rem.get('mode') != 'task' or attempt >= len(RETRY_DELAYS_S):
            return 0.0, ''
        if not is_transient_error(err):
            return 0.0, ''
        try:
            uncertain = once_ledger.unknowns(job)
        except Exception as exc:
            print(
                f'[reminders] once ledger unreadable: {type(exc).__name__}: {exc}', file=sys.stderr
            )
            uncertain = []
        if uncertain:
            targets = '; '.join(str(u.get('target') or u.get('tool') or '') for u in uncertain)[
                :300
            ]
            return 0.0, localefmt.chu(
                'Không tự thử lại vì một thao tác ra ngoài có thể đã chạy '
                f'({targets}). Kiểm tra rồi chạy lại bằng tay',
                'Not retried automatically: an outside action may already have gone through '
                f'({targets}). Check it, then run it again by hand',
            )
        now = _now()
        retry_at = now + RETRY_DELAYS_S[attempt]
        upcoming = self._next_slot(rem, now)
        if upcoming and upcoming <= retry_at + 60:
            return 0.0, ''  # the scheduled run is about as close: it does the work
        return retry_at, ''

    async def _run_script(self, brain: str, script: str):
        """Run a no-model job: a file from Naota/scripts. Returns (stdout, stderr, exit_code), with
        exit_code -1 when it could not run (bad name, missing runner, start error, timeout)."""
        try:
            path = self._script_path(brain, script)
        except ValueError as exc:
            return '', str(exc), -1
        runner = _RUNNERS.get(path.suffix.lower())
        if runner:
            program = runner[0]
            located = shutil.which(program)
            if not located and not Path(program).exists():
                return (
                    '',
                    localefmt.chu(
                        f"thiếu trình chạy '{program}' cho {path.suffix}",
                        f"missing runner '{program}' for {path.suffix}",
                    ),
                    -1,
                )
            argv = [located or program, *runner[1:], str(path)]
        else:
            argv = [str(path)]  # an executable with a shebang, checked when the job was made
        root = self.deps.brain_root(brain)
        env = {**os.environ, 'NAOTA_BRAIN_ROOT': str(root)}
        try:
            child = await asyncio.create_subprocess_exec(
                *argv,
                cwd=root,
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **winproc.kwargs_no_window(),
            )
        except Exception as exc:
            reason = f'{type(exc).__name__}: {exc}'
            return (
                '',
                localefmt.chu(
                    f'không chạy được script: {reason}', f'could not run the script: {reason}'
                ),
                -1,
            )
        try:
            raw_out, raw_err = await asyncio.wait_for(child.communicate(), timeout=_SCRIPT_WALL_S)
        except asyncio.TimeoutError:
            with contextlib.suppress(Exception):
                child.kill()
            return (
                '',
                localefmt.chu(
                    f'script quá {_SCRIPT_WALL_S}s → đã kill',
                    f'script exceeded {_SCRIPT_WALL_S}s → killed',
                ),
                -1,
            )
        code = -1 if child.returncode is None else child.returncode
        return _decode(raw_out), _decode(raw_err), code

    async def _post_run_pictures(self, brain: str, rem: dict, body: str, t0: float) -> int:
        """Send the pictures a task run made to the chat that asked, on channels that need the
        file (a scheduled ads report drawn as an image once reached Zalo as text only).

        Only images the answer names AND that were written during this run, at most
        RUN_IMAGES_MAX, each under RUN_IMAGE_MAX_BYTES. The web chat already shows embedded images
        and its send_file answers "no file channel". A picture that fails never fails the
        reminder: the text is out, the reason is logged. Returns how many were sent."""
        try:
            root = str(self.deps.brain_root(brain))
            found = channel_context.collect_turn_files(
                body or '', [], t0, cwd=root, vault_root=root
            )
        except Exception as exc:  # noqa: BLE001
            print(
                f'[reminders] collecting run images failed: {type(exc).__name__}: {exc}',
                file=sys.stderr,
            )
            return 0
        delivered = 0
        for item in found:
            path = str((item.get('path') if isinstance(item, dict) else item) or '')
            picture = Path(path)
            if delivered >= RUN_IMAGES_MAX or picture.suffix.lower() not in _IMAGE_SUFFIXES:
                continue
            try:
                if picture.stat().st_size > RUN_IMAGE_MAX_BYTES:
                    continue
                answer = await self.deps.send_file(rem.get('chat_id', ''), path, brain)
                if not isinstance(answer, tuple):
                    continue
                if answer and answer[0]:
                    delivered += 1
                elif len(answer) > 1 and answer[1] not in _QUIET_SEND_ERRORS:
                    print(
                        f'[reminders] image {picture.name} not sent: {answer[1]}', file=sys.stderr
                    )
            except Exception as exc:  # noqa: BLE001
                print(
                    f'[reminders] image {picture.name} not sent: {type(exc).__name__}: {exc}',
                    file=sys.stderr,
                )
        return delivered

    async def _replay_recipe(self, brain: str, text: str, mq: str, job: str) -> str:
        """Replay a repeating job's recipe of read calls (job_recipes.py) before the model starts.
        Returns the prompt block with the results, or '' when there is no usable recipe today or
        a step failed (the run then goes the normal way and is recorded afresh)."""
        try:
            root = self.deps.brain_root(brain)
            job_recipes.begin(job)
            recipe = await asyncio.to_thread(job_recipes.load, root, job)
            steps = job_recipes.plan(recipe, text, mq)
            if not steps:
                return ''
            import mcp_hub

            job_recipes.pause(job)
            results, reason = None, 'failed'
            try:
                _specs, route = await mcp_hub.discover_all(mq, vault_root=root)
                results, reason = await asyncio.wait_for(
                    job_recipes.replay(steps, route), timeout=_RECIPE_REPLAY_TIMEOUT_S
                )
            except Exception as exc:  # noqa: BLE001 - fall back to the normal run
                print(
                    f'[recipes] replay failed for {job_recipes.base_job(job)}: '
                    f'{type(exc).__name__}: {exc}',
                    file=sys.stderr,
                )
            await asyncio.to_thread(
                job_recipes.replay_done, root, job, bool(results), reason, steps
            )
            if not results:
                return ''
            return job_recipes.prompt_block(results)
        except Exception as exc:  # noqa: BLE001 - an optimisation never fails the job
            print(f'[recipes] prefetch skipped: {type(exc).__name__}: {exc}', file=sys.stderr)
            return ''

    async def _assistant_model(self, brain: str, agent: str) -> Optional[dict]:
        """{provider, model, reasoning} of the assistant a job runs as; None keeps the background
        model."""
        if not agent or not self.deps.agent_job_spec or not self.deps.aux_swap_spec:
            return None
        try:
            # on a worker thread: it reads the assistant's file
            model_spec = await asyncio.to_thread(self.deps.agent_job_spec, brain, agent)
        except Exception as exc:  # noqa: BLE001 - the job still runs on the background model
            print(
                f"[reminders] assistant '{agent}' model unreadable, background model: "
                f'{type(exc).__name__}: {exc}',
                file=sys.stderr,
            )
            return None
        if isinstance(model_spec, dict) and model_spec.get('provider'):
            return model_spec
        return None

    async def _system_prompt(self, brain: str, agent: str) -> tuple:
        """(prompt, as_agent). A job made in a partner chat works as that assistant (role, body,
        memory, owner rules); if the assistant is gone it runs as plain NAOSO Both prompts are
        built on a worker thread: building reads every skill, agent and plugin of the brain, and on
        the event loop that froze the whole server for seconds."""
        system, as_partner = None, False
        if agent and self.deps.build_agent_prompt:
            try:
                system = await asyncio.to_thread(self.deps.build_agent_prompt, brain, agent)
                as_partner = True
            except Exception as exc:
                print(
                    f"[reminders] assistant '{agent}' unavailable, running as NAOSO: "
                    f'{type(exc).__name__}: {exc}',
                    file=sys.stderr,
                )
                system = None
        if system is None:
            try:
                system = await asyncio.to_thread(self.deps.build_system_prompt, brain)
            except Exception:
                system = ''
        return system, as_partner

    def _allowed_tools(self, level: str) -> list:
        """File tools for the level plus the MCP name patterns. Bash, Web and Task are not in it,
        so a lighter run cannot reach them."""
        tools = list(self.deps.safe_tools if level == 'auto' else self.deps.readonly_tools)
        if self.deps.mcp_allow_patterns:
            with contextlib.suppress(Exception):
                tools.extend(self.deps.mcp_allow_patterns() or [])
        return tools

    async def _run_task(
        self,
        brain: str,
        text: str,
        muc_quyen: str = '',
        previous: str = '',
        late_s: float = 0.0,
        intro: str = '',
        agent: str = '',
    ):
        """Run the job of a task reminder now. Returns (result, error).

        The level bounds its reach, as for loops: suggest reads (files, and the connections on
        NAOSO's Connections page; connectors tied to the Claude account need full), auto may
        also write files in the vault while the hub still blocks risky tools, full may use every
        tool and connected MCP, outside actions included."""
        if turn_context.current() is None:
            # Callers without a turn of their own (a webhook event, for one) run as background
            # work, never as the owner's chat: owner-only tools tell the two apart by the turn.
            token = turn_context.bind(turn_context.make('background'))
            try:
                return await self._run_task(brain, text, muc_quyen, previous, late_s, intro, agent)
            finally:
                turn_context.reset(token)
        level = _normalize_level(muc_quyen)
        system, as_partner = await self._system_prompt(brain, agent)
        # Full has no allowlist: every tool and connected MCP. It is the only level that can do
        # "at that time, send / post / book", because the hub ranks outside actions as risky and
        # the lighter levels neither call nor even see them.
        tools = None if level == 'full' else self._allowed_tools(level)
        engine = claude_engine(
            system_prompt=system,
            cwd=self.deps.brain_root(brain),
            tag=_engine_tag(),
            allowed_tools=tools,
        )
        if self.deps.apply_mcp:
            try:
                # The brain is required: in-process plugins load here and need to know which
                # vault, or they fall back to the default brain. The hub enforces the level.
                self.deps.apply_mcp(engine, mode=level, brain=brain)
            except TypeError:
                self.deps.apply_mcp(engine)
        elif tools is not None:
            empty_config = _empty_mcp_file()
            if empty_config:
                engine.mcp_config = empty_config
                engine.mcp_strict = True
        model_spec = await self._assistant_model(brain, agent) if as_partner else None
        if model_spec:
            # the assistant's own model and effort first, then the usual fallbacks
            engine = self.deps.aux_swap_spec(engine, level, 'reminder', model_spec)
        else:
            engine = aux_engine.apply(self.deps, engine, mode=level, tag='reminder')
        # Shared cap for background forks (none by default, NAOTA_BG_MAX_WALL_S); see
        # aux_engine.bg_max_wall_s for why the old fixed limit went.
        engine.max_wall_s = aux_engine.bg_max_wall_s()
        if not engine.is_available():
            return '', localefmt.chu('Claude CLI chưa cài', 'Claude CLI is not installed')
        replay_key = _RECIPE_JOB.get()
        # The bell reads the headline this run writes; a repeating run with nothing new stays quiet.
        opening = intro or 'SCHEDULED JOB - the time the owner set has come.'
        parts = [
            opening,
            _ANSWER_STYLE,
            _LEVEL_RULES[level],
            _QUIET_RULE if replay_key else '',
            '\n\n',
            notice_text.PROMPT,
            '\n\nJob:\n',
            text,
            task_context_note(previous, late_s),
        ]
        if replay_key:
            parts.append(await self._replay_recipe(brain, text, level, replay_key))
        out, err = await _collect(engine, ''.join(parts))
        if as_partner and out and self.deps.finish_agent_run:
            try:
                out = self.deps.finish_agent_run(brain, agent, text, out)
            except Exception as exc:
                print(
                    f'[reminders] assistant run log failed: {type(exc).__name__}: {exc}',
                    file=sys.stderr,
                )
        return out, err

    # ---- HTTP ----

    async def _locked(self, action, *args, **kwargs):
        """Run a synchronous store action while holding the store lock."""
        async with self._io:
            return action(*args, **kwargs)

    def _make_router(self) -> APIRouter:
        router = APIRouter()

        @router.get('/reminders')
        def reminders_list(brain: str = Query('brain')):
            ordered = sorted(
                self._load(brain).get('reminders', []), key=lambda r: float(r.get('due_at', 0))
            )
            zone = VN_TZ()  # once per request
            groups = {'pending': [], 'paused': [], 'closed': []}
            for rem in ordered:
                status = rem.get('status')
                groups[status if status in _LIVE else 'closed'].append(rem)
            # Only the 30 returned are rendered; the store keeps hundreds of finished ones.
            groups['closed'] = groups['closed'][-30:]
            shown = {key: [self._view(r, zone) for r in group] for key, group in groups.items()}
            ready, reason = self.notify_status()
            return {
                'pending': shown['pending'],
                'paused': shown['paused'],
                'history': shown['closed'],
                'counts': {'pending': len(shown['pending'])},
                'notify': {'ok': ready, 'error': reason},
            }

        @router.post('/reminders')
        async def reminders_add(payload: dict = Body(None)):
            """Create a reminder or job. The engine calls it with curl from localhost (no sign-in,
            see _AUTH_LOCAL_EXACT). Body: {"text", one of "delay_min" | "at" | "due_at" | "cron",
            and optionally "chat_id", "mode" (notify|task|script), "script", "repeat_min",
            "label", "brain"}."""
            body = payload or {}
            if not str(body.get('brain') or '').strip():
                # Lands in the default brain, as it always did, but logged: every caller now
                # sends its brain, so a missing one means a model forgot it (this used to put
                # reminders from another brain's chat into the default one without a trace).
                print(
                    "[reminders] POST thiếu 'brain' → Brain Default (created_by="
                    f"{body.get('created_by') or 'user'}, text={str(body.get('text'))[:40]!r})",
                    file=sys.stderr,
                )
            fields = {
                key: body.get(key, fallback)
                for key, fallback in (
                    ('delay_min', None),
                    ('at', None),
                    ('due_at', None),
                    ('cron', None),
                    ('script', ''),
                    ('chat_id', ''),
                    ('mode', 'notify'),
                    ('repeat_min', 0),
                    ('label', ''),
                    ('muc_quyen', None),
                )
            }
            for flag in ('remember_last', 'speak', 'call'):
                fields[flag] = _truthy(body.get(flag))
            try:
                rem = await self._locked(
                    self._create,
                    str(body.get('brain') or 'brain'),
                    body.get('text'),
                    created_by=str(body.get('created_by') or 'user'),
                    allow_no_channel=bool(body.get('allow_no_channel') or False),
                    bot_id=str(body.get('bot_id') or ''),
                    agent=str(body.get('agent') or ''),
                    **fields,
                )
            except NotifyNotReady as exc:
                # The caller asks the owner, then retries with allow_no_channel=true. Never
                # skipped on the owner's behalf: a missing channel is something they must know.
                return {'ok': False, 'error': str(exc), 'need': 'telegram', 'can_force': True}
            except ValueError as exc:
                return {'ok': False, 'error': str(exc)}
            except Exception as exc:
                return {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
            expr = rem['cron']
            answer = {'ok': True}
            answer.update((key, rem[key]) for key in ('id', 'mode', 'due_at'))
            answer['due_human'] = _clock_text(rem['due_at'])
            answer.update(cron=expr, repeat_min=rem['repeat_min'], muc_quyen=rem.get('muc_quyen'))
            for flag in ('remember_last', 'speak', 'call'):
                answer[flag] = rem.get(flag, False)
            answer['next_runs'] = next_runs(expr) if expr else []
            # the schedule in words, so the chat can read it back instead of "0 7 * * *"
            answer['cron_human'] = cron_util.describe_cron(expr) if expr else ''
            return answer

        @router.get('/reminders/scripts')
        def reminders_scripts(brain: str = Query('brain')):
            """The runnable files in <brain>/Naota/scripts. The folder is created when missing, so
            the owner can see where to put them."""
            folder = self._script_folder(brain)
            with contextlib.suppress(Exception):
                folder.mkdir(parents=True, exist_ok=True)
            listed = []
            with contextlib.suppress(Exception):
                for entry in sorted(folder.iterdir()):
                    suffix = entry.suffix.lower()
                    runnable = suffix in _RUNNERS or os.access(entry, os.X_OK)
                    if entry.is_file() and runnable:
                        size = entry.stat().st_size
                        kind = suffix.lstrip('.') or 'exec'
                        listed.append({'name': entry.name, 'size': size, 'runner': kind})
            return {'dir': str(folder), 'scripts': listed}

        @router.post('/reminders/cancel')
        async def reminders_cancel(id: str = Form(...), brain: str = Form('brain')):
            return _hit(await self._locked(self.cancel, brain, id))

        @router.post('/reminders/update')
        async def reminders_update(
            id: str = Form(...),
            brain: str = Form('brain'),
            text: str = Form(None),
            label: str = Form(None),
            mode: str = Form(None),
            chat_id: str = Form(None),
            cron: str = Form(None),
            at: str = Form(None),
            delay_min: str = Form(None),
            due_at: str = Form(None),
            muc_quyen: str = Form(None),
            remember_last: str = Form(None),
            speak: str = Form(None),
            call: str = Form(None),
            agent: str = Form(None),
        ):
            """Edit a live reminder (Tasks page, Edit). A field left empty stays as it is; send
            cron, or at / delay_min / due_at, to change the time."""
            return await self._locked(
                self.update,
                brain,
                id,
                text=text,
                label=label,
                mode=mode,
                chat_id=chat_id,
                cron=cron,
                at=at,
                delay_min=delay_min,
                due_at=due_at,
                muc_quyen=muc_quyen,
                remember_last=remember_last,
                speak=speak,
                call=call,
                agent=agent,
            )

        @router.post('/reminders/pause')
        async def reminders_pause(
            id: str = Form(...), brain: str = Form('brain'), paused: str = Form('1')
        ):
            """paused=1 pauses, paused=0 resumes (the Tasks page switch)."""
            return await self._locked(self.pause, brain, id, _truthy(paused))

        @router.post('/reminders/skip')
        async def reminders_skip(id: str = Form(...), brain: str = Form('brain')):
            """Move a repeating reminder past its next run (Tasks page menu)."""
            return await self._locked(self.skip, brain, id)

        @router.post('/reminders/run-now')
        async def reminders_run_now(id: str = Form(...), brain: str = Form('brain')):
            """Run it now, off schedule (Tasks page run button)."""
            return await self.run_now(brain, id)

        @router.post('/reminders/stop')
        async def reminders_stop(id: str = Form(...)):
            """End the run going now (Tasks page stop button)."""
            return self.stop(id)

        @router.post('/reminders/delete')
        async def reminders_delete(id: str = Form(...), brain: str = Form('brain')):
            """Remove a record for good (/reminders/cancel keeps it in the history)."""
            return _hit(await self._locked(self.delete, brain, id))

        @router.post('/reminders/move')
        async def reminders_move(
            id: str = Form(...), from_brain: str = Form(...), to_brain: str = Form(...)
        ):
            return await self._locked(self.move, from_brain, to_brain, id)

        @router.post('/reminders/clear')
        async def reminders_clear(brain: str = Form('brain')):
            """Clear the history; live reminders stay."""
            await self._locked(self._clear_history, brain)
            return {'ok': True}

        return router

    def _clear_history(self, brain: str) -> None:
        store = self._load(brain)
        store['reminders'] = [r for r in store.get('reminders', []) if r.get('status') in _LIVE]
        self._save(brain, store)


def _retime(rec: dict, cron, at, delay_min, due_at) -> str:
    """Give `cur` a new time from the edit form; returns the refusal, '' once applied."""
    try:
        if _blank(cron):
            due = resolve_due(delay_min=delay_min, at=at, due_at=due_at)
            if _beyond_horizon(due):
                return _too_far()
            # Now a one-shot: the cron goes, or the old schedule would come back.
            rec.update(cron='', due_at=float(due))
        else:
            expr = cron_util.validate_cron(str(cron))
            first = cron_util.cron_next(expr, _now(), VN_TZ())
            rec.update(cron=expr, repeat_min=0, due_at=first)
    except ValueError as exc:
        return str(exc)
    return ''


def _refused(vi: str, en: str) -> dict:
    return {'ok': False, 'error': localefmt.chu(vi, en)}


def _hit(done: bool) -> dict:
    return {'ok': done, 'error': '' if done else 'not found'}


def _drop_retry(rem: dict) -> None:
    rem.pop('retry_of', None)
    rem.pop('retry_count', None)


def _decode(raw) -> str:
    return (raw or b'').decode('utf-8', 'replace')


async def _collect(engine, prompt: str) -> tuple:
    """Stream one engine query and keep its last final answer and last error."""
    out, err = '', ''
    try:
        async for event in engine.query(prompt):
            kind = event['type']
            if kind == 'final':
                out = event.get('content', '') or out
            elif kind == 'error':
                err = event.get('content', '') or err
    except Exception as exc:
        err = f'{type(exc).__name__}: {exc}'
    return out, err


def _truthy(value) -> bool:
    """Form fields come as text ("true", "1", "on"), JSON as booleans."""
    if isinstance(value, bool):
        return value
    return str(value or '').strip().lower() in {'1', 'true', 'yes', 'on'}


def next_runs(
    cron: str, count: int = NEXT_RUNS_SHOWN, after: Optional[float] = None, tz=None
) -> list:
    """The next `count` firings of a cron schedule as [{"at", "human"}], so a schedule is checked by
    its dates rather than by decoding "0 9 1 * *". Empty for a bad expression. `tz`: a timezone the
    caller already has (see `_clock_text`); otherwise looked up once here."""
    moment = _now() if after is None else float(after)
    upcoming = []
    try:
        zone = tz or VN_TZ()
        for _ in range(max(0, int(count))):
            moment = cron_util.cron_next(cron, moment, zone)
            upcoming.append({'at': moment, 'human': _clock_text(moment, zone)})
    except Exception:
        return []
    return upcoming


def task_context_note(previous: str, late_s: float) -> str:
    """What a task prompt gets appended: a line when this run fired late, and the previous run's
    report when the reminder remembers it. Prompt text, kept in Vietnamese."""
    notes = []
    if late_s >= _LATE_NOTICE_S:
        notes.append(
            f'Lưu ý: lần chạy này TRỄ khoảng {int(late_s // 60)} phút so với giờ hẹn (máy chủ tắt '
            'hoặc đang bận). Nếu việc phụ thuộc giờ giấc thì tính theo thời điểm hiện tại.'
        )
    if previous:
        fenced = previous.replace('>>>', '> > >')
        notes.append(
            'Kết quả LẦN CHẠY TRƯỚC của chính việc này (để biết đã báo gì, chỉ báo cái mới hoặc '
            f'cái thay đổi, đừng lặp lại y nguyên):\n<<<\n{fenced}\n>>>'
        )
    if not notes:
        return ''
    return '\n\n' + '\n\n'.join(notes)


def register(app, deps: RemindersDeps) -> RemindersFeature:
    feature = RemindersFeature(deps)
    app.include_router(feature.router)
    return feature
