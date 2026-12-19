"""The composer's Fast bolt (settings.model.fast) translated into each engine's own parameter.

Every engine asks this module which parameter switches on its fast tier, so none of them ever sends a
parameter its model does not advertise (spec: composer-plus-fast-mode).

- Only the two chat entry points, the dashboard turn and the Telegram turn, call `use(...)`, next
  to where they read the thinking level; engines then read `current()` beside the thinking level.
- Loops, reminders, kanban, teams and voice never call `use`, so like the thinking level they stay
  on the normal tier.
- When a provider refuses the parameter (a 400 naming it, or 429/529 for Anthropic's `speed`) the
  engine tries once more without it. The bolt must never be the reason a turn fails.
- `remember` and `states` hold the last state each engine reported, shown in the bolt tooltip."""

import json
import re
from collections.abc import Coroutine
from contextvars import ContextVar, Token
from threading import Lock

CURRENT: ContextVar[bool] = ContextVar('naota_fast_mode', default=False)

ANTHROPIC_BETA = 'fast-mode-2026-02-01'

# Claude's fast tier exists for Opus 5.5, Opus 5 and Opus 4.8. A blank model (Claude Code's default)
# and the bare "opus" alias both resolve to Opus 5.5. The version has to close the id or be followed
# by a -YYYYMMDD date, so that "opus-5-50" is not taken for Opus 5.
_FAST_OPUS_RE = re.compile(r'opus-(?:5-5|4-8|5)(?=$|-\d{8}(?!\d)|[^-\d.])')

# Value of `service_tier` that each OpenAI-compatible provider documents for its fast tier.
_COMPAT_TIER = dict(openai='fast', openrouter='priority', gemini='priority')

_CODEX_PRIORITY = 'service_tier="priority"'
_CODEX_DEFAULT = 'service_tier="default"'

_REASON_MAX = 200
_reported_lock = Lock()
_reported: dict[str, dict[str, str]] = {}


def use(on: bool) -> Token[bool]:
    """Record this turn's bolt choice; hand the returned token to `CURRENT.reset`."""
    return CURRENT.set(bool(on))


def current() -> bool:
    return bool(CURRENT.get())


def claude_supports(model: str | None) -> bool:
    name = str(model or '').strip().lower()
    return name in ('', 'opus') or _FAST_OPUS_RE.search(name) is not None


def claude_sdk_settings(model: str | None, on: bool) -> str:
    """JSON text for `ClaudeAgentOptions(settings=...)`, always stating fastMode outright.

    Claude Code saves /fast into ~/.claude/settings.json and Naota loads user settings, so leaving
    the key out would let one /fast typed in a terminal double the price of every Naota turn. Flag
    settings beat user settings, which makes an explicit `false` mean the normal speed."""
    wanted = bool(on) and claude_supports(model)
    return json.dumps(dict(fastMode=wanted))


def normal(coro: Coroutine) -> Coroutine:
    """Wrap background work started inside a turn (compaction, summaries) so it runs at normal speed.

    `create_task` copies the turn's context, and with it the bolt, unless the flag is cleared first."""

    async def _at_normal_speed():
        use(False)
        return await coro

    return _at_normal_speed()


def anthropic_params(model: str | None, on: bool) -> tuple[dict, dict]:
    """Extra headers and extra body for the Anthropic Messages API, as a pair."""
    headers: dict = {}
    body: dict = {}
    use_fast_tier = bool(on) and claude_supports(model)
    if use_fast_tier:
        headers['anthropic-beta'] = ANTHROPIC_BETA
        body['speed'] = 'fast'
    return headers, body


def compat_params(provider: str | None, on: bool) -> dict:
    """Extra body for OpenAI-style chat completions (OpenAI, OpenRouter, Gemini)."""
    tier = _COMPAT_TIER.get(str(provider or ''))
    if not (on and tier):
        return {}
    return {'service_tier': tier}


def responses_params(on: bool) -> dict:
    """Extra body for the Responses API behind ChatGPT sign-in."""
    return dict(service_tier='priority') if on else {}


def codex_override(model: str | None, on: bool, tiers: list[str] | None) -> str | None:
    """Value for Codex CLI's `-c` flag.

    Bolt on: `service_tier="priority"` if the model lists that tier, else no override at all.
    Bolt off: always `service_tier="default"`. Some Codex models start on `priority` and a
    config.toml may pick it too, and the owner agreed that an unlit bolt must mean the normal tier."""
    if not on:
        return _CODEX_DEFAULT
    return _CODEX_PRIORITY if 'priority' in (tiers or ()) else None


def refused(status: int | str | None, text: str | None, key: str) -> bool:
    """True when the provider rejected the fast parameter `key`, so the engine retries without it."""
    try:
        code = int(status)
    except (TypeError, ValueError):
        code = 0  # not a status at all: matches no refusal below
    throttled = key == 'speed' and code in (429, 529)
    named = code in (400, 422) and key.lower() in str(text or '').lower()
    return throttled or named


def remember(provider: str | None, state: str | None, reason: str | None = '') -> None:
    """Store the newest Fast state an engine reported: on, off, cooldown or fallback."""
    if provider and state:
        entry = {'state': str(state), 'reason': str(reason or '')[:_REASON_MAX]}
        with _reported_lock:
            _reported[str(provider)] = entry


def states() -> dict[str, dict[str, str]]:
    with _reported_lock:
        return {name: dict(entry) for name, entry in _reported.items()}
