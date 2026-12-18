"""An ungated Claude workflow step is connected to the Naota hub at the run's own level.

    python tests/run.py workflow_hub_ungated      (no network, spawns nothing)

The bug: for an ungated step (a workflow run from chat, or a Kanban `wf:` job at `full`, i.e.
tools is None) `_workflow_agent_helpers._mk` built the Claude engine with only `naota_vault`
set. In-process plugins still worked, but none of the MCPs registered in Naota did, so the agent
reported a missing tool and the Kanban job failed its acceptance check. The Codex branch of the
same helper already attached the hub (_apply_codex_hub), as did route `auto` at `full`.

Pinned here:
  1. Kanban `wf:` at full: the Claude step's engine uses the hub config for `full`
  2. a run started from chat (no mode): the hub at `full`, since it is the owner's own run
  3. the gated run (tools is not None) is unchanged: empty MCP file, strict
  4. an unrecognised level falls back to the strictest one
"""

import os
import tempfile

from _paths import ROOT, SERVER  # noqa: E402,F401

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-wf-hub-'))

import main  # noqa: E402

failures = []


def check(name, condition, extra=None):
    detail = '' if condition or extra is None else f'  [{extra}]'
    print(('ok   ' if condition else 'FAIL ') + name + detail)
    if not condition:
        failures.append(name)


def build_claude_step(tools, *mode):
    """Build the engine one workflow step would get, always a pinned Claude Sonnet agent."""
    make_engine = main._workflow_agent_helpers('brain', tools, *mode)[0]
    return make_engine('prompt', 'sonnet', 'anthropic-cli')


def mcp_config(engine):
    return getattr(engine, 'mcp_config', None)


def hub_mode(engine):
    return getattr(engine, 'naota_mode', None)


originals = {
    (main, '_hub_enabled'): main._hub_enabled,
    (main, '_empty_mcp_file'): main._empty_mcp_file,
    (main.mcp_hub, 'claude_config_path'): main.mcp_hub.claude_config_path,
}
try:
    main._hub_enabled = lambda: True
    main.mcp_hub.claude_config_path = lambda mode, vault_root=None: f'/hub/claude-{mode}.json'
    main._empty_mcp_file = lambda: '/tmp/empty-mcp.json'

    # 1. A Kanban wf: job at full.
    engine = build_claude_step(None, 'full')
    check(
        '1. Kanban wf: at full: the Claude step is on the hub',
        mcp_config(engine) == '/hub/claude-full.json',
        mcp_config(engine),
    )
    check("1. the hub level matches the job's level", hub_mode(engine) == 'full', hub_mode(engine))
    check(
        '1. the brain is still set for in-process plugins',
        bool(getattr(engine, 'naota_vault', None)),
    )
    check(
        '1. full is not strict (account-wide connectors stay reachable)',
        not getattr(engine, 'mcp_strict', False),
    )

    # 2. A run started from chat passes no mode.
    engine = build_claude_step(None)
    check(
        '2. a run from chat is on the hub at full',
        mcp_config(engine) == '/hub/claude-full.json' and hub_mode(engine) == 'full',
        (mcp_config(engine), hub_mode(engine)),
    )

    # 3. The gated run stays exactly as it was.
    engine = build_claude_step(['Read', 'Write'], 'auto')
    check(
        '3. the gated run keeps the empty MCP file',
        mcp_config(engine) == '/tmp/empty-mcp.json',
        mcp_config(engine),
    )
    check('3. and remains strict', getattr(engine, 'mcp_strict', False) is True)

    # 4. A level nobody knows.
    engine = build_claude_step(None, 'weird')
    check(
        '4. an unknown level falls back to suggest',
        mcp_config(engine) == '/hub/claude-suggest.json',
        mcp_config(engine),
    )
finally:
    for (owner, name), value in originals.items():
        setattr(owner, name, value)

main_source = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
check(
    'the ungated branch attaches the hub',
    '_apply_mcp(claude, mode=ungated_mode, brain=vault_root)' in main_source,
)

if failures:
    raise SystemExit(f'{len(failures)} check(s) failed: {failures}')
print('all ok')
