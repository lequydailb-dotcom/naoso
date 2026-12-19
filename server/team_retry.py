"""Run a failed team job step again on its own when the failure was temporary.

Earlier, any engine error inside a step (provider overloaded, rate limit, a dropped connection,
the plan out of quota) failed the step and held the whole job until the owner pressed Retry, so a
job started in the evening could wait all night over a single 529. The retry chain with a circuit
breaker follows stablyai/orca's orchestration (`--retry-of`, the Dispatch stops after three failed
starts), and the plan-limit wait uses the same detector as chat and Kanban (`limit_learner`)
rather than a second list of patterns.

Each rule keeps cost and side effects within bounds:
- Retry only what a later attempt can fix: overload, rate limit, network trouble, or a
  subscription plan out of quota (then the step waits for the reset time the provider stated).
- Never after a timeout (the step already used `STEP_TIMEOUT_S`, a rerun doubles the cost), a
  sign-in error, or an error raised before the model was called (configuration the owner must fix).
- Never a step that may already have acted: a Work/Help step (tools on) retries only when it is
  KNOWN to have called no tool at all. Plan and Synthesize steps have no tools and always may.
- At most `max_retries()` failures per chain (same kind, member, brief and job revision); after
  that the job blocks as before and the owner decides. NAOTA_TEAM_AUTO_RETRIES=0 turns it off."""

from __future__ import annotations

import contextlib
import os
import re
from datetime import datetime as _datetime
from time import localtime, strftime
from time import time as _now

import limit_learner
import localefmt
from limit_resume import GRACE_SECONDS, MAX_WAIT_SECONDS

BLOCK_KIND = 'auto_retry'
DEFAULT_MAX_RETRIES = 3
# Pause before attempts 2, 3 and 4 of a temporary error, in seconds. Most overloads clear within
# a minute, so the first pause is short.
BACKOFF_S = (60, 300, 900)
# The limit waits are shared with Kanban jobs (limit_resume).
LIMIT_GRACE_S = GRACE_SECONDS
LIMIT_MAX_WAIT_S = MAX_WAIT_SECONDS
# The same wait a Kanban job uses when the provider names no reset time.
LIMIT_UNKNOWN_WAIT_S = 1800
# Failure reasons set by `TeamRunner._turn` that never retry by themselves.
NO_RETRY_REASONS = ('timeout', 'auth', 'internal')
# Words of a passing provider or network failure, looked for in the engine's error text (English,
# from the provider) and never in the model's answer. The step timeout is ruled out by its reason
# above, not by these words. The last group covers the machine's own network dropping for a moment
# (Wi-Fi change, sleep, VPN): macOS "can't assign requested address", Linux "cannot assign", and DNS
# failures such as getaddrinfo or "nodename nor servname".
_TRANSIENT_WORDS = (
    'overloaded',
    r'rate[\s_-]?limit',
    'too many requests',
    r'\b(?:429|502|503|504|529)\b',
    'temporar(?:y|ily)',
    'service unavailable',
    'bad gateway',
    'gateway time-?out',
    'server error',
    'api_error',
    'internal error',
    'connection (?:reset|refused|error|aborted|closed|lost)',
    'econnreset',
    'econnrefused',
    'network',
    'socket hang up',
    'read timed out',
    'timed out while',
    'try again',
    "(?:can'?t|cannot) assign requested address",
    'eaddrnotavail',
    'getaddrinfo',
    'nodename nor servname',
    'name or service not known',
)
TRANSIENT_RE = re.compile('|'.join(_TRANSIENT_WORDS), re.IGNORECASE)
# Plan name shown to the owner for each subscription engine.
PLAN_NAMES = dict(
    (
        ('claude-code', 'Claude'),
        ('codex', 'ChatGPT'),
        ('grok-cli', 'SuperGrok'),
        ('antigravity-cli', 'Google'),
    )
)
_CLOCK = '%H:%M %d/%m'


def max_retries() -> int:
    """Failures allowed per chain, from NAOTA_TEAM_AUTO_RETRIES, kept between 0 and 10."""
    raw = os.environ.get('NAOTA_TEAM_AUTO_RETRIES', str(DEFAULT_MAX_RETRIES))
    allowed = DEFAULT_MAX_RETRIES
    with contextlib.suppress(ValueError):
        allowed = min(max(int(raw), 0), 10)
    return allowed


def _chain_of(step: dict) -> tuple:
    return (
        step.get('kind'),
        step.get('agent_key'),
        step.get('brief') or '',
        step.get('job_revision'),
    )


def chain_failures(steps: list, step: dict) -> int:
    """Failed steps in the chain of `step` (same kind, member, brief and job revision)."""
    # `step` counts too once it is marked failed. A retry adds a new step with the same four
    # fields, so this is the number of attempts made so far.
    wanted = _chain_of(step)
    failed = (other for other in steps if other.get('status') == 'failed')
    return sum(_chain_of(other) == wanted for other in failed)


def _eligible(out: dict, role: str, tool_roles: tuple, failures: int, limit: int) -> bool:
    """Whether this failure may retry at all, before looking at its error text."""
    within_budget = limit > 0 and 1 <= failures <= limit
    engine_error = str(out.get('status') or '') == 'error' and not out.get('before_engine')
    reason_ok = str(out.get('reason') or '') not in NO_RETRY_REASONS
    # A step with tools retries only when it is known to have called none.
    no_side_effects = role not in tool_roles or out.get('tool_calls') == 0
    return within_budget and engine_error and reason_ok and no_side_effects


def _plan_limit(text: str, provider: str, moment: float):
    """The subscription limit found in `text`, or None (the detector must never add a failure)."""
    hint = limit_learner.ENGINE_HINT_BY_PROVIDER.get(str(provider or ''), '')
    found = None
    with contextlib.suppress(Exception):
        found = limit_learner.parse_subscription_limit(text, engine_hint=hint, now=moment)
    return found


def _hit_field(hit, name: str, fallback):
    return getattr(hit, name, fallback) or fallback


def _schedule(out: dict, failures: int, allowed: int, provider: str, now) -> dict | None:
    moment = _now() if now is None else float(now)
    text = f'{out.get("error") or ""}\n{out.get("detail") or ""}'
    counts = {'attempt': failures + 1, 'of': allowed + 1}
    hit = _plan_limit(text, provider, moment)
    answer = None
    if hit is None:
        if TRANSIENT_RE.search(text):
            pause = BACKOFF_S[min(failures, len(BACKOFF_S)) - 1]
            answer = {**counts, 'kind': 'transient', 'at': moment + pause}
    else:
        reset = float(_hit_field(hit, 'reset_epoch', 0))
        due = reset + LIMIT_GRACE_S if reset > moment else moment + LIMIT_UNKNOWN_WAIT_S
        # A wait longer than LIMIT_MAX_WAIT_S blocks the job instead.
        if due - moment <= LIMIT_MAX_WAIT_S:
            answer = {
                **counts,
                'kind': 'limit',
                'at': due,
                'plan': PLAN_NAMES.get(str(_hit_field(hit, 'engine', '')), ''),
                'reset_text': str(_hit_field(hit, 'reset_text', '')).strip()[:80],
            }
    return answer


def plan(
    out: dict,
    *,
    role: str,
    tool_roles: tuple,
    failures: int,
    provider: str = '',
    now: float | None = None,
) -> dict | None:
    """When the failed step should run again by itself, or None to block the job as before.

    The answer is {"kind": "limit" | "transient", "at": epoch, "attempt": n, "of": max, and for a
    limit also "plan": plan name, "reset_text": the provider's words}."""
    allowed = max_retries()
    retry = None
    if _eligible(out, role, tool_roles, failures, allowed):
        retry = _schedule(out, failures, allowed, provider, now)
    return retry


def clock_text(at: float) -> str:
    """The retry time in the OWNER's time zone (a VPS usually runs on UTC)."""
    # Any trouble with the owner's zone falls back to the machine's own.
    with contextlib.suppress(Exception):
        return _datetime.fromtimestamp(at, localefmt.tz()).strftime(_CLOCK)
    return strftime(_CLOCK, localtime(at))


def reason_text(retry: dict, who: str, error: str) -> str:
    """The line shown on the job card and in the team chat; calm, the owner has nothing to do."""
    fields = {
        'w': who,
        't': clock_text(float(retry['at'])),
        'n': int(retry['attempt']),
        'm': int(retry['of']),
    }
    if retry['kind'] == 'limit':
        provider_words = retry.get('reset_text') or ''
        fields['p'] = retry.get('plan') or localefmt.chu('thuê bao', 'subscription')
        fields['s'] = f' ({provider_words})' if provider_words else ''
        wording = (
            'Gói {p} hết lượt{s}. Tự chạy lại bước của {w} lúc {t} (lần {n}/{m}).',
            "The {p} plan is out of quota{s}. {w}'s step runs again on its own at {t} (attempt {n}/{m}).",
        )
    else:
        fields['e'] = str(error or '').strip()[:160] or '-'
        wording = (
            '{w} gặp lỗi tạm thời ({e}). Tự chạy lại lúc {t} (lần {n}/{m}).',
            '{w} hit a temporary error ({e}). Running again on its own at {t} (attempt {n}/{m}).',
        )
    return localefmt.chu(*wording, **fields)
