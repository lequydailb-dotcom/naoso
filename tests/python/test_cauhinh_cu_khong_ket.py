"""An older install upgrading: the saving level has to work straight away.

    python tests/run.py cauhinh_cu_khong_ket

Why this file exists. The saving level was switched on for a ChatGPT plan, yet the line under
each answer kept saying "Đầy đủ". The machine had Naota from before, and that was the whole story:

  - `write_settings` writes back the ENTIRE merged config, so the defaults of that day get frozen
    into settings.json the first time the user presses anything at all.
  - `read_settings` lays the file OVER the defaults, so a later, wider default is NEVER seen by a
    machine that already has a file. New defaults only reach new installs.
  - `memory_canary` and `lazy_skill_canary` used to allow only `provider_kinds: ["api"]`, so every
    machine that ran before that change has `["api"]` pinned in settings.json.

Put together: the owner upgrades, picks the Optimised level, the page says in green that it is on
and takes effect now, and every turn on a ChatGPT or Claude plan still sends the full CLAUDE.md
because all three sources are dropped as `provider_kind_not_allowed`. No error, no warning, just
"Đầy đủ" under each answer and a token bill that does not shrink. Lower-level tests miss it
because they run on a clean machine, where the new defaults are always right.

This file builds EXACTLY such an old machine: it writes an old-style settings.json BEFORE config
loads, then picks the level the way a user does.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

# The file MUST exist before config is imported: config reads NAOTA_STATE_DIR at import time.
STATE = Path(tempfile.mkdtemp(prefix='naota-cu-'))
os.environ['NAOTA_STATE_DIR'] = str(STATE)
SETTINGS_FILE = STATE / 'settings.json'


def pinned_to_api():
    """One canary block exactly as an older install saved it."""
    return {'allocation_basis_points': 0, 'provider_kinds': ['api'], 'channels': ['dashboard']}


OLD_SETTINGS = {
    'model': {'main': {'provider': 'openai-oauth', 'model': 'gpt-5.6-luna'}},
    'context_runtime': {
        'mode': 'shadow',
        **{
            name: pinned_to_api()
            for name in ('conversation_state_canary', 'memory_canary', 'lazy_skill_canary')
        },
    },
}
SETTINGS_FILE.write_text(json.dumps(OLD_SETTINGS, ensure_ascii=False), encoding='utf-8')

import config as cfg  # noqa: E402
import main  # noqa: E402

failed = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed.append(label)


SUBSCRIPTIONS = {'api', 'cli', 'oauth'}

BRAIN = Path(tempfile.mkdtemp(prefix='naota-cu-brain-'))
facts_dir = BRAIN / 'Memory' / 'facts'
facts_dir.mkdir(parents=True, exist_ok=True)
(BRAIN / 'Memory' / 'MEMORY.md').write_text('- [user] Chu ho nuoc mam\n', encoding='utf-8')
(facts_dir / 'a.md').write_text(
    '---\ntype: user\n---\nChu ho kinh doanh nuoc mam.\n', encoding='utf-8'
)
(BRAIN / 'skills').mkdir(exist_ok=True)

# ---- 1. the old file pins ["api"]; what is read back must already be widened ----
runtime_cfg = cfg.read_settings()['context_runtime']


def kinds(block):
    return set(runtime_cfg[block]['provider_kinds'])


check('mảng bộ nhớ được nới cho cả gói thuê bao', kinds('memory_canary') >= SUBSCRIPTIONS)
check('mảng skill cũng vậy', kinds('lazy_skill_canary') >= SUBSCRIPTIONS)
# A block meant ONLY for API engines must not be widened blindly: Claude Code and Codex keep
# their own thread, so adding the transcript to the system prompt would send it TWICE.
check(
    'CANARY: mảng gửi lại lịch sử vẫn chỉ dành cho engine API',
    runtime_cfg['conversation_state_canary']['provider_kinds'] == ['api'],
)
# An operator who added an unusual brain kind keeps it: the function only ever WIDENS.
#
# `channels` has to list ALL of today's defaults, or it becomes the thing that gets widened and
# the function returns True, so the probe no longer tests what it means to. An earlier version
# hardcoded ["dashboard"] and turned red once the default also opened telegram.
widen = cfg._no_rong_pham_vi_bo_nao
default_channels = list(cfg._DEFAULT['context_runtime']['memory_canary']['channels'])
custom_kinds = ['api', 'cli', 'oauth', 'loai-rieng']
custom = {
    'context_runtime': {
        'memory_canary': {'provider_kinds': custom_kinds, 'channels': default_channels}
    }
}
changed = widen(custom)
check(
    'chỉ nới, không bao giờ thu hẹp',
    changed is False
    and custom['context_runtime']['memory_canary']['provider_kinds'][-1] == 'loai-rieng',
)
api_only = {'context_runtime': {'memory_canary': {'provider_kinds': ['api']}}}
check('và báo lại là có sửa hay không', widen(api_only) is True)
check('cấu hình không có context_runtime thì bỏ qua êm', widen({}) is False)

# ---- 2. picking Optimised on that old machine has to save for REAL ----
preset = asyncio.run(main.runtime_preset_set(level='saving'))
check('bấm mức Tối ưu thì mode sang canary', preset.get('mode') == 'canary')

QUESTION = 'naota tiet kiem token the nao'


def prepare(session, provider, model, kind):
    history = [{'role': 'user', 'content': QUESTION, 'id': 1}]
    return main._get_adaptive_context().prepare(
        None,
        QUESTION,
        BRAIN,
        session,
        history,
        'dashboard',
        provider,
        model,
        kind,
        lambda a, b: 'BO LUAT DAI ' * 60,
    )


plan = prepare('s-cu', 'openai-oauth', 'gpt-5.6-luna', 'oauth')
check(
    'CANARY: máy cài từ trước, bấm Tối ưu trên gói ChatGPT là tiết kiệm thật',
    (plan.action, plan.reason) == ('use', 'compiled'),
)
if plan.action != 'use':
    print(f'     -> action={plan.action} reason={plan.reason}')
    for feature, status in (plan.feature_status or {}).items():
        print(f"        {feature}: assigned={status.get('assigned')} reason={status.get('reason')}")

cli_plan = prepare('s-cu-cli', 'anthropic-cli', 'opus', 'cli')
check('gói Claude Code trên máy cũ cũng vậy', cli_plan.action == 'use')

# Once the level is picked, settings.json ITSELF gets repaired too, so whoever opens the file
# sees no dead value, and nothing has to be repaired in memory again next time.
on_disk = json.loads(SETTINGS_FILE.read_text(encoding='utf-8'))
memory_block = (on_disk.get('context_runtime') or {}).get('memory_canary') or {}
check(
    'và bản ghi trên đĩa cũng được chữa luôn',
    set(memory_block.get('provider_kinds') or []) >= SUBSCRIPTIONS,
)

print('\nFAILED: ' + ', '.join(failed) if failed else '\nAll passed')
sys.exit(1 if failed else 0)
