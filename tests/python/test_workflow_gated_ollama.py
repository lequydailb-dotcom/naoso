"""A gated background workflow step for an agent set to Ollama runs on Ollama, with only its own tools.

    python tests/run.py workflow_gated_ollama      (offline: Ollama and the hub are both faked)

In an auto-mode (gated) workflow, `_workflow_agent_helpers._mk` used to build a Claude Code engine
for an agent configured as `ollama-local`, so the step ran on Claude and the Ollama model was
silently lost. It now mirrors the ChatGPT branch:
  - the step runs on Ollama (local or cloud), at the run's permission level, without a terminal;
  - the hub serves only the step's own tools, by name (Read -> naota_read_file, a granted plugin
    tool under its own name);
  - no fallback chain: Ollama missing or unreachable fails the step with its own error, never Claude;
  - a grant the tool list cannot express refuses the step rather than widening it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-wf-gated-ollama-'))

import aux_engine  # noqa: E402
import engine  # noqa: E402
import main  # noqa: E402
import mcp_hub  # noqa: E402

fails = []
LOCAL_ENDPOINT = 'http://127.0.0.1:11434'


def check(name, cond, extra=''):
    note = f'  [{str(extra)[:300]}]' if not cond and extra else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        fails.append(name)


originals = {}


def patch(obj, name, value):
    """Replace obj.name, remembering the first original so the finally block can restore it."""
    originals.setdefault((id(obj), name), (obj, name, getattr(obj, name)))
    setattr(obj, name, value)


BRAIN = Path(tempfile.mkdtemp(prefix='naota-wf-gated-ollama-brain-')).resolve()
settings = {'model': {'ollama_local_endpoint': LOCAL_ENDPOINT, 'ollama_key': 'ok-test'}}
observed = {}


def refuse_claude(*args, **kwargs):
    raise AssertionError('Claude fallback')


async def fake_discover(mode='full', vault_root=None, tool_allowlist=None, **kwargs):
    observed['discover'] = {'mode': mode, 'allow': tool_allowlist}
    tools = [
        {'type': 'function', 'function': {'name': name, 'parameters': {}}}
        for name in (tool_allowlist or [])
    ]
    return tools, {}


def fake_ollama(api_key, model, messages, reasoning, tools, route, *args, **kwargs):
    observed['call'] = {'model': model, 'tools': [tool['function']['name'] for tool in tools]}

    async def reply():
        yield {'type': 'text', 'content': 'done'}

    return reply()


async def collect(step_engine, prompt='go'):
    return [event async for event in step_engine.query(prompt)]


def run_step(step_engine):
    return asyncio.run(collect(step_engine))


def starts_with_error(events):
    return events and events[0].get('type') == 'error'


def install_fakes():
    patch(main.cfgmod, 'read_settings', lambda: settings)
    patch(aux_engine.cfgmod, 'read_settings', lambda: settings)
    patch(main, 'claude_engine', refuse_claude)
    patch(mcp_hub, 'discover_all', fake_discover)
    patch(engine, 'ollama_local_chat_with_mcp', fake_ollama)
    patch(engine, 'ollama_chat_with_mcp', fake_ollama)
    patch(engine, 'chay_trong_phien_coding', lambda f: f())


def check_local_step(make_step):
    step = make_step(
        'You are the writer.',
        model='qwen3-coder',
        provider='ollama-local',
        extra_tools=['naota_generate_image'],
    )
    check(
        'the gated step is built on Ollama, not Claude Code',
        isinstance(step, aux_engine._ApiAuxEngine)
        and step.provider == 'ollama-local'
        and step.model == 'qwen3-coder',
        type(step).__name__,
    )
    check(
        "at the run's level, with no terminal", step.naota_mode == 'auto' and step.terminal is False
    )
    check(
        "the hub answers only the step's tools, by name",
        step.tool_allowlist == ['naota_generate_image', 'naota_read_file', 'naota_write_file'],
        step.tool_allowlist,
    )
    events = run_step(step)
    discover_seen = observed.get('discover') or {}
    check(
        'the turn asks the hub with that list',
        discover_seen.get('allow') == step.tool_allowlist and discover_seen.get('mode') == 'auto',
        observed.get('discover'),
    )
    call_seen = observed.get('call') or {}
    check(
        'Ollama runs it with exactly those tools',
        call_seen.get('tools') == step.tool_allowlist
        and any(event.get('content') == 'done' for event in events),
        (observed.get('call'), events),
    )


def check_cloud_step(make_step):
    step = make_step('x', model='gpt-oss:120b', provider='ollama')
    check(
        'Ollama Cloud: on Ollama as well',
        isinstance(step, aux_engine._ApiAuxEngine) and step.provider == 'ollama',
    )


def check_missing_setup_fails_closed(make_step):
    settings['model'].pop('ollama_local_endpoint')
    events = run_step(make_step('x', model='qwen3-coder', provider='ollama-local'))
    check(
        'Ollama not set up: the step fails with its own error, never on Claude',
        starts_with_error(events),
        events,
    )
    settings['model']['ollama_local_endpoint'] = LOCAL_ENDPOINT


def check_inexpressible_grant():
    # Bash has no hub equivalent, so the step is refused rather than given a wider tool set.
    make_step = main._workflow_agent_helpers(str(BRAIN), ['Read', 'Bash'], mode='auto')[0]
    step = make_step('x', model='qwen3-coder', provider='ollama-local')
    events = run_step(step)
    check(
        'a grant the list cannot express refuses the step',
        step.refuse and starts_with_error(events) and step.tool_allowlist == [],
        (step.refuse, events),
    )


try:
    install_fakes()
    make_step = main._workflow_agent_helpers(str(BRAIN), ['Read', 'Write'], mode='auto')[0]
    check_local_step(make_step)
    check_cloud_step(make_step)
    check_missing_setup_fails_closed(make_step)
    check_inexpressible_grant()

    # Ungated runs and other providers keep their old route: ungated Ollama still goes through
    # aux_engine.swap.
    main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
    check(
        'only gated Ollama steps take the new branch',
        'if gated and prov in ("ollama", "ollama-local"):' in main_source,
    )
finally:
    for obj, name, value in originals.values():
        setattr(obj, name, value)

if fails:
    print(f'\nFAIL - test_workflow_gated_ollama: {len(fails)}')
    raise SystemExit(1)
print('\nOK - test_workflow_gated_ollama: all pass')
