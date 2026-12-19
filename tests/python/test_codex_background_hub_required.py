"""A Codex job that runs on a schedule must either reach the Naota hub or fail loudly.

What went wrong: on one VPS, two read-only reminders on a timer ran twelve times and four of
those runs saw no `mcp__naota__*` tool at all. Codex 0.161.0 gives an optional MCP server one
second of grace (`mcp_optional_startup_grace_ms`) and then leaves it out of the turn; after its
60 s discovery cache runs out the hub needs about two seconds to answer `tools/list`. The model
fell back to the ChatGPT apps (`mcp__codex_apps__*`) or gave up, and the reminder was still
stored as a success.

What this file pins down, for the timed lanes only (reminder, loop, Kanban dispatch):
  * the hub entry gets `required=true`, so Codex waits up to `startup_timeout_sec` and
    `codex exec` stops with an initialization error when the hub never comes up;
  * `features.apps=false` removes `codex_apps`, the detour around the hub;
  * the background engine chain gives up on that error rather than passing the prompt to the
    next engine, which would hit the same dead hub and work without tools;
  * claude_cli.codex_error_text moves the reason to the front, because Codex prints long rmcp
    log lines first while the chat card shows 300 characters and reminders.json keeps 400.
Chat turns never use `_build_codex`. Workflow agents without limits are created in
main._workflow_agent_helpers; limited workflow steps go through workflow_codex, which has its
own required, scoped hub. Each `_build_codex` lane also sends the job's own level through
`mcp_hub.dat_codex_mode`, so the header checks below expect that level.

    python tests/run.py codex_background_hub_required      (offline, never starts codex)
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import re
import sys
import tempfile
import time
import tomllib
from pathlib import Path

# Overwrite rather than setdefault: in the production container these variables name real
# data, and this file writes a Codex profile under HOME plus a reminders.json in the brain.
SANDBOX = Path(tempfile.mkdtemp(prefix='naota-codex-bg-hub-'))
os.environ['NAOTA_STATE_DIR'] = str(SANDBOX / 'state')
os.environ['NAOTA_SESSIONS_DB'] = str(SANDBOX / 'conversations.db')
os.environ['BRAINS_DIR'] = str(SANDBOX / 'brains')
os.environ['HOME'] = str(SANDBOX / 'home')
for leftover in ('NAOTA_CODEX_SANDBOX', 'CODEX_HOME'):
    os.environ.pop(leftover, None)
for folder in ('state', 'home', 'brains/Brain Default/Naota'):
    (SANDBOX / folder).mkdir(parents=True, exist_ok=True)

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

import aux_engine  # noqa: E402
import claude_cli  # noqa: E402
import config as cfgmod  # noqa: E402
import mcp_hub  # noqa: E402
import reminders  # noqa: E402

# There is no codex binary in CI; the command line is only built, never run.
claude_cli.find_codex_cli = lambda: 'codex'

failures = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(f'{"ok   " if passed else "FAIL "}{label}{note}')
    if not passed:
        failures.append(label)


# getattr with a fallback keeps this file runnable on a tree that lacks the fix, where it
# reports RED instead of crashing on import.
REQUIRED_KEY = getattr(mcp_hub, 'CODEX_REQUIRED_KEY', 'mcp_servers.naota.required')
APPS_KEY = getattr(mcp_hub, 'CODEX_APPS_KEY', 'features.apps')
REQUIRED_FAIL = getattr(
    claude_cli, 'CODEX_REQUIRED_FAIL', 'required MCP servers failed to initialize'
)
make_hub_required = getattr(mcp_hub, 'dat_codex_hub_bat_buoc', None)
turn_apps_off = getattr(mcp_hub, 'dat_codex_tat_app', None)

BRAIN = SANDBOX / 'brains' / 'Brain Default'
REMINDERS_FILE = BRAIN / 'Naota' / 'reminders.json'
CODEX_SPEC = {'provider': aux_engine.CODEX, 'model': 'gpt-5.5'}
LEVELS = ('suggest', 'auto', 'full')
TIMED_TAGS = (
    'reminder',
    'loop',
    'dispatch:t_7a1c:run',
    'reminder-main',
    'dispatch:t_7a1c:run-main',
)
OTHER_TAGS = (
    'workflow',
    'workflow-main',
    'ingest',
    'reply-policy',
    'reply-policy-review',
    'learn-gate',
    'aux',
    'chat',
)


def set_dotted(table, dotted_key, value):
    *parents, leaf = dotted_key.strip().split('.')
    for part in parents:
        if not isinstance(table.get(part), dict):
            table[part] = {}
        table = table[part]
    table[leaf] = value


def toml_value(raw):
    try:
        return tomllib.loads(f'v = {raw}')['v']
    except tomllib.TOMLDecodeError:
        return raw


def effective_config(argv):
    """Rebuild what Codex will see: the `-p` profile first, then each `-c` before `exec`."""
    config = {}
    if '-p' in argv:
        profile = argv[argv.index('-p') + 1]
        path = Path.home() / '.codex' / f'{profile}.config.toml'
        config = tomllib.loads(path.read_text(encoding='utf-8'))
    end = argv.index('exec')
    for flag, override in zip(argv[: end - 1], argv[1:end]):
        if flag == '-c':
            key, raw = override.split('=', 1)
            set_dotted(config, key, toml_value(raw))
    return config


def hub_of(config):
    return (config.get('mcp_servers') or {}).get('naota') or {}


def hub_mode(config):
    return (hub_of(config).get('http_headers') or {}).get('X-Naota-Mode')


def apps_flag(config):
    return config.get('features') or {}


def occurrences(argv, key):
    return len([arg for arg in argv if str(arg).startswith(f'{key}=')])


def shared_profile():
    """Mirror of main._write_codex_profile with the hub on: a single shared file at full."""
    return mcp_hub.codex_profile('full')


def set_hub(enabled):
    cfgmod.SETTINGS_PATH.write_text(json.dumps({'mcp': {'hub': bool(enabled)}}), encoding='utf-8')


class LaneEngine:
    """The Claude engine a background lane creates, which the router then replaces with Codex."""

    def __init__(self, mode=None, tag='reminder'):
        self.cwd = str(BRAIN)
        self.naota_vault = str(BRAIN)
        self.tag = tag
        self.naota_mode = mode
        self.system_prompt = None
        self.model = None

    def is_available(self):
        return True


def build_codex(tag, level='suggest', profile=shared_profile):
    return aux_engine._build_codex(CODEX_SPEC, LaneEngine(tag=tag), level, tag, profile)


def codex_argv(tag, level='suggest', profile=shared_profile):
    return build_codex(tag, level, profile)._build_args()


def check_overrides_replace():
    check(
        'both helpers (dat_codex_hub_bat_buoc, dat_codex_tat_app) are defined',
        make_hub_required is not None and turn_apps_off is not None,
    )
    level_override = mcp_hub.dat_codex_mode([], 'auto')[0]
    overrides = [
        'model_reasoning_effort=high',
        f'{REQUIRED_KEY}=false',
        f'{APPS_KEY}=true',
        level_override,
    ]
    if make_hub_required and turn_apps_off:
        for _round in range(3):
            make_hub_required(overrides)
            turn_apps_off(overrides)
    required = [item for item in overrides if item.startswith(f'{REQUIRED_KEY}=')]
    apps = [item for item in overrides if item.startswith(f'{APPS_KEY}=')]
    check(
        'after three rounds a single required=true remains',
        required == [f'{REQUIRED_KEY}=true'],
        overrides,
    )
    check(
        'after three rounds a single apps=false remains', apps == [f'{APPS_KEY}=false'], overrides
    )
    check(
        'unrelated overrides survive (reasoning effort, level header)',
        'model_reasoning_effort=high' in overrides and level_override in overrides,
        overrides,
    )


def check_timed_lanes():
    for tag in TIMED_TAGS:
        for level in LEVELS:
            argv = codex_argv(tag, level)
            config = effective_config(argv)
            hub = hub_of(config)
            headers = hub.get('http_headers') or {}
            check(
                f'{tag}/{level}: the hub entry is required',
                hub.get('required') is True,
                sorted(hub),
            )
            check(
                f'{tag}/{level}: the required hub may take 45 s, not the profile 20 s (#1306)',
                hub.get('startup_timeout_sec') == 45,
            )
            check(f'{tag}/{level}: ChatGPT apps are off', apps_flag(config).get('apps') is False)
            check(
                f'{tag}/{level}: X-Naota-Mode carries the job level {level}',
                headers.get('X-Naota-Mode') == level,
            )
            check(
                f'{tag}/{level}: the bearer token still comes from the profile',
                str(headers.get('Authorization', '')).startswith('Bearer '),
            )
            check(
                f'{tag}/{level}: required and apps each appear once in argv',
                occurrences(argv, REQUIRED_KEY) == 1 and occurrences(argv, APPS_KEY) == 1,
            )


def check_other_lanes():
    for tag in OTHER_TAGS:
        config = effective_config(codex_argv(tag))
        check(f'{tag}: the hub is not required', 'required' not in hub_of(config))
        check(f'{tag}: the apps feature is left alone', 'apps' not in apps_flag(config))
        check(f'{tag}: X-Naota-Mode is the job level (suggest)', hub_mode(config) == 'suggest')


def check_shared_profile_untouched():
    profile_file = Path.home() / '.codex' / f'{mcp_hub.codex_profile_name()}.config.toml'
    original = profile_file.read_bytes()
    build_codex('reminder')
    parsed = tomllib.loads(profile_file.read_text(encoding='utf-8'))
    check(
        'shared profile: hub entry has no required key',
        'required' not in parsed['mcp_servers']['naota'],
    )
    check('shared profile: there is no features table', 'features' not in parsed)
    check(
        'shared profile: a background job leaves the bytes as they were',
        profile_file.read_bytes() == original,
    )


def check_without_hub():
    # Without a hub entry the overrides would point at nothing and Codex refuses to start
    # ("invalid transport"), so none may be added.
    for label, writer in (('no profile writer', None), ('writer gives back nothing', lambda: None)):
        argv = codex_argv('reminder', profile=writer)
        check(f'{label}: required override absent', occurrences(argv, REQUIRED_KEY) == 0, argv)
        check(f'{label}: apps override absent', occurrences(argv, APPS_KEY) == 0, argv)
    set_hub(False)
    argv = codex_argv('reminder', profile=lambda: 'naota')
    check(
        'hub switched off in settings: neither override is added',
        occurrences(argv, REQUIRED_KEY) == 0 and occurrences(argv, APPS_KEY) == 0,
        argv,
    )
    set_hub(True)


def check_strip_tools():
    argv = aux_engine.strip_tools(build_codex('reminder'), object())._build_args()
    check(
        'strip_tools: profile dropped and mcp_servers emptied',
        '-p' not in argv and 'mcp_servers={}' in argv,
        argv,
    )
    check(
        'strip_tools: the required override goes with the hub',
        occurrences(argv, REQUIRED_KEY) == 0,
        argv,
    )


def check_router():
    for level in LEVELS:
        routed = aux_engine.swap(
            LaneEngine(mode=level),
            mode=level,
            tag='reminder',
            spec=CODEX_SPEC,
            codex_profile=shared_profile,
            settings={},
        )
        links = routed._all() if hasattr(routed, '_all') else [routed]
        codex_links = [link for link in links if isinstance(link, claude_cli.CodexCLI)]
        config = effective_config(codex_links[0]._build_args()) if codex_links else {}
        check(
            f'router at {level}: the Codex link requires the hub and has apps off',
            hub_of(config).get('required') is True and apps_flag(config).get('apps') is False,
        )
        check(
            f'router at {level}: the Codex link talks to the hub at {level}',
            hub_mode(config) == level,
        )
        # Each level gets a fallback chain with Codex in front; a link that already ran a tool
        # stops the chain on its own.
        check(
            f'router at {level}: Codex leads and a fallback follows',
            len(links) >= 2 and links[0] is codex_links[0],
            [type(link).__name__ for link in links],
        )


class ScriptedEngine:
    """Engine stub that yields a fixed list of events and counts how often it was queried."""

    def __init__(self, events, provider=None):
        self.events = events
        self.ran = 0
        self.session_id = None
        if provider:
            self.provider = provider

    def is_available(self):
        return True

    def reset_session(self):
        self.session_id = None

    def events_for_this_run(self):
        return self.events

    async def query(self, prompt):
        self.ran += 1
        for event in self.events_for_this_run():
            yield event


class HubLateOnce(ScriptedEngine):
    """Hits the required-hub error on its first query and plays `events` after that."""

    def events_for_this_run(self):
        if self.ran == 1:
            return [{'type': 'error', 'content': HUB_FAILED}]
        return self.events


def codex_engine(events):
    return ScriptedEngine(events, provider='openai-oauth')


def final(text):
    return {'type': 'final', 'content': text}


def run_chain(*engines, reset_cooldown=True):
    # A quota error rests that model for five minutes, which would reshuffle the chain of the
    # next scenario, so each scenario normally starts with nothing resting.
    if reset_cooldown:
        aux_engine._COOLDOWN.clear()
    chain = aux_engine._FallbackChain(list(engines))

    async def drain():
        return [event async for event in chain.query('lam viec')]

    return asyncio.run(drain())


def last_text(events):
    return str(events[-1].get('content', '')) if events else ''


# The retry from #1306 is tested below; a test has no reason to sit through the real 30 s.
aux_engine.HUB_RETRY_WAIT_S = 0

# Stderr captured from codex-cli 0.161.0 in the isolated preflight probe, where the hub never
# answered `initialize` within startup_timeout_sec = 20. CodexCLI.query feeds it to the same
# formatter on a non-zero exit. Note the rmcp log line that comes before the reason.
HUNG_HUB_STDERR = [
    '2026-10-09T00:20:19.720107Z ERROR rmcp::transport::worker: worker quit with fatal: Transport channel closed, '
    'when Client(HttpRequest(HttpRequest("http/request failed: error sending request for url '
    '(http://127.0.0.1:19310/hub/mcp)")))',
    '2026-10-09T00:20:19.722743Z ERROR codex_core::session: Failed to create session: required MCP servers failed '
    'to initialize: naota: timed out handshaking with MCP server after 20s',
    'Error: thread/start: thread/start failed: error creating thread: Fatal error: Failed to initialize session: '
    'required MCP servers failed to initialize: naota: timed out handshaking with MCP server after 20s (code -32603)',
]
HUB_FAILED = claude_cli.codex_error_text(1, HUNG_HUB_STDERR)
# Same probe with the hub port closed: the reason line is about 800 characters of transport noise.
CLOSED_PORT_STDERR = [
    HUNG_HUB_STDERR[0],
    '2026-10-09T00:19:58.391560Z ERROR codex_core::session: Failed to create session: required MCP servers failed to '
    'initialize: naota: handshaking with MCP server failed: Send message error Transport '
    '[codex_rmcp_client::event_notification_transport::EventNotificationTransport<rmcp::transport::worker::'
    'WorkerTransport<rmcp::transport::streamable_http_client::StreamableHttpClientWorker<codex_rmcp_client::'
    'http_client_adapter::StreamableHttpClientAdapter>>>] error: Client error: HTTP request failed: http/request '
    'failed: error sending request for url (http://127.0.0.1:19300/hub/mcp), when send initialize request',
]
BLIND = 'Không thấy tool google-workspace__search_gmail_messages nên chưa đọc được thư.'
LIMIT = "You've hit your session limit · resets 4:40am (UTC)"
HUB_ERROR_EVENT = {'type': 'error', 'content': HUB_FAILED}


def check_error_text():
    for label, stderr in (
        ('hub hung, 20 s timeout', HUNG_HUB_STDERR),
        ('hub port closed', CLOSED_PORT_STDERR),
    ):
        text = claude_cli.codex_error_text(1, stderr)
        check(
            f'codex_error_text ({label}): the reason sits in the first 300 chars',
            REQUIRED_FAIL in text[:300],
            text[:300],
        )
        check(
            f'codex_error_text ({label}): hub server named, exit code kept',
            'naota:' in text and '1' in text,
        )
        check(f'codex_error_text ({label}): output stays short', len(text) < 600, len(text))
    unrelated = claude_cli.codex_error_text(2, ['Error: unexpected status 401 Unauthorized'])
    check(
        'codex_error_text (other error): the old wording is kept',
        unrelated.startswith('Codex lỗi (exit 2):') and '401' in unrelated,
        unrelated,
    )


def check_chain_stops_on_dead_hub():
    codex = codex_engine([HUB_ERROR_EVENT])
    claude = ScriptedEngine([final(BLIND)])
    events = run_chain(codex, claude)
    last = events[-1] if events else {}
    check(
        'dead required hub: the chain ends with that error',
        last.get('type') == 'error' and REQUIRED_FAIL in last.get('content', ''),
        events,
    )
    check(
        'dead required hub: the next engine is not started (it would run without tools)',
        claude.ran == 0,
    )
    check(
        'dead required hub: no final answer slips through',
        not any(e.get('type') == 'final' for e in events),
    )
    check(
        'dead required hub: the chat card (300 chars) shows the reason',
        REQUIRED_FAIL in last_text(events)[:300],
        last_text(events)[:300],
    )
    check(
        'dead required hub: the Codex line itself survives (naota, 20s timeout)',
        'naota: timed out handshaking with MCP server after 20s' in last_text(events),
    )
    # #1306: one more attempt for a hub that is only slow, then give up.
    check(
        'a hub that fails twice means exactly two runs of that link (one retry)',
        codex.ran == 2,
        codex.ran,
    )


def check_late_hub_retry():
    late = HubLateOnce(
        [{'type': 'text', 'content': 'xong'}, final('xong')], provider='openai-oauth'
    )
    claude = ScriptedEngine([final(BLIND)])
    events = run_chain(late, claude)
    check(
        'hub late once: the same link runs a second time and its answer is returned',
        late.ran == 2
        and bool(events)
        and events[-1].get('type') == 'final'
        and events[-1].get('content') == 'xong',
        events,
    )
    check(
        'hub late once: caller sees no error and the fallback stays idle',
        not any(e.get('type') == 'error' for e in events) and claude.ran == 0,
        events,
    )
    acted = codex_engine([{'type': 'tool_call', 'name': 'zalo_send_message'}, HUB_ERROR_EVENT])
    run_chain(acted)
    check(
        'a hub error after a tool call gets no retry (the action might repeat)',
        acted.ran == 1,
        acted.ran,
    )
    stacked = make_hub_required(['mcp_servers.naota.startup_timeout_sec=20', 'x=1'])
    replaced = make_hub_required(['mcp_servers.naota.startup_timeout_sec=20'])
    check(
        'the 45 s timeout override replaces an older timeout instead of piling up',
        stacked.count('mcp_servers.naota.startup_timeout_sec=45') == 1
        and 'mcp_servers.naota.startup_timeout_sec=20' not in replaced,
    )


def check_other_chain_cases():
    out_of_plan = ScriptedEngine([{'type': 'error', 'content': LIMIT}], provider='claude')
    events = run_chain(out_of_plan, codex_engine([HUB_ERROR_EVENT]))
    message = last_text(events)
    check(
        'Codex as the -main fallback keeps the earlier plan-limit error, so the queue can wait '
        'for the plan to reopen',
        REQUIRED_FAIL in message[:300] and LIMIT in message,
        message[:400],
    )

    claude = ScriptedEngine([final('claude cứu')])
    events = run_chain(
        codex_engine([{'type': 'error', 'content': "Codex: You've hit your usage limit."}]), claude
    )
    check(
        'a different Codex error (quota) still hands over to Claude',
        events[-1] == final('claude cứu') and claude.ran == 1,
    )

    resting_codex = codex_engine([final('codex')])
    events = run_chain(
        resting_codex, ScriptedEngine([final('claude chạy trước')]), reset_cooldown=False
    )
    check(
        'just after that quota error the next job starts on Claude (Codex is resting)',
        events[-1] == final('claude chạy trước') and resting_codex.ran == 0,
    )

    claude = ScriptedEngine([final('không được chạy')])
    healthy = codex_engine(
        [{'type': 'tool_call', 'name': 'mcp__naota__naota_run_tool'}, final('xong')]
    )
    events = run_chain(healthy, claude)
    check(
        'a healthy Codex run is unchanged and Claude stays idle',
        events[-1] == final('xong') and claude.ran == 0,
    )


outbox = []


async def record_message(chat_id, text, viec=None, web=None):
    outbox.append({'chat_id': chat_id, 'text': text, 'viec': viec})
    return True, ''


def fire_reminder(router, **fields):
    """Store one due reminder, fire it through RemindersFeature and return the stored row."""
    aux_engine._COOLDOWN.clear()  # same reason as in run_chain
    row = {
        'mode': 'task',
        'status': 'pending',
        'due_at': time.time() - 5,
        'fired_at': 0,
        'result': '',
        'error': '',
        **fields,
    }
    REMINDERS_FILE.write_text(json.dumps({'reminders': [row], 'updated': 0}), encoding='utf-8')
    outbox.clear()
    deps = reminders.RemindersDeps(
        brain_root=lambda brain: str(BRAIN),
        atomic_write_text=lambda path, text: Path(path).write_text(text, encoding='utf-8'),
        send_telegram=record_message,
        build_system_prompt=lambda brain: '',
        aux_model=lambda: None,
        safe_tools=[],
        readonly_tools=[],
        scheduler_brains=lambda: ['Brain Default'],
        aux_swap=router,
    )
    asyncio.run(reminders.RemindersFeature(deps)._fire('Brain Default', dict(row)))
    return json.loads(REMINDERS_FILE.read_text(encoding='utf-8'))['reminders'][0]


def fire_suggest_reminder(*engines):
    return fire_reminder(
        lambda cli, mode=None, tag=None: aux_engine._FallbackChain(list(engines)),
        id='r_hubreq01',
        text='Đọc Gmail qua hub, chỉ đọc.',
        label='reminder test',
        muc_quyen='suggest',
        cron='30 */6 * * *',
        chat_id='web:test',
    )


def fire_full_reminder(engine):
    # At level full the router returns the Codex engine by itself, without a chain.
    return fire_reminder(
        lambda cli, mode=None, tag=None: engine,
        id='r_hubreq02',
        text='Đọc số liệu qua hub.',
        label='full test',
        muc_quyen='full',
        cron='0 */6 * * *',
        chat_id='',
    )


def last_card_status():
    return (outbox[-1]['viec'] or {}).get('status') if outbox else None


def check_reminder_end_to_end():
    claude = ScriptedEngine([final(BLIND)])
    row = fire_suggest_reminder(codex_engine([HUB_ERROR_EVENT]), claude)
    warning = outbox[-1]['text'] if outbox else ''
    check(
        'reminder: the stored error is the required-hub message',
        REQUIRED_FAIL in (row.get('error') or ''),
        row.get('error'),
    )
    check(
        'reminder: no result stored (it is not a blind success)',
        (row.get('result') or '') == '',
        row.get('result'),
    )
    check('reminder: Claude never ran the job without tools', claude.ran == 0)
    check('reminder: the chat card says failed', last_card_status() == 'failed', outbox[-1:])
    check('reminder: the owner gets a warning', warning.startswith('⚠'), outbox[-1:])
    check('reminder: the warning says why', REQUIRED_FAIL in warning, outbox[-1:])
    check(
        'reminder: the cron entry is still pending for its next slot',
        row.get('status') == 'pending' and row.get('due_at', 0) > time.time(),
    )

    row = fire_full_reminder(codex_engine([HUB_ERROR_EVENT]))
    check(
        'reminder at full, no chain: the stored error has the reason',
        REQUIRED_FAIL in (row.get('error') or ''),
        row.get('error'),
    )
    check(
        'reminder at full, no chain: card failed and the warning says why',
        last_card_status() == 'failed' and REQUIRED_FAIL in outbox[-1]['text'],
        outbox[-1:],
    )

    healthy = codex_engine(
        [{'type': 'tool_call', 'name': 'mcp__naota__naota_run_tool'}, final('OK: 3 rows')]
    )
    row = fire_suggest_reminder(healthy, ScriptedEngine([final('không được chạy')]))
    check(
        'reminder, healthy run: result stored, no error, card done',
        row.get('result') == 'OK: 3 rows' and not row.get('error') and last_card_status() == 'done',
    )


def check_override_scope():
    sources = {path.name: path.read_text(encoding='utf-8') for path in SERVER.glob('*.py')}

    def source(name):
        return sources.get(name, '')

    helper_users = sorted(
        name
        for name, text in sources.items()
        if 'dat_codex_hub_bat_buoc(' in text or 'dat_codex_tat_app(' in text
    )
    check(
        'the overrides are used only by the hub, the background router and the limited workflow builder',
        helper_users == ['aux_engine.py', 'mcp_hub.py', 'workflow_codex.py'],
        helper_users,
    )
    builders = sorted(
        name for name, text in sources.items() if re.search(r'\b_build_codex\(', text)
    )
    # Team Work and Help turns reuse the builder through team_engine.build_tools, but their tag
    # ("team-<id>-<turn>") is not a timed lane, so neither override applies to them.
    check(
        '_build_codex is called only from the background router and the team turn builder',
        builders == ['aux_engine.py', 'team_engine.py'],
        builders,
    )
    check(
        'team turn tags do not count as timed background lanes',
        not aux_engine.la_viec_nen_theo_lich('team-1d2c3b4a-tu_0a1b2c3d')
        and not aux_engine.la_viec_nen_theo_lich('team-x-y-main'),
    )
    # The tag allowlist (reminder, loop, dispatch:*) holds only while each lane keeps sending it.
    check(
        'reminders.py routes with tag="reminder"',
        "aux_engine.apply(self.deps, engine, mode=level, tag='reminder')" in source('reminders.py'),
    )
    tasks_source = source('tasks.py')
    check(
        'tasks.py routes Kanban runs with tag dispatch:<id>:<suffix>',
        'tag=f\'dispatch:{task["id"]}:' in tasks_source
        and 'aux_engine.apply(self.deps, engine, mode=mode, tag=engine.tag)' in tasks_source,
    )
    loop_source = source('self_improve.py')
    check(
        'self_improve.py routes loops with tag="loop"',
        "tag='loop')" in loop_source and 'aux_engine.apply(self.deps, cli' in loop_source,
    )
    main_source = source('main.py')
    check(
        'main.py still builds unrestricted workflow Codex agents itself, with no background override',
        'CodexCLI(cwd=vault_root, tag="workflow"' in main_source
        and 'CODEX_REQUIRED_KEY' not in main_source
        and 'dat_codex_tat_app' not in main_source,
    )


set_hub(True)
check_overrides_replace()
check_timed_lanes()
check_other_lanes()
check_shared_profile_untouched()
check_without_hub()
check_strip_tools()
check_router()
check_error_text()
check_chain_stops_on_dead_hub()
check_late_hub_retry()
check_other_chain_cases()
check_reminder_end_to_end()
check_override_scope()

print(f'RED: {len(failures)}' if failures else 'GREEN: all checks passed')
sys.exit(1 if failures else 0)
