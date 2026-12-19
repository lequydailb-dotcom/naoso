"""Each workflow step runs at the reasoning level its own assistant chose (#1302).

Previously `reasoning:` in an assistant's frontmatter reached only its chat and team turns. A
workflow step, and with it a Kanban job on route `wf:<slug>` (the only way background work runs
on the assistant's own model), created its engine without any effort setting, so the heavy and
the light steps of one assistant all ran at the engine default.

What must hold:
  1. an assistant set to `reasoning: high` gets a Claude step engine at effort "high";
  2. a Codex step takes `model_reasoning_effort` from that model's ladder, replacing any older value;
  3. an assistant without a level keeps the engine default, so existing workflows stay the same;
  4. calling `mk` without the `reasoning` keyword behaves exactly as it used to.

    python tests/run.py workflow_step_reasoning      (offline, starts no process)
"""

import os
import tempfile
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from _paths import ROOT, SERVER  # noqa: E402,F401

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-wf-reasoning-'))

import main  # noqa: E402

failed_labels = []


def expect(label, passed, shown=None):
    suffix = '' if passed or shown is None else f'  [{shown}]'
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed_labels.append(label)


BRAIN = tempfile.mkdtemp(prefix='naota-wf-reasoning-brain-')
AGENT_CARDS = {
    'writer': (
        'name: Writer\nrole: writes\nmodel: sonnet\nmodel_provider: anthropic-cli\nreasoning: high',
        'Write.',
    ),
    'plain': ('name: Plain\nrole: plain', 'Do.'),
    'off': ('name: Off\nrole: off\nreasoning: off', 'Do.'),
    'odd': ('name: Odd\nrole: odd\nreasoning: enormous', 'Do.'),
}
agents_dir = Path(BRAIN) / 'agents'
agents_dir.mkdir()
for slug, (front_matter, body) in AGENT_CARDS.items():
    (agents_dir / f'{slug}.md').write_text(f'---\n{front_matter}\n---\n{body}\n', encoding='utf-8')


class StubCodex:
    def __init__(self, cwd=None, tag=None, model=None, instructions=None):
        self.model = model
        self.tag = tag
        self.extra_config = ['model_reasoning_effort=low']


def effort_of(engine):
    return getattr(engine, 'effort', None)


def codex_effort_lines(engine):
    return [line for line in engine.extra_config if line.startswith('model_reasoning_effort=')]


def supports_effort_flag(flag):
    return flag == '--effort'


CODEX_LEVELS = {'high': 'high', 'ultra': 'xhigh'}

with ExitStack() as stack:

    def replace(target, name, value):
        stack.enter_context(patch.object(target, name, value))

    replace(main, 'CodexCLI', StubCodex)
    replace(main, 'find_codex_cli', lambda: '/usr/bin/codex')
    replace(main, '_apply_codex_hub', lambda cli, root: None)
    # Skip the plan-account wrapper so the checks see the engine object itself.
    replace(main, '_step_engine', lambda engine, provider: engine)
    replace(main.openai_oauth, 'write_codex_auth', lambda: None)
    replace(
        main.cfgmod,
        'read_settings',
        lambda: {'model': {'main': {'provider': 'anthropic-cli', 'model': 'sonnet'}}},
    )
    replace(main.claude_cli, 'co_co', supports_effort_flag)
    replace(main.codex_models, 'muc_cho', lambda model, level: CODEX_LEVELS.get(level, ''))
    replace(main.codex_models, 'efforts_for', main.codex_models.efforts_for)

    mk, agent_sysprompt, _log, _learn = main._workflow_agent_helpers(BRAIN, None)
    own_level = agent_sysprompt.own_reasoning

    expect("the helper reports the assistant's own level", own_level('writer') == 'high')
    expect('an assistant without a level reports none', own_level('plain') == '')
    expect('`off` and unknown words report none', own_level('off') == '' and own_level('odd') == '')
    expect('an assistant with no file reports none', own_level('nobody') == '')

    writer_kw = main._step_reasoning_kw(agent_sysprompt, 'writer')
    expect('the writer step is given reasoning=high', writer_kw == {'reasoning': 'high'}, writer_kw)
    expect(
        'a step for an assistant without a level is given no keyword',
        main._step_reasoning_kw(agent_sysprompt, 'plain') == {},
    )
    legacy_prompt = lambda slug, surface=None: ('n', 's', None, '')  # noqa: E731
    expect(
        'an older agent_sysprompt without own_reasoning adds no keyword',
        main._step_reasoning_kw(legacy_prompt, 'writer') == {},
    )

    engine = mk('prompt', 'sonnet', 'anthropic-cli', (), **writer_kw)
    expect(
        'the Claude step engine runs at effort high', effort_of(engine) == 'high', effort_of(engine)
    )
    engine = mk('prompt', 'sonnet', 'anthropic-cli', ())
    expect(
        'with no level the Claude step keeps the default', not effort_of(engine), effort_of(engine)
    )
    engine = mk('prompt', 'sonnet', 'anthropic-cli', (), reasoning='ultra')
    expect("`ultra` becomes Claude Code's `max`", effort_of(engine) == 'max', effort_of(engine))

    with patch.object(main.claude_cli, 'co_co', lambda flag: False):
        engine = mk('prompt', 'sonnet', 'anthropic-cli', (), reasoning='high')
    expect('a Claude Code build without --effort is not given one', not effort_of(engine))

    codex = mk('prompt', 'gpt-5-codex', 'openai-oauth', (), reasoning='high')
    expect(
        'a Codex step takes the level from the model ladder and drops the older value',
        isinstance(codex, StubCodex)
        and codex_effort_lines(codex) == ['model_reasoning_effort=high'],
        getattr(codex, 'extra_config', None),
    )
    main.codex_models.efforts_for = lambda model: ['high', 'xhigh']
    codex = mk('prompt', 'gpt-5-codex', 'openai-oauth', (), reasoning='medium')
    expect(
        'a level missing from a KNOWN Codex ladder leaves the config unchanged',
        codex_effort_lines(codex) == ['model_reasoning_effort=low'],
        codex.extra_config,
    )
    main.codex_models.efforts_for = lambda model: []
    codex = mk('prompt', 'gpt-5-codex', 'openai-oauth', (), reasoning='medium')
    expect(
        'before any ladder is known (fresh restart) a common level still goes through',
        codex_effort_lines(codex) == ['model_reasoning_effort=medium'],
        codex.extra_config,
    )
    codex = mk('prompt', 'gpt-5-codex', 'openai-oauth', ())
    expect(
        'with no level the Codex step is not touched',
        codex_effort_lines(codex) == ['model_reasoning_effort=low'],
    )

    gated_mk = main._workflow_agent_helpers(BRAIN, ['Read'])[0]
    engine = gated_mk('prompt', 'sonnet', 'anthropic-cli', (), reasoning='high')
    expect('a gated background run applies the level as well', effort_of(engine) == 'high')

    server_main = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
    expect(
        "both runners (graph and legacy) pass the step assistant's level",
        '**_step_reasoning_kw(agent_sysprompt, node.agent)' in server_main
        and '**_step_reasoning_kw(agent_prompt, agent_slug)' in server_main,
    )
    expect(
        "both runners pass the verifying assistant's level",
        '**_step_reasoning_kw(agent_sysprompt, node.verify_agent)' in server_main
        and '**_step_reasoning_kw(agent_prompt, verify_slug)' in server_main,
    )

print()
if failed_labels:
    print(f'FAIL - test_workflow_step_reasoning: {len(failed_labels)}: ' + ', '.join(failed_labels))
    raise SystemExit(1)
print('OK - test_workflow_step_reasoning: all pass')
