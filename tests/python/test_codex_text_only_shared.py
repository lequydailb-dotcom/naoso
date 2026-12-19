"""Codex can run Auto goal turns in text-only mode.

    python tests/run.py codex_text_only_shared      (no network, no Codex binary needed)

An Auto goal whose background engine was ChatGPT (Codex) never ran: `resonance.pick_text_only_link`
rejected every engine with native tools, and `aux_engine.strip_tools` only cleared Codex's MCP, so
Codex still had its shell. The group turn already had a tested text-only recipe for Codex
(team_engine). That recipe now lives in `claude_cli` and is shared: `strip_tools` applies it, and
the Resonance gate accepts a Codex link only while `codex_is_text_only` holds.
"""

from _paths import ROOT, SERVER  # noqa: F401
import copy
import os
import tempfile
import types

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-codex-text-only-'))

import aux_engine  # noqa: E402
import claude_cli  # noqa: E402
import resonance as R  # noqa: E402
import team_engine  # noqa: E402
from claude_cli import CodexCLI, codex_is_text_only, codex_text_only  # noqa: E402

fails = []


def check(label, passed, extra=''):
    detail = f'  [{extra}]' if extra and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        fails.append(label)


def tooled_codex(**overrides):
    """A Codex wired the way a normal chat turn is: hub profile, steering, extra tools on."""
    engine = CodexCLI(cwd=tempfile.mkdtemp(prefix='cx-'), tag='resonance', model='gpt-5.5')
    engine.profile = 'naota'
    engine.hub_turn = True
    engine.steer = True
    engine.sandbox = None
    engine.extra_config = [
        'mcp_servers.naota.http_headers.X-Naota-Vault="/b"',
        'features.shell_tool=true',
        'web_search="live"',
        'service_tier="priority"',
        'model_reasoning_effort="high"',
    ]
    for name, value in overrides.items():
        setattr(engine, name, value)
    return engine


# 1. The recipe itself.
text_only = codex_text_only(tooled_codex())
flags = text_only.extra_config
check(
    'text-only: no profile, no hub key, no steering',
    text_only.profile is None and not text_only.hub_turn and not text_only.steer,
)
check('text-only: read-only sandbox', text_only.sandbox == 'read-only')
check(
    'text-only: MCP wiped, web search off',
    'mcp_servers={}' in flags and 'web_search="disabled"' in flags,
    flags,
)
check(
    'text-only: every native tool feature off',
    all(f'features.{name}=false' in flags for name in claude_cli.CODEX_TEXT_ONLY_OFF_FEATURES),
)
check(
    'text-only: earlier MCP, feature and web overrides are gone',
    not any(
        flag.startswith('mcp_servers.naota')
        or flag in ('features.shell_tool=true', 'web_search="live"')
        for flag in flags
    ),
    flags,
)
check(
    'text-only: normal service tier',
    'service_tier="default"' in flags and 'service_tier="priority"' not in flags,
    flags,
)
check('text-only: unrelated settings kept', 'model_reasoning_effort="high"' in flags)
check('text-only: verified', codex_is_text_only(text_only))
argv = text_only._build_args() if text_only.cli_path else None
if argv:
    check(
        'argv: read-only sandbox, no bypass, no profile',
        '--dangerously-bypass-approvals-and-sandbox' not in argv
        and argv[argv.index('--sandbox') + 1] == 'read-only'
        and '-p' not in argv,
        argv,
    )

# 2. Loosening any part of it afterwards makes the check fail.
LOOSENINGS = [
    ('an MCP server added back', lambda e: e.extra_config.append('mcp_servers.x.command="sh"')),
    ('a feature turned back on', lambda e: e.extra_config.append('features.shell_tool=true')),
    ('web search turned back on', lambda e: e.extra_config.append('web_search="live"')),
    ('a profile set', lambda e: setattr(e, 'profile', 'naota')),
    ('the hub turn key on', lambda e: setattr(e, 'hub_turn', True)),
    ('live steering on', lambda e: setattr(e, 'steer', True)),
    ('the sandbox loosened', lambda e: setattr(e, 'sandbox', 'workspace-write')),
    ('the sandbox bypassed', lambda e: setattr(e, 'sandbox', None)),
    ('a feature flag dropped', lambda e: e.extra_config.remove('features.shell_tool=false')),
]
for description, loosen in LOOSENINGS:
    loosened = copy.deepcopy(text_only)
    loosen(loosened)
    check(f'check refuses: {description}', not codex_is_text_only(loosened))
check('check refuses a Codex never put in text-only mode', not codex_is_text_only(tooled_codex()))

# 3. A single recipe: the group turn uses the same function and the same list.
check(
    'team_engine uses the shared recipe',
    team_engine.codex_text_only is codex_text_only
    and team_engine.CODEX_OFF_FEATURES == claude_cli.CODEX_TEXT_ONLY_OFF_FEATURES,
)

# 4. strip_tools (judge, reply policy, Auto goal...) now makes Codex text-only, not just MCP-free.
tool_free_base = types.SimpleNamespace(
    allowed_tools=['naota_khong_cong_cu'], cwd=tempfile.mkdtemp(prefix='cx-base-')
)
for sandbox_mode in ('auto', 'off'):
    os.environ['NAOTA_CODEX_SANDBOX'] = sandbox_mode
    stripped = aux_engine.strip_tools(tooled_codex(), tool_free_base)
    check(
        f'strip_tools (NAOTA_CODEX_SANDBOX={sandbox_mode}): Codex verified text-only',
        codex_is_text_only(stripped),
    )
os.environ.pop('NAOTA_CODEX_SANDBOX', None)


# 5. The Resonance gate.
CODEX_SPEC = {'provider': 'openai-oauth', 'model': 'gpt-5.5'}


def gate(engine, spec=CODEX_SPEC):
    return R.pick_text_only_link(engine, tool_free_base, spec, aux_engine._FallbackChain)


stripped = aux_engine.strip_tools(tooled_codex(), tool_free_base)
picked, info = gate(stripped)
check(
    'gate: text-only Codex accepted on the chosen provider',
    picked is stripped and info['text_only'] is True and info['provider'] == 'openai-oauth',
    info,
)
picked, info = gate(tooled_codex())
check(
    'gate: Codex with native tools still refused',
    picked is None and 'công cụ native' in info.get('blocked', ''),
    info,
)
loosened = aux_engine.strip_tools(tooled_codex(), tool_free_base)
loosened.extra_config.append('mcp_servers.x.command="sh"')
picked, info = gate(loosened)
check('gate: Codex loosened after strip_tools refused', picked is None, info)
lookalike = types.SimpleNamespace(
    text_only=True,
    profile=None,
    hub_turn=False,
    steer=False,
    sandbox='read-only',
    extra_config=list(stripped.extra_config),
    provider='grok-cli',
    model='',
)
picked, info = gate(lookalike, {'provider': 'grok-cli'})
check('gate: another engine dressed like Codex is not accepted', picked is None, info)

# 6. The advice shown to the owner lists ChatGPT (Codex) as a choice that works.
resonance_src = open(os.path.join(SERVER, 'resonance.py'), encoding='utf-8').read()
check('goal advice lists ChatGPT (Codex)', resonance_src.count('Claude Code, ChatGPT (Codex)') >= 2)

if fails:
    raise SystemExit(f'{len(fails)} FAIL: {fails}')
print('ALL PASS')
