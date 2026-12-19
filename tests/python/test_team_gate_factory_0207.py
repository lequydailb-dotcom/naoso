"""What the real factory `main._team_engine_for` builds for a Work step when the team is GATED.

    python tests/python/test_team_gate_factory_0207.py

Only `team_engine.build` and `build_tools` are replaced (by stub engines); the stores are real
SQLite files in a temp folder and no model runs. For each provider the checks look at the hub
level, the native level, the turn key, Claude's PreToolUse hook, and whether a provider that
cannot stop its own tools before they run is turned away.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-gate-f-')
TEMP = Path(tempfile.mkdtemp(prefix='naota-team-gate-fw-'))
# The real Codex config reader stays, pointed at a home owned by this test so the host's own MCP
# servers never leak in.
CODEX_CONFIG_HOME = TEMP / 'codex-home'
CODEX_CONFIG_HOME.mkdir()

import main  # noqa: E402
import aux_engine  # noqa: E402
import sessions  # noqa: E402
import task_store  # noqa: E402
import team_engine  # noqa: E402
import team_gate  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402
import turn_context  # noqa: E402
from claude_sdk_engine import ClaudeSDK  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{detail}")
    if not cond:
        failures.append(name)


def run_sync(coro):
    return asyncio.run(coro)


AGENT_INFO = {
    'agent-one': {
        'slug': 'one',
        'name': 'One',
        'system': 'You are One.',
        'model': '',
        'model_provider': '',
    },
    'agent-two': {
        'slug': 'two',
        'name': 'Two',
        'system': 'You are Two.',
        'model': '',
        'model_provider': '',
    },
}


def agent_identity(root, key):
    return AGENT_INFO.get(key)


TURNS_SEEN = []


class StubEngine:
    """Answers at once and remembers which turn context it ran under."""

    def __init__(self):
        self.extra_config = []
        self.hub_turn = False

    def is_available(self):
        return True

    async def query(self, prompt):
        TURNS_SEEN.append(turn_context.current())
        yield {'type': 'final', 'content': 'Đã làm xong phần trong phạm vi.'}


world_counter = [0]


def build_world(label, work_mode=None):
    """A brain folder with both agent files and a team that uses the real engine factory."""
    world_counter[0] += 1
    folder = TEMP / f'{world_counter[0]:02d}-{label}'
    agents_dir = folder / 'agents'
    agents_dir.mkdir(parents=True)
    for info in AGENT_INFO.values():
        card = f"---\nname: {info['name']}\nrole: Helper\n---\n"
        (agents_dir / f"{info['slug']}.md").write_text(card, encoding='utf-8', newline='\n')
    chats = sessions.SessionStore(db_path=folder / 'chat.db')
    tasks = task_store.TaskStore(folder / 'kanban.sqlite3')
    teams = team_store.TeamStore(folder / 'team.sqlite3')
    team_id = team_store.new_team_id()
    session_id = chats.create_session(brain=str(folder), channel=f'team:{team_id}')
    teams.create_team(str(folder), label, '', session_id, team_id=team_id)
    for agent_key in AGENT_INFO:
        teams.add_member(team_id, agent_key, AGENT_INFO[agent_key]['slug'])
    teams.set_leader(team_id, 'agent-one')
    if work_mode:
        teams.set_work_mode(team_id, work_mode)
    runner = TR.TeamRunner(
        teams=teams,
        tasks=tasks,
        sessions=chats,
        engine_for=main._team_engine_for,
        agent_info=agent_identity,
    )
    return runner, teams, tasks, teams.get(team_id)


def run_one_job(label, provider, work_mode=None):
    """Queue one job for agent-two and dispatch it; return (builds, task, teams, team)."""
    builds = []
    TURNS_SEEN.clear()

    def fake_build_tools(spec, base, tag, settings=None, mode='full', codex_profile=None):
        engine = StubEngine()
        builds.append({'base': base, 'mode': mode, 'spec': spec, 'eng': engine})
        return engine

    runner, teams, tasks, team = build_world(label, work_mode)
    spec = {'provider': provider, 'model': 'm', 'source': 'agent', 'note': ''}
    with (
        patch.object(main, '_team_agent_info', side_effect=agent_identity),
        patch.object(main.claude_cli, '_codex_home', return_value=CODEX_CONFIG_HOME),
        patch.object(team_engine, 'choose_spec', return_value=spec),
        patch.multiple(
            team_engine, build=lambda *args, **options: StubEngine(), build_tools=fake_build_tools
        ),
    ):
        job_id = runner.submit(
            team['team_id'],
            'Làm phần việc',
            mentions=['agent-two'],
            as_job=True,
            client_msg_id=label,
        )['task_id']
        run_sync(runner.dispatch_once())
    return builds, tasks.get_task(job_id), teams, team


# Claude in a gated team, which is the default.
builds, task, teams, team = run_one_job('claude', 'anthropic-cli')
base_cfg = builds[0]['base'] if builds else None
check(
    'claude gated: the hub level is `gated`',
    base_cfg is not None
    and base_cfg.naota_mode == team_gate.HUB_MODE
    and '.mcp_hub_gated' in str(base_cfg.mcp_config or '.mcp_hub_gated'),
    getattr(base_cfg, 'naota_mode', None),
)
check(
    'claude gated: the engine carries the gate id for its PreToolUse hook',
    base_cfg is not None and base_cfg.team_gate,
)
check(
    'claude gated: the gate knows the brain as a writable root',
    base_cfg is not None
    and TURNS_SEEN
    and TURNS_SEEN[0]
    and TURNS_SEEN[0]['team_gate'] == base_cfg.team_gate,
)
check(
    'claude gated: the step ran inside a bound team turn and finished',
    task['status'] == 'done' and TURNS_SEEN[0]['kenh'] == 'team',
    (task['status'], TURNS_SEEN),
)
check(
    'claude gated: the gate closed with the turn',
    team_gate.get(base_cfg.team_gate if base_cfg else '') is None,
)
sdk_hooks = None
try:
    claude_sdk = ClaudeSDK(system_prompt='x', cwd=str(TEMP), tag='team-x-y')
    claude_sdk.team_gate = 'tg_test'
    sdk_hooks = claude_sdk._options().hooks or {}
except Exception as err:  # noqa: BLE001
    sdk_hooks = {'error': repr(err)}
check(
    'claude: a gated engine registers a PreToolUse hook (bypassPermissions does not skip hooks)',
    'PreToolUse' in (sdk_hooks or {}),
    sdk_hooks,
)
hook_answer = run_sync(
    claude_sdk._team_gate_hook(
        {'tool_name': 'Bash', 'tool_input': {'command': 'rm -rf x'}}, 'id', None
    )
)
check(
    'claude: the hook denies an outside action with no live gate (fail closed)',
    hook_answer.get('hookSpecificOutput', {}).get('permissionDecision') == 'deny',
    hook_answer,
)

# Codex in a gated team: its native tools stay in its own sandbox at auto, hub tools go through
# the gated level with the turn key.
with (
    patch.object(main.claude_cli, 'codex_sandbox_cho_mode', return_value='workspace-write'),
    patch.object(main.openai_oauth, 'write_codex_auth', return_value=None),
):
    builds, task, teams, team = run_one_job('codex', aux_engine.CODEX)
engine = builds[0]['eng'] if builds else None
check(
    'codex gated: built at auto (own sandbox, no network)',
    builds and builds[0]['mode'] == 'auto',
    builds and builds[0]['mode'],
)
check(
    'codex gated: hub level overridden to gated and the turn key on',
    engine is not None
    and engine.hub_turn
    and any(str(item).endswith('"gated"') for item in engine.extra_config),
    getattr(engine, 'extra_config', None),
)
check(
    'codex gated: ChatGPT apps off and no shell network',
    engine is not None
    and any(str(item).endswith('=false') and 'apps' in str(item) for item in engine.extra_config)
    and 'sandbox_workspace_write.network_access=false' in engine.extra_config,
    getattr(engine, 'extra_config', None),
)
codex_base = builds[0]['base'] if builds else None
check(
    "codex gated: works in the team's own folder, not at the brain root",
    codex_base is not None and Path(codex_base.cwd).parent.name == 'teams',
    getattr(codex_base, 'cwd', None),
)
with patch.object(main.claude_cli, 'codex_sandbox_cho_mode', return_value=None):
    builds, task, teams, team = run_one_job('codex-nosandbox', aux_engine.CODEX)
check(
    'codex gated without its sandbox: refused before the engine, with the reason',
    not builds and task['status'] == 'team_blocked' and 'sandbox' in (task['block_reason'] or ''),
    task['block_reason'],
)
# That is what a stock Docker install hits. The advice must fit within the runner's 300-character
# cut, and must not send the owner back to Codex or to full mode.
reason = task['block_reason'] or ''
check(
    'codex gated without its sandbox: recovery kept, points to Claude Code, not Codex or full mode',
    'Thử lại' in reason
    and 'Claude Code' in reason
    and 'sang Codex' not in reason
    and 'ChatGPT' not in reason
    and 'Nhóm tự làm hành động ra ngoài' not in reason,
    reason,
)

# API engines run every tool through the in-process hub at the gated level.
with patch.object(aux_engine, 'availability', return_value=(True, '')):
    builds, task, teams, team = run_one_job('api', 'openrouter')
check(
    'api gated: built at the gated hub level',
    builds and builds[0]['mode'] == team_gate.HUB_MODE,
    builds and builds[0]['mode'],
)

# Grok shares one config file across processes, so a gated step is refused outright.
builds, task, teams, team = run_one_job('grok', aux_engine.GROK_CLI)
check(
    'grok gated: refused before the engine (shared config file), with the reason',
    not builds and task['status'] == 'team_blocked' and 'Grok' in (task['block_reason'] or ''),
    task['block_reason'],
)
# From a field report (`node_repl`): MCP servers the user set up for Codex no longer block the
# step; they are turned off for this single process, like a restricted workflow step does.
with (
    patch.object(main, '_codex_user_mcp_servers', return_value=['github', 'node_repl']),
    patch.object(main.claude_cli, 'codex_sandbox_cho_mode', return_value='workspace-write'),
    patch.object(main.openai_oauth, 'write_codex_auth', return_value=None),
):
    builds, task, teams, team = run_one_job('codex-extra', aux_engine.CODEX)
engine = builds[0]['eng'] if builds else None
check(
    "codex gated with the user's own MCP servers: runs, each server off for this process only",
    engine is not None
    and 'mcp_servers.github.enabled=false' in engine.extra_config
    and 'mcp_servers.node_repl.enabled=false' in engine.extra_config
    and task['status'] != 'team_blocked',
    (task['status'], task['block_reason'], getattr(engine, 'extra_config', None)),
)
# A server name that -c cannot switch off, or one under Naota's own profile, is still refused by name.
with (
    patch.object(main, '_codex_user_mcp_servers', return_value=['my.server']),
    patch.object(main.claude_cli, 'codex_sandbox_cho_mode', return_value='workspace-write'),
):
    builds, task, teams, team = run_one_job('codex-extra-bad', aux_engine.CODEX)
check(
    'codex gated with a server name -c cannot switch off: refused, named',
    not builds and 'my.server' in (task['block_reason'] or ''),
    task['block_reason'],
)
with (
    patch.object(main, '_codex_profile_mcp_servers', return_value=['prof_srv']),
    patch.object(main.claude_cli, 'codex_sandbox_cho_mode', return_value='workspace-write'),
):
    builds, task, teams, team = run_one_job('codex-extra-prof', aux_engine.CODEX)
check(
    "codex gated with a server under Naota's own Codex profile: refused, named",
    not builds and 'prof_srv' in (task['block_reason'] or ''),
    task['block_reason'],
)

# Antigravity has no way to stop its tools beforehand: nothing is built and the job says why.
builds, task, teams, team = run_one_job('agy', aux_engine.ANTIGRAVITY)
check(
    'antigravity gated: refused before the engine, job stopped with the reason',
    not builds
    and task['status'] == 'team_blocked'
    and 'Antigravity' in (task['block_reason'] or '')
    and 'Claude Code' in (task['block_reason'] or '')
    and 'Thử lại' in (task['block_reason'] or ''),
    task['block_reason'],
)

# Full mode, chosen by the owner, runs at the private-chat level with no gate.
builds, task, teams, team = run_one_job('full', 'anthropic-cli', work_mode='full')
base_cfg = builds[0]['base'] if builds else None
full_turn = (TURNS_SEEN[0] or {}) if len(TURNS_SEEN) == 1 else {}
full_execution = full_turn.get('execution') or {}
stored_turn = teams.turn(full_execution.get('turn_id') or '') or {}
stored_step = next(
    (s for s in teams.steps(task['id']) if s['step_id'] == full_execution.get('step_id')), {}
)
check(
    'full: Claude at full with a bound team turn and no tool gate',
    base_cfg is not None
    and base_cfg.naota_mode == 'full'
    and not base_cfg.team_gate
    and full_turn.get('kenh') == 'team'
    and not full_turn.get('team_gate'),
    (getattr(base_cfg, 'naota_mode', None), TURNS_SEEN),
)
check(
    'full: usage context carries the actual host execution identifiers',
    stored_turn
    and stored_step
    and full_execution.get('team_id') == stored_turn['team_id'] == team['team_id']
    and full_execution.get('task_id') == stored_turn['task_id'] == task['id']
    and full_execution.get('step_id') == stored_turn['step_id'] == stored_step['step_id']
    and full_execution.get('role') == stored_turn['role'] == 'work'
    and full_execution.get('purpose') == 'work'
    and full_execution.get('job_revision') == stored_step['job_revision'] == task['team_rev']
    and full_execution.get('attempt') == task['attempts']
    and full_execution.get('execution_id'),
    full_execution,
)
check('full: execution context is released after the turn', turn_context.current() is None)
builds, task, teams, team = run_one_job('agy-full', aux_engine.ANTIGRAVITY, work_mode='full')
check('full: Antigravity runs (the owner chose full)', builds and builds[0]['mode'] == 'full')

print()
if failures:
    print(f'FAILED {len(failures)}: {failures}')
    raise SystemExit(1)
print('ALL OK')
