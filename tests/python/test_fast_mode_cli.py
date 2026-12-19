"""Fast mode on the CLI brains: Claude Code (driven through the Agent SDK) and Codex CLI.

Run: python tests/run.py fast_mode_cli
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import contextlib
import json
import os
from tempfile import mkdtemp

os.environ.setdefault('NAOTA_STATE_DIR', mkdtemp(prefix='naota-fastcli-'))

import fast_mode  # noqa: E402
import codex_models  # noqa: E402
import main  # noqa: E402
from claude_sdk_engine import ClaudeSDK, map_message  # noqa: E402

failures = []


def check(name, cond, extra=''):
    tail = f'  [{extra}]' if extra and not cond else ''
    print(f"{'ok  ' if cond else 'FAIL'} {name}{tail}")
    if not cond:
        failures.append(name)


class FakeRunner:
    """The three fields _cli_fast and _codex_fast read or write on an engine."""

    def __init__(self, model='', extra_config=()):
        self.model, self.extra_config, self.fast_settings = model, list(extra_config), None


@contextlib.contextmanager
def bolt_on():
    """The user pressed the bolt for this turn."""
    token = fast_mode.use(True)
    try:
        yield
    finally:
        fast_mode.CURRENT.reset(token)


def fast_flag(settings_json):
    # settings also carries claudeMdExcludes (see test_token_luot_claude.py), so only read the
    # fastMode field.
    return json.loads(settings_json or '{}').get('fastMode')


def claude_after(model):
    runner = FakeRunner(model)
    main._cli_fast(runner)
    return runner


def codex_after(model, extra_config=()):
    runner = FakeRunner(model, extra_config)
    main._codex_fast(runner)
    return runner


# 1. Claude Code: settings '{"fastMode": true}' only with the bolt on AND a model that supports it.
with bolt_on():
    opus = claude_after('claude-opus-5-5')
    check(
        'Claude Code + bolt on + Opus 5.5: fastMode setting',
        fast_flag(opus.fast_settings) is True,
        opus.fast_settings,
    )
    check(
        'Claude Code + Sonnet: fastMode false (model does not support it)',
        json.loads(claude_after('claude-sonnet-5-5').fast_settings).get('fastMode') is False,
    )
check(
    'Claude Code + bolt off: fastMode false, so a persisted /fast cannot bill 2x',
    json.loads(claude_after('claude-opus-5-5').fast_settings).get('fastMode') is False,
)


def sdk_settings(engine):
    return getattr(engine._options(), 'settings', None)


fast_sdk = ClaudeSDK(tag='chat', model='claude-opus-5-5')
fast_sdk.fast_settings = fast_mode.claude_sdk_settings('claude-opus-5-5', True)
check(
    'ClaudeAgentOptions carries settings when fast',
    fast_flag(sdk_settings(fast_sdk)) is True,
    sdk_settings(fast_sdk),
)
untouched_sdk = ClaudeSDK(tag='chat', model='claude-opus-5-5')
check(
    'background Claude Code runs (never touched by _cli_fast) send fastMode false',
    fast_flag(sdk_settings(untouched_sdk)) is False,
    sdk_settings(untouched_sdk),
)

# The SDK hands Claude Code's init data through, and Naota keeps the real Fast mode state from it.
from claude_agent_sdk import SystemMessage  # noqa: E402

init_data = {
    'session_id': 'x',
    'fast_mode_state': 'cooldown',
    'fast_mode_disabled_reason': 'rate limit',
}
map_message(SystemMessage(subtype='init', data=init_data))
reported = fast_mode.states().get('anthropic-cli', {})
check(
    'Claude Code reported state is remembered for the tooltip',
    reported == {'state': 'cooldown', 'reason': 'rate limit'},
    reported,
)

# 2. Codex: the model list keeps the service tiers; the bolt asks for priority, off forces default.
MODEL_LIST = [
    {
        'id': 'gpt-x',
        'displayName': 'X',
        'serviceTiers': [{'id': 'priority', 'name': 'Fast'}],
        'defaultServiceTier': 'priority',
    },
    {'id': 'gpt-y', 'displayName': 'Y', 'serviceTiers': []},
]
items = codex_models._normalize_items(MODEL_LIST)
check(
    'model list keeps service tier ids',
    [item.get('service_tiers') for item in items[:2]] == [['priority'], []],
    items,
)
codex_models._remember_tiers(items)
check(
    'tiers_for reads the cache',
    (codex_models.tiers_for('gpt-x'), codex_models.tiers_for('gpt-y')) == (['priority'], []),
)

DEFAULT_TIER = 'service_tier="default"'
with bolt_on():
    fast_x = codex_after('gpt-x', ['model_reasoning_effort=medium', DEFAULT_TIER])
    check(
        'Codex + bolt on: service_tier priority replaces any earlier tier, keeps the effort',
        fast_x.extra_config == ['model_reasoning_effort=medium', 'service_tier="priority"'],
        fast_x.extra_config,
    )
    fast_y = codex_after('gpt-y')
    check(
        'Codex + bolt on + model without a priority tier: nothing',
        fast_y.extra_config == [],
        fast_y.extra_config,
    )
normal_x = codex_after('gpt-x')
check(
    'Codex + bolt off: forces the normal tier',
    normal_x.extra_config == [DEFAULT_TIER],
    normal_x.extra_config,
)

# Codex in the background (loops, reminders, kanban, team turns) never gets the bolt. It must force
# the normal tier, or a config.toml saying service_tier = "priority" would run all of them fast.
import aux_engine  # noqa: E402
import team_engine  # noqa: E402
from claude_cli import CodexCLI  # noqa: E402


class LoopJob:
    """The attributes aux_engine._build_codex reads from a background job."""

    cwd, tag, system_prompt = '.', 'loop', 'x'
    naota_vault, naota_mode = None, 'auto'


background = aux_engine._build_codex({'model': 'gpt-x'}, LoopJob(), 'auto', 'loop')
check(
    'background Codex runs force the normal tier',
    DEFAULT_TIER in background.extra_config,
    background.extra_config,
)
team_turn = team_engine.codex_text_only(CodexCLI(cwd='.', tag='team', model='gpt-x'))
check(
    'team Codex turns force the normal tier',
    DEFAULT_TIER in team_turn.extra_config,
    team_turn.extra_config,
)

# The tooltip on the bolt reads those remembered states.
from fastapi.testclient import TestClient  # noqa: E402

reply = TestClient(main.app, base_url='http://localhost').get('/model/fast-state')
check(
    'GET /model/fast-state returns the remembered states',
    reply.status_code == 200
    and reply.json().get('states', {}).get('anthropic-cli', {}).get('state') == 'cooldown',
    reply.text[:200],
)

# 3. Wiring: both chat entry points set the per-turn choice right beside the thinking level, and
# call the helpers.
with open(os.path.join(SERVER, 'main.py'), encoding='utf-8') as handle:
    src = handle.read()


def uses(*snippets):
    return sum(map(src.count, snippets))


check(
    'dashboard and Telegram turns set fast_mode next to the thinking level',
    # The level comes from _session_reasoning (dashboard) and _bot_turn_reasoning (Telegram, bots).
    't.reasoning = _session_reasoning(t.mcfg,' in src
    and 'reasoning = _bot_turn_reasoning(mcfg, prov, bot, agent)' in src
    and uses('fast_mode.use(mcfg.get("fast") is True', 'fast_mode.use(t.mcfg.get("fast") is True')
    >= 2,
)
check(
    'Codex call sites apply the tier right after the effort',
    uses('_codex_fast(runner)', '_codex_fast(codex)') >= 2,
)
check('Claude Code call sites apply fast right after the effort', uses('_cli_fast(cli)') >= 2)
check(
    "customer chatbots do not inherit the owner's bolt",
    'fast_mode.use(mcfg.get("fast") is True and not bot)' in src,
)
check('compaction spawned from a turn runs at the normal tier', uses('fast_mode.normal(') >= 2)
helpers = src[src.index('def _workflow_agent_helpers') :]
helpers = helpers[: helpers.index('\ndef ', 10)]
check('workflow Codex agents force the normal tier', DEFAULT_TIER in helpers)

if failures:
    print(f'\nFAIL - test_fast_mode_cli: {len(failures)}')
    raise SystemExit(1)
print('\nOK - test_fast_mode_cli: all pass')
