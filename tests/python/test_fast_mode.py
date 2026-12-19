"""Fast mode helpers: which models support it, the parameters each provider needs, how a refusal
is recognised, the per-turn ContextVar, and the last state seen for each brain.

Run: python tests/run.py fast_mode
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import json

import fast_mode  # noqa: E402

failures = []


def check(name, cond, extra=''):
    tail = f'  [{extra}]' if extra and not cond else ''
    print(f"{'ok  ' if cond else 'FAIL'} {name}{tail}")
    if not cond:
        failures.append(name)


# Which Claude models support it. Per the spec only Opus 5.5, Opus 5 and Opus 4.8 do; an empty
# model and the "opus" alias both mean Opus 5.5.
CLAUDE_SUPPORT = {
    '': True,
    'opus': True,
    'claude-opus-5-5': True,
    'claude-opus-5': True,
    'claude-opus-4-8': True,
    'claude-opus-4-7': False,
    'claude-sonnet-5-5': False,
    'sonnet': False,
    'claude-opus-5-50': False,
    'claude-opus-5-20261001': True,
    'claude-opus-5-5-20261001': True,
}
for model, supported in CLAUDE_SUPPORT.items():
    check(
        f'claude_supports({model!r}) == {supported}',
        fast_mode.claude_supports(model) is supported,
    )


def sdk_settings(model, on):
    return json.loads(fast_mode.claude_sdk_settings(model, on) or '{}')


check(
    'Claude Code: fastMode true only when on and supported',
    sdk_settings('claude-opus-5-5', True) == {'fastMode': True},
)
# From review: Claude Code keeps /fast in ~/.claude/settings.json, so "off" has to send false
# explicitly.
check(
    'Claude Code: off or unsupported sends fastMode false (overrides a persisted /fast)',
    all(
        json.loads(fast_mode.claude_sdk_settings(model, on)) == {'fastMode': False}
        for model, on in (('claude-opus-5-5', False), ('claude-sonnet-5-5', True))
    ),
)

headers, body = fast_mode.anthropic_params('claude-opus-4-8', True)
check(
    'Anthropic API: beta header and speed when on',
    (headers, body) == ({'anthropic-beta': 'fast-mode-2026-02-01'}, {'speed': 'fast'}),
    (headers, body),
)
check(
    'Anthropic API: nothing when off or unsupported',
    all(
        fast_mode.anthropic_params(model, on) == ({}, {})
        for model, on in (('claude-opus-4-8', False), ('claude-sonnet-5-5', True))
    ),
)

PRIORITY = {'service_tier': 'priority'}
check(
    'OpenAI API uses service_tier fast',
    fast_mode.compat_params('openai', True) == {'service_tier': 'fast'},
)
check(
    'OpenRouter and Gemini use service_tier priority',
    all(fast_mode.compat_params(name, True) == PRIORITY for name in ('openrouter', 'gemini')),
)
NO_FAST_MODE = ('groq', 'deepseek', 'ollama', 'ollama-local', 'grok-cli', 'antigravity-cli')
check(
    'brains without Fast mode get nothing',
    all(fast_mode.compat_params(name, True) == {} for name in NO_FAST_MODE),
)
check('compat params are empty when off', fast_mode.compat_params('openai', False) == {})
check(
    'ChatGPT OAuth Responses uses service_tier priority only when on',
    (fast_mode.responses_params(True), fast_mode.responses_params(False)) == (PRIORITY, {}),
)

DEFAULT_TIER = 'service_tier="default"'
CODEX_CASES = (
    (
        'Codex on with a priority tier asks for priority',
        ('gpt-6.1-sol', True, ['priority']),
        'service_tier="priority"',
    ),
    (
        'Codex off forces the normal tier (some models default to priority)',
        ('gpt-6-sol', False, ['priority']),
        DEFAULT_TIER,
    ),
    ('Codex on for a model without a priority tier sends nothing', ('x', True, []), None),
    (
        'Codex off for a model without tiers still forces default (config may set priority)',
        ('x', False, []),
        DEFAULT_TIER,
    ),
)
for name, args, expected in CODEX_CASES:
    got = fast_mode.codex_override(*args)
    check(name, got is None if expected is None else got == expected)

refused = fast_mode.refused
check(
    'refused: 400 naming the parameter',
    refused(400, 'This model does not support the `speed` parameter', 'speed'),
)
check(
    'refused: 422 naming service_tier',
    refused(422, 'invalid value for service_tier', 'service_tier'),
)
check(
    'refused: Anthropic overload on speed counts',
    refused(529, 'overloaded', 'speed') and refused(429, 'rate limited', 'speed'),
)
check('not refused: 400 about something else', not refused(400, 'max_tokens too large', 'speed'))
check(
    'not refused: 429 for service_tier is a normal rate limit',
    not refused(429, 'rate limited', 'service_tier'),
)
check('not refused: success', not refused(200, '', 'speed'))

check('ContextVar defaults to off (background runs never set it)', fast_mode.current() is False)


@contextlib.contextmanager
def fast_turn():
    """Switch Fast mode on for the code inside, as a chat turn does, and undo it afterwards."""
    token = fast_mode.use(True)
    try:
        yield
    finally:
        fast_mode.CURRENT.reset(token)


async def read_flag():
    return fast_mode.current()


async def turn_with_child(wrap=lambda coro: coro):
    """Inside a fast turn, run read_flag() as a child task (through `wrap`); return both views."""
    with fast_turn():
        child = await asyncio.create_task(wrap(read_flag()))
        return fast_mode.current(), child


seen_in_turn, _ = asyncio.run(turn_with_child())
check('a turn that turns it on sees it', seen_in_turn is True)
seen_in_turn, seen_in_background = asyncio.run(turn_with_child(fast_mode.normal))
check(
    'background work spawned from a turn through normal() runs at the normal tier',
    seen_in_turn is True and seen_in_background is False,
)
check('after the turn it is off again', fast_mode.current() is False)

fast_mode.remember('anthropic-cli', 'cooldown', 'rate limit')
fast_mode.remember('openai', 'fallback', 'service_tier not supported')
states = fast_mode.states()
claude_state = states.get('anthropic-cli', {})
check(
    'remembers the last state per brain',
    (claude_state.get('state'), claude_state.get('reason')) == ('cooldown', 'rate limit')
    and states.get('openai', {}).get('state') == 'fallback',
    states,
)
fast_mode.remember('anthropic-cli', 'on')
check(
    'a later state replaces the earlier one',
    fast_mode.states()['anthropic-cli'] == {'state': 'on', 'reason': ''},
    fast_mode.states(),
)

if failures:
    print(f'\nFAIL - test_fast_mode: {len(failures)}')
    raise SystemExit(1)
print('\nOK - test_fast_mode: all pass')
