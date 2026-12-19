"""Learn a provider's real limits from the error text it sends back.

Asking the operator to type every model's quota up front only protects the providers someone
already looked up; a new model or a changed plan breaks it again. The error itself is the best
source there is, because the provider states the live number for this account. A Groq reply
such as "Request too large ... (TPM): Limit 12000, Requested 15447" names both the ceiling and
what we asked for.

So this module (1) recognises "over the limit" errors from many providers, (2) pulls out the
limit and the requested amount, and (3) remembers them so the next call is trimmed BEFORE it is
sent instead of failing again.

Scope: only errors that plainly say a size or quota was exceeded. Temporary overload (503,
"overloaded") is not handled here: it wants a wait and retry, and shrinking the prompt for it
would throw away context while the problem sits on the provider's side.

The second half reads "plan used up" notices printed by subscription CLIs (Claude Code, Codex,
Grok, Antigravity), which need waiting for a reset rather than a smaller prompt.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from typing import NamedTuple

# How long a learned limit is trusted. Plans change, tiers get raised and some quotas vary by
# hour, so a number kept forever would end up throttling us against a stale value.
LEARNED_TTL_SECONDS = 24 * 60 * 60

# A provider asking us to wait longer than this is reported instead of waited on.
_MAX_RETRY_WAIT = 300.0


@dataclass(frozen=True)
class LimitFact:
    """One limit a provider spelled out in an error."""

    # tpm / tpd: tokens per minute / day; rpm / rpd: requests per minute / day;
    # context: context window; rate: throttled without saying which dimension.
    kind: str
    limit: int
    requested: int
    # Which parser matched, so a wrong reading can be traced back.
    source: str
    # Already spent in the window; 0 when the provider did not say.
    used: int = 0
    # Seconds the provider asked us to wait; 0 when it did not say.
    retry_after: float = 0.0
    # The provider's own words (trimmed), shown when we could not understand them.
    raw: str = ''

    # Kinds measured in tokens, so diagnostics can name the right unit.
    TOKEN_KINDS = ('tpm', 'tpd', 'context')
    # Kinds that may cap ONE request. Narrower on purpose: rpm/rpd count calls, so "30 per
    # minute" would become a 22-token prompt; tpd is a daily pot, far too loose to protect a
    # single call, and once it is empty no request of any size gets through.
    BUDGET_KINDS = ('tpm', 'context')

    @property
    def counts_tokens(self) -> bool:
        return self.kind in self.TOKEN_KINDS

    @property
    def usable_as_budget(self) -> bool:
        return self.limit > 0 and self.kind in self.BUDGET_KINDS

    @property
    def window_full(self) -> bool:
        """True when EARLIER calls filled the window, not this call being too big.

        That decides the action: a call that is too big gets shrunk, a full window has to be
        waited out. Shrinking for a full window cuts the user's context and fixes nothing."""
        if self.used <= 0 or self.requested <= 0:
            return False
        return self.requested <= self.limit

    @property
    def remedy(self) -> str:
        """What to actually do about this error; behaviour keys off this, not off `kind`.

        "shrink"    the call is too large, a smaller context will pass.
        "wait"      a per-minute window is full, a few seconds will do; shrinking will not.
        "wait_long" a daily quota is spent: wait for tomorrow, switch brain or upgrade.
        "unknown"   not enough evidence; show the provider's own words.

        Kept apart from `kind` because one Groq plan throttles four dimensions at once and all
        four open with "Rate limit reached"; lumping them together told users to shorten their
        request for three cases where length did not matter.
        """
        kind = self.kind
        if kind == 'tpm':
            return 'wait' if self.window_full else 'shrink'
        if kind == 'rate':
            return 'wait' if self.retry_after > 0 else 'unknown'
        return _FIXED_REMEDY.get(kind, 'unknown')


_FIXED_REMEDY = {'context': 'shrink', 'tpd': 'wait_long', 'rpd': 'wait_long', 'rpm': 'wait'}


# Groq (and a few OpenAI-compatible hosts) share one sentence shape for all four throttles:
#   "on tokens per minute (TPM): Limit 12000, Used 8812, Requested 4701. try again in 7.5s"
#   "on requests per day (RPD): Limit 14400, Used 14400, Requested 1."
# One parser reads the dimension straight from the text. An older version only knew "tokens
# per minute", so the other three fell through to "size error, no numbers" and users were told
# to shorten a request that was refused for running out of daily calls.
_GROQ_SHAPE = re.compile(
    r'\bon\s+(tokens?|requests?)\s+per\s+(minute|hour|day)[^:]{0,40}:\s*'
    r'Limit\s+(\d+)\s*,\s*(?:Used\s+(\d+)\s*,\s*)?Requested\s+(\d+)',
    re.I,
)
# (unit, period) -> kind. An hourly window is treated like the per-minute one.
_GROQ_KIND = {
    ('token', 'minute'): 'tpm',
    ('token', 'hour'): 'tpm',
    ('token', 'day'): 'tpd',
    ('request', 'minute'): 'rpm',
    ('request', 'hour'): 'rpm',
    ('request', 'day'): 'rpd',
}


class _ErrorShape(NamedTuple):
    name: str
    kind: str
    regex: re.Pattern
    # True when the text names the requested amount BEFORE the limit. Recorded as data:
    # swapping the two numbers would teach us a wrong limit.
    requested_first: bool


# One parser per provider wording, never one greedy "any number near the word limit" regex:
# that would pick up prices, seconds or version numbers, and a misread limit is worse than
# none because Naota would then squeeze itself down to an invented number.
_ERROR_SHAPES = (
    # OpenAI: "maximum context length is 8192 tokens, however you requested 9000 tokens"
    _ErrorShape(
        'openai_context',
        'context',
        re.compile(
            r'maximum\s+context\s+length\s+is\s+(\d+)\s+tokens?.{0,40}?requested\s+(\d+)',
            re.I | re.S,
        ),
        False,
    ),
    # OpenAI rate limit: "... Limit 30000, Requested 31000"
    _ErrorShape(
        'openai_tpm',
        'tpm',
        re.compile(
            r'rate\s+limit[^.]{0,80}?Limit\s+(\d+)[^0-9]{1,20}Requested\s+(\d+)', re.I | re.S
        ),
        False,
    ),
    # Anthropic: "prompt is too long: 210000 tokens > 200000 maximum"
    _ErrorShape(
        'anthropic_context',
        'context',
        re.compile(r'prompt\s+is\s+too\s+long:\s*(\d+)\s+tokens?\s*>\s*(\d+)\s+maximum', re.I),
        True,
    ),
    # Gemini and others: "input token count (12345) exceeds the maximum ... (8192)"
    _ErrorShape(
        'gemini_context',
        'context',
        re.compile(r'input\s+token\s+count\s*\((\d+)\)\s*exceeds[^()]{0,60}\((\d+)\)', re.I),
        True,
    ),
)

# Words that mark a SIZE error even when no number can be read, so the caller still knows to
# shrink rather than wait. "rate limit reached" is deliberately absent: it opens every one of
# Groq's four throttles, and listing it here labelled each of them "request too large".
_SIZE_WORDS = (
    'request too large',
    'too many tokens',
    'maximum context length',
    'prompt is too long',
    'reduce your message size',
    'context_length_exceeded',
    'input token count',
    'exceeds the maximum',
)

# Throttled, dimension unknown. Knowing that much is enough to do the right thing (wait) and,
# more importantly, to avoid the wrong advice (shorten the request).
_THROTTLE_WORDS = ('rate limit reached', 'rate_limit_exceeded', 'too many requests')

_WAIT_HINT = re.compile(r'try\s+again\s+in\s+([0-9]+(?:\.[0-9]+)?)\s*(ms|s|m)?\b', re.I)
_SECONDS_PER_UNIT = {'ms': 0.001, 's': 1.0, 'm': 60.0}


def parse_retry_after(body: str) -> float:
    """Seconds the provider says to wait, 0 when it says nothing.

    Better than any guessed backoff: it is when the window really slides, told by whoever
    keeps the count. Capped at five minutes; past that, reporting beats hanging."""
    found = _WAIT_HINT.search(str(body or ''))
    if found is None:
        return 0.0
    try:
        amount = float(found.group(1))
    except (TypeError, ValueError):
        return 0.0
    unit = (found.group(2) or 's').lower()
    if unit == 'ms':
        amount = amount / 1000.0
    elif unit == 'm':
        amount = amount * _SECONDS_PER_UNIT['m']
    return min(max(amount, 0.0), _MAX_RETRY_WAIT)


def _read_groq_shape(text: str, excerpt: str) -> LimitFact | None:
    found = _GROQ_SHAPE.search(text)
    if found is None:
        return None
    unit = found.group(1).rstrip('s').lower()
    period = found.group(2).lower()
    kind = _GROQ_KIND.get((unit, period))
    if not kind:
        return None
    try:
        limit = int(found.group(3))
        spent = int(found.group(4) or 0)
        asked = int(found.group(5))
    except (TypeError, ValueError):
        limit = spent = asked = 0
    if limit <= 0:
        return None
    return LimitFact(
        kind=kind,
        limit=limit,
        requested=max(asked, 0),
        source='groq_' + kind,
        used=max(spent, 0),
        retry_after=parse_retry_after(text),
        raw=excerpt,
    )


def _read_known_shapes(text: str, excerpt: str) -> LimitFact | None:
    for shape in _ERROR_SHAPES:
        found = shape.regex.search(text)
        if found is None:
            continue
        try:
            numbers = [int(piece) for piece in found.groups()]
        except (TypeError, ValueError):
            continue
        spent = 0
        if len(numbers) > 2:
            limit, spent, asked = numbers[:3]
        elif shape.requested_first:
            asked, limit = numbers[0], numbers[1]
        else:
            limit, asked = numbers[0], numbers[1]
        if limit > 0:
            return LimitFact(
                kind=shape.kind,
                limit=limit,
                requested=max(asked, 0),
                source=shape.name,
                used=max(spent, 0),
                retry_after=parse_retry_after(text),
                raw=excerpt,
            )
    return None


def parse_limit_error(status_code: int, body: str) -> LimitFact | None:
    """Read a limit out of an error body; None means this is not an over-limit error.

    The status code is ignored on purpose: Groq answers 413, OpenAI 400 and others 429 for the
    same event, so only the wording is trustworthy.
    """
    text = str(body or '')
    if not text:
        return None
    excerpt = text.strip()[:300]
    fact = _read_groq_shape(text, excerpt) or _read_known_shapes(text, excerpt)
    if fact is not None:
        return fact
    folded = text.casefold()
    # A size error without numbers is still worth reporting: it tells the layer above to
    # retry with a smaller prompt rather than to wait.
    if any(word in folded for word in _SIZE_WORDS):
        return LimitFact(
            kind='context', limit=0, requested=0, source='unparsed_size_error', raw=excerpt
        )
    # Throttled without a dimension. Never labelled a size problem: the advice is to wait,
    # and if we do not know for how long the provider's own text has to be shown as is.
    if any(word in folded for word in _THROTTLE_WORDS):
        return LimitFact(
            kind='rate',
            limit=0,
            requested=0,
            source='unparsed_rate_limit',
            retry_after=parse_retry_after(text),
            raw=excerpt,
        )
    return None


# ---------------------------------------------------------------------------------------------
# Subscription plans (Claude Code, ChatGPT/Codex, ...)
#
# Separate from LimitFact because the cure is the opposite. An API limit counts tokens and a
# smaller prompt gets through at once. A plan counts usage over a time window (five hours, a
# week, a day), and no amount of trimming helps: only the reset time or another brain does.
# Mixing them up would cut the user's context and still fail, which is worse than saying
# "this plan is used up until HH:MM".
#
# These are text matches against what a CLI prints, not a quota API. When a vendor rewords
# its notice the match misses and the original error must be shown; that is why
# `reset_epoch == 0` always means "unknown" and every display has to treat it that way.
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SubscriptionLimit:
    """A subscription plan that is out of usage for its current window."""

    engine: str  # "claude-code" | "codex" | ... | "" when the text does not say
    source: str  # which rule matched
    reset_epoch: float = 0.0  # when it reopens (epoch seconds); 0 = not stated
    reset_text: str = ''  # the provider's words about the reset, shown back to the user
    scope: str = ''  # "5 giờ" | "tuần" | "ngày" | "" (window not named)


class _PlanRule(NamedTuple):
    name: str
    engine: str
    scope: str
    regex: re.Pattern


# Claude Code's machine-readable form: "Claude AI usage limit reached|1730000000".
_CLAUDE_EPOCH = re.compile(r'usage\s+limit\s+reached\s*\|\s*(\d{9,})', re.I)

# Order matters: the first rule that matches wins. A rule with an empty engine is a notice
# that does not name its vendor ("You've hit your session limit"); the caller's engine_hint
# fills it in, and without a hint a generic label is shown. Naming the wrong plan would send
# the user off to renew the wrong one.
_PLAN_RULES = (
    _PlanRule(
        'claude_weekly',
        'claude-code',
        'tuần',
        re.compile(r'(weekly|per\s+week)\s+limit\s+reached|reached\s+your\s+weekly\s+limit', re.I),
    ),
    _PlanRule(
        'claude_5h', 'claude-code', '5 giờ', re.compile(r'\b5[\s-]?hour\s+limit\s+reached', re.I)
    ),
    # "You've hit your 5-hour limit · resets 5:20pm (UTC)": the window is named, the vendor not.
    _PlanRule(
        'sub_5h_hit',
        '',
        '5 giờ',
        re.compile(r"you'?ve\s+(?:hit|reached)\s+your\s+5[\s-]?hour\s+limit\b", re.I),
    ),
    _PlanRule(
        'claude_usage',
        'claude-code',
        '',
        re.compile(r'claude\s+(ai\s+)?(usage|api)?\s*limit\s+reached', re.I),
    ),
    _PlanRule(
        'claude_reached',
        'claude-code',
        '',
        re.compile(r"(you'?ve\s+)?reached\s+your\s+(current\s+)?usage\s+limit", re.I),
    ),
    _PlanRule(
        'codex_hit',
        'codex',
        '',
        re.compile(r"(you'?ve\s+)?(hit|reached)\s+your\s+(usage|plan|weekly)\s+limit", re.I),
    ),
    _PlanRule(
        'codex_quota',
        'codex',
        '',
        re.compile(r'usage\s+limit\s+reached|quota\s+exceeded\s+for\s+your\s+plan', re.I),
    ),
    # "You've hit your session limit · resets 12pm (UTC)"
    _PlanRule(
        'sub_session',
        '',
        '',
        re.compile(r"(you'?ve\s+)?(hit|reached)\s+your\s+session\s+limit", re.I),
    ),
    # "You've hit your limit · resets 1:50am (Asia/Bangkok)": the Pro plan, no window named.
    _PlanRule('sub_limit', '', '', re.compile(r"you'?ve\s+hit\s+your\s+limit\b", re.I)),
    # "You're out of extra usage · resets 3pm (Asia/Saigon)": Claude Code after the paid extra
    # usage is gone as well. Missed once, a Kanban job filed this notice as its report.
    _PlanRule('sub_extra', '', '', re.compile(r"you'?re\s+out\s+of\s+extra\s+usage", re.I)),
    # "You've hit your monthly spend limit · raise it at https://claude.ai/settings/usage?
    # from=cc_cli_limit_message · your 5-hour limit resets 7am (UTC)". Missed once, a customer
    # chatbot sent it to a customer as the answer. The link's tag catches later rewordings;
    # "monthly spend" stays mandatory because an ads report saying "you've reached your
    # spending limit" is about an ad account, not about Naota's plan.
    _PlanRule(
        'sub_spend',
        '',
        '',
        re.compile(r'(?:hit|reached)\s+your\s+monthly\s+spend\s+limit|cc_cli_limit_message', re.I),
    ),
    # Gemini CLI wording, plus Google's backend errors ("Quota exceeded for quota metric...",
    # RESOURCE_EXHAUSTED). A Google sign-in plan is counted per day.
    _PlanRule(
        'gemini_daily',
        'gemini-cli',
        'ngày',
        re.compile(
            r'exhausted\s+your\s+daily\s+quota'
            r'|daily\s+(?:quota|limit)\s+(?:limit\s+)?(?:reached|exceeded)',
            re.I,
        ),
    ),
    _PlanRule(
        'gemini_quota',
        'gemini-cli',
        '',
        re.compile(
            r'quota\s+exceeded\s+for\s+quota\s+metric'
            r'|resource[_\s]has[_\s]been[_\s]exhausted'
            r'|RESOURCE_EXHAUSTED',
            re.I,
        ),
    ),
)

# The words about the reset, kept to show the user: "resets at 3pm", "resets in 2 hours",
# "try again in 45 minutes", and the bare "resets 12pm (UTC)" vendors often print. The bare
# form must be followed straight away by a time (digit, midnight, noon, tomorrow); otherwise
# "Please reset your API key at console.anthropic.com" would be quoted as a reset time.
_RESET_WORDS = re.compile(
    r'(resets?\s+(?:at|in|on)\s+[^.\n|]{1,60}'
    r'|try\s+again\s+at\s+\d{1,2}(?::\d{2})?'
    r'(?:\s*[ap]\.?m\b\.?)?(?:\s*\([^()\n]{1,40}\))?'
    r'|resets?\s+(?=\d|midnight|noon|tomorrow)[^.\n|]{1,60}'
    r'|try\s+again\s+in\s+[^.\n|]{1,40})',
    re.I,
)
# A delay: "resets in 2 hours 15 minutes", "try again in 45 phút".
_RESET_DELAY = re.compile(
    r'\b(?:resets?|try\s+again)\s+in\s+'
    r'(?:(\d+)\s*(?:hours?|hrs?|h|giờ)\s*)?'
    r'(?:(\d+)\s*(?:minutes?|mins?|m|phút))?',
    re.I,
)

_MONTH_NUMBER = {
    name: index
    for index, name in enumerate(
        ('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'),
        start=1,
    )
}

# A clock time rather than a delay: "resets 1:50am (Asia/Bangkok)", "resets 13:50", "reset at
# 5pm (America/New_York)", "resets Oct 24, 1am (UTC)", and ChatGPT's "try again at 8:42 AM" or
# "try again at Nov 13th, 2026 3:32 PM" (the year appears when the reset is days away). The Pro
# plan only ever prints a clock time, so without this no automatic retry got scheduled for it.
# A bare hour with neither am/pm nor minutes ("resets 5 hours") is not a clock time.
_RESET_CLOCK = re.compile(
    r'\b(?:resets?\s+(?:at\s+|on\s+)?|try\s+again\s+(?:at|on)\s+)'
    r'(?:(?P<mon>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?'
    r'\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?'
    r'(?:,?\s+(?P<year>\d{4}))?,?\s+(?:at\s+)?)?'
    r'(?:(?P<word>midnight|noon)\b'
    r'|(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>[ap])\.?m\b\.?'
    r'|(?P<h24>\d{1,2}):(?P<m24>\d{2})\b)'
    r'(?:\s*\((?P<tz>[^()\n]{1,40})\))?',
    re.I,
)
_OFFSET_ZONE = re.compile(r'^(?:utc|gmt)?\s*([+-])(\d{1,2})(?::?(\d{2}))?$', re.I)


def _zone(name: str) -> tzinfo | None:
    """Time zone from "(Asia/Bangkok)", "(UTC)" or "(GMT+7)"; None means local time."""
    label = str(name or '').strip()
    if not label:
        return None
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(label)
    except Exception:  # noqa: BLE001 - unknown name, or no tz database on this machine
        pass
    if label.upper() in ('UTC', 'GMT', 'Z'):
        return timezone.utc
    offset = _OFFSET_ZONE.match(label)
    if offset is None or int(offset.group(2)) > 14:
        return None
    shift = timedelta(hours=int(offset.group(2)), minutes=int(offset.group(3) or 0))
    return timezone(shift if offset.group(1) != '-' else -shift)


def _clock_hour_minute(found: re.Match) -> tuple[int, int] | None:
    """24-hour (hour, minute) from a _RESET_CLOCK match, None when the time is impossible."""
    word = found.group('word')
    if word:
        return (0 if word.lower() == 'midnight' else 12), 0
    meridiem = found.group('ap')
    if meridiem:
        hour = int(found.group('h'))
        if hour < 1 or hour > 12:
            return None
        hour = hour % 12
        if meridiem.lower() == 'p':
            hour += 12
        minute = int(found.group('m') or 0)
    else:
        hour, minute = int(found.group('h24')), int(found.group('m24'))
        if not 0 <= hour <= 23:
            return None
    if not 0 <= minute <= 59:
        return None
    return hour, minute


def _reset_clock_epoch(text: str, now: float) -> float:
    """Epoch of the NEXT time matching "resets <time> (<tz>)"; 0 when there is none.

    The time is read in the zone in brackets. With no zone, or one this machine cannot
    resolve, it is read in local time, which is the clock the CLI printed in. A time already
    gone today means tomorrow and a date already gone means next year, except when the text
    names the year itself: a past stated date reads as unknown."""
    found = _RESET_CLOCK.search(text or '')
    if found is None:
        return 0.0
    clock = _clock_hour_minute(found)
    if clock is None:
        return 0.0
    zone = _zone(found.group('tz') or '')
    # Without a zone this stays a naive local datetime, so .timestamp() applies local DST.
    if zone is None:
        start = datetime.fromtimestamp(now)  # server clock on purpose: the CLI printed local time
    else:
        start = datetime.fromtimestamp(now, zone)
    target = start.replace(hour=clock[0], minute=clock[1], second=0, microsecond=0)
    month_name = found.group('mon')
    try:
        if not month_name:
            if target <= start:
                target += timedelta(days=1)
            return target.timestamp()
        month = _MONTH_NUMBER[month_name[:3].lower()]
        day = int(found.group('day'))
        stated_year = found.group('year')
        if stated_year:
            target = target.replace(year=int(stated_year), month=month, day=day)
            if target <= start:
                return 0.0  # a date the text itself dates in the past is never rolled forward
            return target.timestamp()
        target = target.replace(month=month, day=day)
        if target <= start:
            target = target.replace(year=target.year + 1)
    except ValueError:
        return 0.0  # "Feb 30" and friends: say unknown rather than guess
    return target.timestamp()


def _reset_seconds(text: str) -> float:
    """Seconds until the reset from "resets in ...", 0 when it cannot be read."""
    found = _RESET_DELAY.search(text or '')
    if found is None:
        return 0.0
    hours, minutes = found.group(1), found.group(2)
    if not hours and not minutes:
        return 0.0
    return float(int(hours or 0) * 3600 + int(minutes or 0) * 60)


def _plain_quotes(text) -> str:
    """`text` with the curly apostrophe made straight, so "You’ve" matches like "You've".

    One character swapped for one, so positions found here are valid in the original."""
    return str(text or '').replace('’', "'")


def subscription_span(text: str) -> tuple[int, int] | None:
    """(start, end) of the plan notice inside `text`, None when there is none.

    Callers use it to tell "the whole output is the notice" from "an article that quotes the
    notice". It walks the same rules as `parse_subscription_limit`, so a new rule teaches both.
    """
    plain = _plain_quotes(text)
    if not plain.strip():
        return None
    for rule in _PLAN_RULES:
        hit = rule.regex.search(plain)
        if hit:
            return hit.span()
    hit = _CLAUDE_EPOCH.search(plain)
    return hit.span() if hit else None


# Agent provider (AGENT_PROVIDERS in main.py) -> engine name used by the rules above. Plain
# API key providers are absent: plans only exist for these four, and guessing a name would
# tell the user to renew the wrong plan. It lives here, not in main.py, so the Kanban queue
# (tasks.py, which cannot import main) reads the same table.
ENGINE_HINT_BY_PROVIDER = {
    'anthropic-cli': 'claude-code',
    'openai-oauth': 'codex',
    'grok-cli': 'grok-cli',
    'antigravity-cli': 'antigravity-cli',
}

# Longest output still treated as "nothing but the notice". Anything longer did real work and
# the English sentence is only a quote inside it.
DOMINATES_MAX_CHARS = 400
# The notice counts as opening its line when it starts within this many characters, leaving
# room for "Error: ", a warning sign or a bullet.
DOMINATES_LINE_START = 12


def subscription_dominates(raw: str) -> bool:
    """Is the plan notice the output itself, rather than a quote inside some writing?

    Guards against the very failure the out-of-usage handling could cause: an agent may well
    write 'When you see "You have reached your session limit", wait'. Taking that for the
    notice would throw away a real article and tell the user their plan is gone when it is not.

    All of these must hold: the output is short, and the notice either opens its line or fills
    at least half of it. Shared by workflow steps (main.py) and Kanban jobs (tasks.py).
    """
    output = str(raw or '')
    span = subscription_span(output)
    if not span or len(output.strip()) > DOMINATES_MAX_CHARS:
        return False
    start, end = span
    line_start = output.rfind('\n', 0, start) + 1
    line_end = output.find('\n', end)
    if line_end < 0:
        line_end = len(output)
    line = output[line_start:line_end].strip()
    if not line:
        return False
    if start - line_start <= DOMINATES_LINE_START:
        return True
    return 2 * (end - start) >= len(line)


def parse_subscription_limit(
    text: str, engine_hint: str = '', now: float | None = None
) -> SubscriptionLimit | None:
    """Recognise "this plan is out of usage"; None when the text is something else.

    engine_hint names the engine when the wording does not (Codex just prints "usage limit
    reached"); without one the matching rule decides.
    """
    plain = _plain_quotes(text)
    if not plain.strip():
        return None
    clock_now = float(now) if now is not None else time.time()

    reset_at = 0.0
    stamped = _CLAUDE_EPOCH.search(plain)
    if stamped:
        try:
            reset_at = float(stamped.group(1))
        except (TypeError, ValueError):
            reset_at = 0.0

    rule = next((r for r in _PLAN_RULES if r.regex.search(plain)), None)
    if rule is None:
        # The machine-readable form can arrive with no wording any rule knows.
        if reset_at <= 0:
            return None
        return SubscriptionLimit(
            engine=engine_hint or 'claude-code',
            source='claude_epoch',
            reset_epoch=reset_at if reset_at > clock_now else 0.0,
            scope='',
        )
    if reset_at <= 0:
        delay = _reset_seconds(plain)
        if delay > 0:
            reset_at = clock_now + delay
    if reset_at <= 0:
        reset_at = _reset_clock_epoch(plain, clock_now)
    words = _RESET_WORDS.search(plain)
    return SubscriptionLimit(
        engine=engine_hint or rule.engine,
        source=rule.name,
        reset_epoch=reset_at if reset_at > clock_now else 0.0,
        reset_text=words.group(1).strip() if words else '',
        scope=rule.scope,
    )


# Learned limits, keyed by (provider, model), each with the time it was learned.
_store_lock = threading.Lock()
_store: dict[tuple[str, str], tuple[LimitFact, float]] = {}


def _store_key(provider: str, model: str) -> tuple[str, str]:
    return str(provider or '?').strip().casefold(), str(model or '?').strip()


def _now(now: float | None) -> float:
    return time.time() if now is None else float(now)


def remember(provider: str, model: str, fact: LimitFact, now: float | None = None) -> None:
    """Keep the limit a provider just stated; facts without a number are ignored.

    Call-count limits (rpm/rpd) are kept too because diagnostics shows them; anything that
    uses a limit as a token budget must filter, see `learned_token_limit`."""
    if not (fact and fact.limit > 0):
        return
    stamp = _now(now)
    with _store_lock:
        _store[_store_key(provider, model)] = (fact, stamp)


def learned(provider: str, model: str, now: float | None = None) -> LimitFact | None:
    """The learned limit, or None when nothing was learned or it has expired."""
    clock_now = _now(now)
    with _store_lock:
        entry = _store.get(_store_key(provider, model))
    if not entry:
        return None
    fact, learned_at = entry
    return None if clock_now - learned_at > LEARNED_TTL_SECONDS else fact


def learned_token_limit(provider: str, model: str, now: float | None = None) -> LimitFact | None:
    """The learned limit only when it can cap a single request.

    A separate function so no caller has to remember the filter; forgetting it once turns
    "30 calls per minute" into a 30-token budget (see LimitFact.BUDGET_KINDS)."""
    fact = learned(provider, model, now)
    if fact and fact.usable_as_budget:
        return fact
    return None


def snapshot(now: float | None = None) -> dict:
    """For the Diagnostics page: every limit still remembered and how old it is."""
    clock_now = _now(now)
    with _store_lock:
        entries = list(_store.items())
    report = {}
    for (provider, model), (fact, learned_at) in entries:
        age = clock_now - learned_at
        if age > LEARNED_TTL_SECONDS:
            continue
        report[f'{provider}|{model}'] = {
            'kind': fact.kind,
            'limit': fact.limit,
            'requested_khi_hoc': fact.requested,
            'hoc_cach_day_giay': int(age),
            # Tokens or calls: "Limit 30" per minute in calls looks like a frighteningly tiny
            # token limit unless the page says which it is.
            'dem_token': fact.counts_tokens,
            'viec_can_lam': fact.remedy,
        }
    return report


def shrink_target(fact: LimitFact, safety: float = 0.75) -> int:
    """Token count to aim for on the retry; 0 means unknown, do not guess.

    Aims well under the limit: a TPM window still holds the failed attempt, and our token
    count is an estimate. Only token budgets give a number; 0.75 of "30 calls per minute"
    would shrink the chat to 22 tokens, a bug that only surfaces on a call-limited plan."""
    if not (fact and fact.usable_as_budget):
        return 0
    ratio = max(0.1, min(float(safety), 0.95))
    return max(int(fact.limit * ratio), 256)


def reset() -> None:
    """Test helper: forget everything learned."""
    with _store_lock:
        _store.clear()
