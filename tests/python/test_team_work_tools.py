"""In a team job, Work and Help steps use the member's own toolkit; chat replies remain text only.

    python tests/run.py team_work_tools

Requirement: a team needs the full set of permissions to get work done. The test goes through the
REAL factory `main._team_engine_for` (only `team_engine.build` and `build_tools` are swapped for
fake engines) and real SQLite stores in a temp folder. No model is ever called.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-tools-')
TEMP = Path(tempfile.mkdtemp(prefix='naota-team-tools-w-'))

import main  # noqa: E402
import aux_engine  # noqa: E402
import sessions  # noqa: E402
import task_store  # noqa: E402
import team_engine  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402

failed = []


def check(label, passed, info=''):
    tail = f'  {str(info)[:400]}' if info and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failed.append(label)


def member(slug, name):
    return {
        'slug': slug,
        'name': name,
        'system': f'You are {name}.',
        'model': '',
        'model_provider': '',
    }


INFO = {'agent-one': member('one', 'One'), 'agent-two': member('two', 'Two')}


def ident(root, key):
    return INFO.get(key)


class Engine:
    def __init__(self, events):
        self.events = events
        self.prompts = []

    def is_available(self):
        return True

    async def query(self, prompt):
        self.prompts.append(prompt)
        for event in self.events:
            yield event


made = 0


def world(label, engine_for=None, work_mode='full'):
    """work_mode 'full': these cases check the private-chat permission level, which the owner picks
    (`teams.work_mode`); test_team_gate_factory_0207.py covers the gated default."""
    global made
    made += 1
    folder = TEMP / f'{made:02d}-{label}'
    agents = folder / 'agents'
    agents.mkdir(parents=True)
    for info in INFO.values():
        card = f'---\nname: {info["name"]}\nrole: Helper\n---\n'
        (agents / f'{info["slug"]}.md').write_text(card, encoding='utf-8', newline='\n')
    chats = sessions.SessionStore(db_path=folder / 'chat.db')
    tasks = task_store.TaskStore(folder / 'kanban.sqlite3')
    teams = team_store.TeamStore(folder / 'team.sqlite3')
    team_id = add_team(teams, chats, folder, label)
    if work_mode:
        teams.set_work_mode(team_id, work_mode)
    runner = TR.TeamRunner(
        teams=teams,
        tasks=tasks,
        sessions=chats,
        engine_for=engine_for or main._team_engine_for,
        agent_info=ident,
    )
    return runner, teams, tasks, chats, teams.get(team_id), folder


def add_team(teams, chats, folder, label):
    team_id = team_store.new_team_id()
    chat_id = chats.create_session(brain=str(folder), channel=f'team:{team_id}')
    teams.create_team(str(folder), label, '', chat_id, team_id=team_id)
    for key, info in INFO.items():
        teams.add_member(team_id, key, info['slug'])
    teams.set_leader(team_id, 'agent-one')
    return team_id


TOOL_RUN = [
    {'type': 'tool_call', 'name': 'Write', 'input': {'file_path': 'web/index.html'}},
    {'type': 'tool_result', 'content': 'ok'},
    {'type': 'usage', 'input_tokens': 9, 'output_tokens': 4},
    {'type': 'final', 'content': 'Đã ghi web/index.html và deploy, link: https://x.pages.dev'},
]

# === the real factory: Work steps are made by build_tools with the member's toolkit
text_builds, tool_builds = [], []


def fake_build(spec, base, tag, settings=None):
    text_builds.append(base)
    return Engine(TOOL_RUN)


def fake_build_tools(spec, base, tag, settings=None, mode='full', codex_profile=None):
    tool_builds.append({'base': base, 'mode': mode, 'spec': spec, 'codex_profile': codex_profile})
    return Engine(TOOL_RUN)


def fake_engines(*more, with_tools=True):
    """Swap the engine builders (build_tools too unless told otherwise) and clear the records."""
    text_builds.clear()
    tool_builds.clear()
    stack = contextlib.ExitStack()
    stack.enter_context(patch.object(main, '_team_agent_info', side_effect=ident))
    for extra in more:
        stack.enter_context(extra)
    if with_tools:
        stack.enter_context(
            patch.multiple(team_engine, build=fake_build, build_tools=fake_build_tools)
        )
    else:
        stack.enter_context(patch.object(team_engine, 'build', fake_build))
    return stack


def brain_of(team):
    return Path(main._brain_root(team['brain_id'])).resolve()


def one_job(runner, team, text, msg_id):
    job = runner.submit(
        team['team_id'], text, mentions=['agent-two'], as_job=True, client_msg_id=msg_id
    )
    asyncio.run(runner.dispatch_once())
    return job['task_id']


runner, teams, tasks, chats, team, folder = world('work')
with fake_engines():
    job = one_job(runner, team, 'Làm trang bán hàng rồi deploy', 'w1')
task = tasks.get_task(job)
check(
    'a Work step that uses tools and ends with a final closes the job',
    task['status'] == 'done' and 'pages.dev' in (task['result'] or ''),
    task,
)
check(
    'the Work step came from build_tools, never the text-only build',
    len(tool_builds) >= 1 and text_builds == [],
    (len(tool_builds), len(text_builds)),
)
base = tool_builds[0]['base'] if tool_builds else None
check(
    'the tool engine works in the brain (no pinned folder), just like a private chat',
    base is not None and Path(base.cwd).resolve() == brain_of(team),
    getattr(base, 'cwd', None),
)
check(
    'the tool engine has the hub at the private-chat level (full) and knows its brain',
    base is not None
    and base.naota_mode == 'full'
    and tool_builds[0]['mode'] == 'full'
    and Path(base.naota_vault).resolve() == brain_of(team)
    and not getattr(base, 'allowed_tools', None),
    (getattr(base, 'naota_mode', None), getattr(base, 'allowed_tools', None)),
)
check(
    'the tool engine is not the empty team sandbox',
    base is not None and 'team_cwd' not in str(base.cwd),
)
check(
    'tool turns on Codex receive the Naota MCP profile',
    tool_builds and tool_builds[0]['codex_profile'] is main._write_codex_profile,
)
prompt = (base.system_prompt or '') if base is not None else ''
check(
    'the Work prompt has the tool note and not the text-only note',
    base is not None and TR.WORK_TOOLS_NOTE in prompt and TR.TEXT_ONLY_NOTE not in prompt,
)
turns = teams.turns(team['team_id'])
work_turns = [(x['role'], x['status'], x['tokens_in']) for x in turns if x['role'] == 'work']
check(
    'the Work turn is closed as ok with its token count', work_turns == [('work', 'ok', 9)], turns
)

# With a pinned working folder the Work step runs inside it.
runner, teams, tasks, chats, team, folder = world('folder')
project = folder / 'du-an'
(project / 'web').mkdir(parents=True)
pin = patch.object(main.coding_store, 'cwd_cua_phien', side_effect=lambda sid: str(project))
with fake_engines(pin):
    job = one_job(runner, team, 'Sửa trang', 'f1')
check(
    'with a pinned folder the Work step runs in it while files still belong to the brain',
    tool_builds
    and Path(tool_builds[0]['base'].cwd) == project
    and Path(tool_builds[0]['base'].naota_vault).resolve() == brain_of(team),
    [getattr(x['base'], 'cwd', None) for x in tool_builds],
)

# Chat replies remain text only: made by `build`, and a tool call breaks the turn.
runner, teams, tasks, chats, team, folder = world('reply')
with fake_engines():
    outs = asyncio.run(
        runner.run_replies(runner.submit(team['team_id'], 'Chào', client_msg_id='r1'))
    )
check('a chat reply comes from the text-only build', text_builds and tool_builds == [])
check(
    'a chat reply that calls a tool is still an error (text only)',
    [out['status'] for out in outs] == ['error'],
    outs,
)
check(
    'the chat reply engine sits in the empty sandbox, not the brain',
    text_builds and 'team_cwd' in str(text_builds[0].cwd),
    getattr(text_builds[0], 'cwd', None) if text_builds else None,
)

# Test guard: when build_tools is left real, no real engine gets built.
runner, teams, tasks, chats, team, folder = world('guard')
with fake_engines(with_tools=False):
    job = one_job(runner, team, 'Làm', 'g1')
check(
    'NAOTA_NO_REAL_TEAM_ENGINE also blocks a real tool engine (job blocked, nothing built)',
    tasks.get_task(job)['status'] == 'team_blocked',
    tasks.get_task(job),
)


# === what a tool turn promises as its outcome
def outcome_of(events):
    outcome = TR.ToolTurnOutcome()
    for event in events:
        outcome.note(event)
    return outcome


good = outcome_of(TOOL_RUN)
check(
    'ToolTurnOutcome: tool calls are fine, the final is the answer, calls get counted',
    good.result()['text'].startswith('Đã ghi') and good.tool_calls == 1,
)
BROKEN = [
    ([{'type': 'final', 'content': 'x', 'is_error': True}], 'final_error'),
    ([{'type': 'tool_call', 'name': 'Bash'}], 'no_final'),
    ([{'type': 'final', 'content': '  '}], 'empty'),
    (
        [{'type': 'final', 'content': 'ok'}, {'type': 'error', 'content': 'socket'}],
        'error_after_final',
    ),
]
for events, kind in BROKEN:
    try:
        outcome_of(events).result()
        raised = None
    except TR.EngineOutcomeError as ex:
        raised = ex.kind
    check(f'ToolTurnOutcome keeps the error rules: {kind}', raised == kind, raised)

# === team_engine: which providers do tool turns, and how they are built
main_spec = {'provider': 'anthropic-cli', 'model': ''}


def choose(**kw):
    return team_engine.choose_spec(
        'grok-4', 'grok-cli', main_spec, lambda m, p: p, lambda s: (True, ''), **kw
    )


picked = choose(tools=True)
check(
    'choose_spec(tools=True) leaves a Grok Build member on Grok Build',
    picked['provider'] == 'grok-cli' and picked['source'] == 'agent',
    picked,
)
picked = choose()
check(
    'choose_spec without tools still moves Grok Build to the main model (text-only contract)',
    picked['source'] == 'main',
    picked,
)


class Base:
    def __init__(self):
        self.cwd = self.naota_vault = str(TEMP)
        self.tag, self.system_prompt = 't', 'SYS'
        self.naota_mode, self.model = 'full', None


ready = patch.object(aux_engine, 'availability', return_value=(True, ''))
claude_base = Base()
check(
    "build_tools on Claude: hands back the caller's engine with the member's model",
    team_engine.build_tools({'provider': 'anthropic-cli', 'model': 'claude-x'}, claude_base, 't')
    is claude_base
    and claude_base.model == 'claude-x',
)
with ready:
    built = team_engine.build_tools(
        {'provider': 'openrouter', 'model': 'm'}, Base(), 't', mode='full'
    )
check(
    'build_tools on an API: a tool-calling API engine on the brain at the full level',
    isinstance(built, aux_engine._ApiAuxEngine)
    and not getattr(built, 'no_tools', False)
    and built.naota_mode == 'full'
    and built.vault_root == str(TEMP),
    vars(built),
)
codex_spy = patch.object(
    aux_engine, '_build_codex', side_effect=lambda sp, base, mode, tag, prof: ('codex', mode, prof)
)
with ready, codex_spy:
    built = team_engine.build_tools(
        {'provider': 'openai-oauth', 'model': 'gpt'},
        Base(),
        't',
        mode='full',
        codex_profile=main._write_codex_profile,
    )
check(
    'build_tools on Codex: the background Codex builder, given the hub profile and the level',
    built == ('codex', 'full', main._write_codex_profile),
    built,
)
with patch.object(aux_engine, 'availability', return_value=(False, 'chưa đăng nhập')):
    try:
        team_engine.build_tools({'provider': 'openai-oauth', 'model': 'gpt'}, Base(), 't')
        reason = None
    except team_engine.TeamEngineUnavailable as ex:
        reason = ex.reason
check(
    'build_tools: a provider that is not ready explains why (no quiet fallback)',
    reason == 'chưa đăng nhập',
    reason,
)


# === runner: tool turns of one team wait for each other
class Overlap:
    def __init__(self):
        self.live = self.peak = 0
        self.roles = []

    def engine_for(self, team, key, role):
        async def turn(req):
            self.roles.append((role, bool(req.get('tool_turn'))))
            self.live += 1
            self.peak = max(self.peak, self.live)
            await asyncio.sleep(0.15)
            self.live -= 1
            return {'text': f'{key} xong'}

        return 'fake', 'fake', turn


def two_jobs(label, slots=None, own_folders=False):
    """Two teams in the SAME brain with one job each; the pool runs them next to each other (each
    team already runs one job at a time)."""
    watch = Overlap()
    runner, teams, tasks, chats, team, folder = world(label, engine_for=watch.engine_for)
    second = add_team(teams, chats, folder, label + '-2')
    # Distinct members, because a member already runs one turn at a time (its busy lock); the lock
    # under test here is the one on the brain.
    for i, (team_id, who) in enumerate([(team['team_id'], 'agent-two'), (second, 'agent-one')]):
        runner.submit(
            team_id, f'Việc {i}', mentions=[who], as_job=True, client_msg_id=f'{label}{i}'
        )
    if slots is not None:
        runner.tool_slots = slots
    if own_folders:
        # every team has pinned a working folder of its own
        runner.work_dir = lambda t: '/work/' + t['team_id']

    async def drain():
        await runner.dispatch_once()
        await runner.wait_jobs()

    asyncio.run(drain())
    return watch


# One tool slot per working folder (the pinned one, else the brain), TOOL_SLOTS wide.
default = two_jobs('slots-default')
single = two_jobs('slots-one', slots=1)
separate = two_jobs('slots-one-own-folders', slots=1, own_folders=True)
check(
    'by default, Work steps of two teams in one brain run at the same time',
    default.peak == 2,
    (default.peak, default.roles),
)
check(
    'with one slot (NAOTA_TEAM_TOOL_SLOTS=1), Work steps in one folder run one after another',
    single.peak == 1 and len(single.roles) >= 2,
    (single.peak, single.roles),
)
check(
    'with one slot but a pinned folder per team, they still run at the same time',
    separate.peak == 2,
    (separate.peak, separate.roles),
)
tool_turns = [tool_turn for role, tool_turn in single.roles if role in TR.TOOL_ROLES]
check('both Work steps were tool turns', all(tool_turns) and len(tool_turns) >= 2, single.roles)

# === wording
check('TOOL_ROLES is exactly Work and Help', TR.TOOL_ROLES == ('work', 'help'))
check(
    'the tool note has the member do the work, not send the owner to a private chat',
    'TỰ LÀM' in TR.WORK_TOOLS_NOTE and 'chat riêng' in TR.WORK_TOOLS_NOTE,
)
check(
    'the text-only note steers the member to a job rather than a private chat',
    'giao thành việc' in TR.TEXT_ONLY_NOTE
    and 'Đừng bảo chủ nhóm chuyển sang chat riêng' in TR.TEXT_ONLY_NOTE,
)
LONG_DASHES = (chr(0x2014), chr(0x2013))
for name in ('team_runner.py', 'team_engine.py', 'team_docs.py'):
    source = (ROOT / 'server' / name).read_text(encoding='utf-8')
    check(f'{name} has no long dash', not any(dash in source for dash in LONG_DASHES))

print()
print(('FAIL - ' + str(len(failed)) + ' check(s)') if failed else 'PASS - test_team_work_tools')
raise SystemExit(1 if failed else 0)
