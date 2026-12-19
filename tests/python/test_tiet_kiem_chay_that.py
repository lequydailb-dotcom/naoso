"""Turning on a saving level has to REALLY work, on EVERY brain, and report itself honestly.

    python tests/run.py tiet_kiem_chay_that

Why this file exists. The token saving page could already say how much it saves and give its
modes friendly names, yet nobody had checked the most basic thing: after a click, does it really
save? A review found four holes, all of them SILENT. The page stayed green and the user kept
paying as before:

  1. `_quota` fails closed and wants a hand-declared limit, while the suggestion table
     `model_limits.KNOWN_LIMITS` ONLY covers Groq. So OpenRouter, OpenAI, Gemini and the
     Anthropic API, once set to Optimal, switched on a dead path: every turn came back
     `hard_quota_unknown` and sent the whole CLAUDE.md. Four of the five API key engines.
  2. `/runtime/preset` only declared limits while the list was still EMPTY. Switching brain,
     which Naota actively invites, left the old brain's limits in place; `_quota` filters by
     provider, nothing matched, and saving quietly stopped.
  3. `pin_execution_path` let whoever pinned first win. On API engines the Phase 9/7/6/5 layers
     run BEFORE Phase 8 and any layer that declines a turn pins "legacy". Phase 8 took the turn
     and really shrank the context, but its "sources" pin came too late: the line under the
     answer said "Đầy đủ" and the 24 hour table filed the turn under the old path.
  4. "Siêu tiết kiệm" beats "Tối ưu" only through the shortcut for simple questions, and that
     shortcut ran only on API key engines. A subscription brain got exactly the Optimal level,
     while the page still boasted a 96% cut.

The file runs FOR REAL: build a clean machine, pick a level the way a user does, then ask the
decision layer directly which path the turn takes.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import re
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-tkct-')

import adaptive_context_runtime as acr  # noqa: E402
import config as cfg  # noqa: E402
import context_runtime  # noqa: E402
import main  # noqa: E402

QUESTION = 'doanh thu hom nay the nao'

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


def write_file(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


# A small but REAL brain: there is memory, so Phase 8 has something to select from.
BRAIN = Path(tempfile.mkdtemp(prefix='naota-tkct-brain-'))
write_file(BRAIN / 'Memory' / 'MEMORY.md', '- [user] Chu ho kinh doanh nuoc mam\n')
write_file(
    BRAIN / 'Memory' / 'facts' / 'chu.md',
    '---\ntype: user\n---\nChu ho kinh doanh nuoc mam truyen thong.\n',
)
(BRAIN / 'skills').mkdir(exist_ok=True)


def use_brain(provider, model, key_field=None):
    settings = cfg.read_settings()
    model_section = settings.setdefault('model', {})
    model_section['main'] = {'provider': provider, 'model': model}
    if key_field:
        model_section[key_field] = 'test-key'
    cfg.write_settings(settings)


def pick_level(level):
    return asyncio.run(main.runtime_preset_set(level=level))


def path_for_turn(provider, model, kind, session='s'):
    """Ask the decision layer itself whether this turn takes the saving path or the old one."""
    return main._get_adaptive_context().prepare(
        None,
        QUESTION,
        BRAIN,
        session,
        [{'role': 'user', 'content': QUESTION, 'id': 1}],
        'dashboard',
        provider,
        model,
        kind,
        lambda mem, sk: 'BO LUAT DAI ' * 60,
    )


def declared_quota_profiles():
    runtime = cfg.read_settings().get('context_runtime') or {}
    return (runtime.get('context_sources') or {}).get('quota_profiles') or []


def saving_estimate():
    return asyncio.run(main._uoc_tinh_tiet_kiem('brain'))


# ------------------------------------------------------------------
# 1. EVERY brain set to Optimal must really save
# ------------------------------------------------------------------
# The worst and quietest hole: four of the five API key engines.
BRAINS = [
    ('Groq', 'groq', 'llama-3.3-70b-versatile', 'groq_api_key', 'api'),
    ('OpenRouter', 'openrouter', 'openai/gpt-4o-mini', 'openrouter_key', 'api'),
    ('OpenAI', 'openai', 'gpt-4o-mini', 'openai_api_key', 'api'),
    ('Gemini', 'gemini', 'gemini-2.0-flash', 'gemini_api_key', 'api'),
    ('Anthropic API', 'anthropic-api', 'claude-sonnet-4', 'anthropic_api_key', 'api'),
    ('ChatGPT (gói)', 'openai-oauth', 'gpt-5.6-luna', None, 'oauth'),
    ('Claude Code (gói)', 'anthropic-cli', 'opus', None, 'cli'),
]
for label, provider, model, key_field, kind in BRAINS:
    use_brain(provider, model, key_field)
    pick_level('saving')
    decision = path_for_turn(provider, model, kind, f's-{provider}')
    check(
        f"'{label}' on Optimal really takes the saving path",
        decision.action == 'use' and decision.reason == 'compiled',
    )
    if decision.action != 'use':
        print(f'     -> action={decision.action} reason={decision.reason}')

# The default ceiling for API engines has to exist in the config itself, otherwise all of the
# above only works thanks to some hidden default somewhere.
default_runtime = cfg._DEFAULT.get('context_runtime') or {}
check(
    'the config has a default context ceiling for API key engines',
    isinstance(default_runtime.get('api_context'), dict)
    and int(default_runtime['api_context'].get('context_window') or 0) > 0,
)
api_quota = acr.AdaptiveContextCanary._api_context_quota({'context_runtime': default_runtime})
check(
    'that ceiling turns into a ready-to-use budget', bool(api_quota) and api_quota['hard_input'] > 0
)
# SOFT is the crux: this number is OUR OWN, not a provider's promise. Using it to refuse the
# user's chat turn would be overreach.
check(
    'CANARY: a self-declared ceiling must be SOFT, never used to block a chat turn',
    api_quota.get('soft') is True,
)
subscription_quota = (
    acr.AdaptiveContextCanary._subscription_quota({'context_runtime': default_runtime}) or {}
)
check('the subscription ceiling too', subscription_quota.get('soft') is True)

runtime_source = (SERVER / 'adaptive_context_runtime.py').read_text(encoding='utf-8')
quota_check_at = runtime_source.find('quota_reason = context_compiler.quota_block_reason(report)')
quota_branch = runtime_source[quota_check_at : quota_check_at + 1800]
check(
    'CANARY: over a SOFT budget falls back to the old path, NO reject',
    "budget.get('soft')" in quota_branch
    and "fallback('self_declared_soft_over_budget')" in quota_branch
    and "AdaptiveContextPlan('legacy', why" in runtime_source,
)
reject_match = re.search(r"'reject',\s*quota_reason", quota_branch)
check('the reject branch for a REAL limit is still there', reject_match is not None)
check(
    'the soft branch is tested BEFORE the reject branch',
    reject_match is not None and -1 < quota_branch.find("budget.get('soft')") < reject_match.start(),
)
# Hand-declared and LEARNED limits are real numbers and must come before any self-declared ceiling.
lookup_at = runtime_source.find('budget = self._quota(settings, provider, model)')
lookup_order = runtime_source[lookup_at : lookup_at + 700]
check(
    'CANARY: hand-declared > learned > subscription ceiling > default API ceiling',
    -1 < lookup_order.find('self._quota(')
    < lookup_order.find('self._learned_quota(')
    < lookup_order.find('self._subscription_quota(')
    < lookup_order.find('self._api_context_quota('),
)

# ------------------------------------------------------------------
# 2. Switching brain brings its limits along, instead of sticking with the old brain's
# ------------------------------------------------------------------
use_brain('groq', 'llama-3.3-70b-versatile', 'groq_api_key')
pick_level('saving')
first_profiles = declared_quota_profiles()
check(
    'picking a level on Groq declares a Groq limit',
    any(str(p.get('provider')) == 'groq' for p in first_profiles),
)
# Another Groq model: its limit has to be ADDED, not skipped.
use_brain('groq', 'qwen3-32b', 'groq_api_key')
pick_level('saving')
second_profiles = declared_quota_profiles()
check(
    'CANARY: a model switch ADDS the new limit instead of skipping it',
    len(second_profiles) > len(first_profiles),
)
check(
    "and the old limit is still there (the operator's entries are never removed)",
    {str(p.get('id')) for p in first_profiles} <= {str(p.get('id')) for p in second_profiles},
)
check(
    'picking again creates no duplicate',
    (pick_level('saving') or True) and len(declared_quota_profiles()) == len(second_profiles),
)
# With Groq limits already present, moving to a different provider must still save.
use_brain('openrouter', 'openai/gpt-4o-mini', 'openrouter_key')
pick_level('saving')
check(
    'CANARY: switching to another brain altogether still saves',
    path_for_turn('openrouter', 'openai/gpt-4o-mini', 'api', 's-doi').action == 'use',
)

# ------------------------------------------------------------------
# 3. A turn on the saving path must be RECORDED as the saving path
# ------------------------------------------------------------------
# On API engines the Phase 9/7/6/5 layers run first and any of them that declines a turn pins
# "legacy". First pin won, so Phase 8 took the turn and the label still said old path.
observer = context_runtime.ObserveRuntime(
    Path(tempfile.mkdtemp(prefix='naota-tkct-rt-')), lambda: cfg.read_settings()
)
turn = observer.start_turn('phien-ghim', 'brain', 'dashboard')
observer.pin_execution_path(turn, 'legacy', 1, 'fast-path-canary-v1', 'outside_allocation')
check('a layer that declines the turn pins the old path', turn.execution_path == 'legacy')
pinned = observer.pin_execution_path(turn, 'sources', None, 'adaptive-context-sources-v1', 'ctx')
check(
    'CANARY: when a later layer TAKES the turn the label becomes the saving path',
    pinned == 'sources' and turn.execution_path == 'sources',
)
# A real path never overwrites a real path, or the label would show whoever called last
# instead of what actually ran.
observer.pin_execution_path(turn, 'fast', None, 'fast-path-canary-v1', 'sau')
check('CANARY: a real path does NOT overwrite a real path', turn.execution_path == 'sources')
# And the old path never overwrites it backwards either.
observer.pin_execution_path(turn, 'legacy', None, 'write-single-step-v1', 'sau')
check(
    'CANARY: the old path does not overwrite a real path backwards',
    turn.execution_path == 'sources',
)

# The older invariant still holds: the SAME layer pinning again means the allocation was edited
# mid-turn, and a running turn must not switch path because someone turned a knob.
knob_turn = observer.start_turn('phien-knob', 'brain', 'dashboard')
observer.pin_execution_path(knob_turn, 'legacy', 1, 'fast-path-canary-v1', 'outside_allocation')
observer.pin_execution_path(knob_turn, 'fast', 1, 'fast-path-canary-v1', 'assigned')
check(
    'CANARY: the same layer pinning again mid-turn does NOT change the path',
    knob_turn.execution_path == 'legacy',
)

# ------------------------------------------------------------------
# 4. "Siêu tiết kiệm" must not boast a figure this brain cannot reach
# ------------------------------------------------------------------
# The label used to hard-code kind=="api", so once the shortcut opened to subscriptions the page
# still stuck "không áp" on the very level just unlocked, and the user thought they clicked the
# wrong thing. It now reads the real config, and all three kinds of brain qualify.
MAX_LEVEL_BRAINS = (
    ('gói ChatGPT', 'openai-oauth', 'gpt-5.6-luna', None),
    ('gói Claude Code', 'anthropic-cli', 'opus', None),
    ('API key', 'groq', 'llama-3.3-70b-versatile', 'groq_api_key'),
)
for label, provider, model, key_field in MAX_LEVEL_BRAINS:
    use_brain(provider, model, key_field)
    check(
        f'CANARY: {label} qualifies for Siêu tiết kiệm',
        saving_estimate()['muc']['max'].get('ap_dung') is True,
    )

use_brain('groq', 'llama-3.3-70b-versatile', 'groq_api_key')
levels = saving_estimate().get('muc') or {}
check('an API key brain: Siêu tiết kiệm applies', levels.get('max', {}).get('ap_dung') is True)
check(
    'and it really spends fewer tokens than Optimal',
    levels['max']['token_moi_request'] < levels['saving']['token_moi_request'],
)

# The UI has to DRAW that, or the right number sits in the JSON while the user still misreads.
# The level picker lives at the top of the Usage page (it used to be its own rail page).
usage_js = (ROOT / 'dashboard' / 'usage.js').read_text(encoding='utf-8')
# The Vietnamese wording moved into the i18n dictionary and usage.js only calls window.t("key"),
# so BOTH halves are checked: the page uses the right key, and vi.json says the right thing.
vi_strings = json.loads((ROOT / 'dashboard' / 'i18n' / 'vi.json').read_text(encoding='utf-8'))
check(
    "the page draws the 'không áp cho model đang dùng' mark",
    'usage.muc.na' in usage_js
    and 'tk-muc-na' in usage_js
    and 'không áp cho model đang dùng' in vi_strings.get('usage.muc.na', ''),
)
check('CANARY: and REALLY calls it when drawing the buttons', 'estimate.ap_dung === false' in usage_js)
check('there is CSS for that mark', '.tk-muc-na{' in usage_js)

# ------------------------------------------------------------------
# 5. A warning from the server must not be swallowed
# ------------------------------------------------------------------
# The server returns `canh_bao` but the UI never showed it: the user only saw a green "đã bật,
# có hiệu lực ngay" even when the server had just said the opposite.
check('CANARY: the UI reads canh_bao from the server', 'res.j.canh_bao' in usage_js)
warning_at = usage_js.find('res.j.canh_bao')
warning_code = usage_js[warning_at : warning_at + 600]
check(
    'CANARY: and puts it into the toast that is shown',
    'const warnings = (res.j.canh_bao' in usage_js[warning_at - 40 : warning_at + 20]
    and re.search(r"toastHtml\([^;]*warnings", warning_code) is not None
    and "'<div class=\"tk-muc-toast'" in usage_js,
)

print(('\nFAILED: ' + ', '.join(failures)) if failures else '\nAll passed')
sys.exit(1 if failures else 0)
