"""An interactive workflow step whose agent names no model runs on the owner's MAIN model.

Previously `_workflow_agent_helpers._mk` handed every unpinned agent to Claude Code, ignoring
the brain chosen on the Models page. The fix has to keep the old builder's promises:

  * an agent with a pinned model keeps it;
  * a Codex step still uses the normal service tier, since workflow steps are background work;
  * other providers still route through aux_engine.swap, which holds keys and the fallback chain;
  * the gated background run (tools is not None) stays on Claude Code.

    python tests/run.py workflow_main_model      (no network, spawns nothing)
"""

import contextlib
import os
import tempfile

from _paths import ROOT, SERVER  # noqa: E402,F401

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-wf-main-'))

import aux_engine  # noqa: E402
import main  # noqa: E402

failures = []


def check(name, condition, extra=None):
    detail = '' if condition or extra is None else f'  [{extra}]'
    print(('ok   ' if condition else 'FAIL ') + name + detail)
    if not condition:
        failures.append(name)


swap_call = {}  # the spec and tag of the latest aux_engine.swap call; empty means none


def record_swap(cli, **kw):
    swap_call.clear()
    swap_call.update(kw.get('spec') or {})
    swap_call['tag'] = kw.get('tag')
    return cli


class FakeCodex:
    def __init__(self, cwd=None, tag=None, model=None, instructions=None):
        self.model = model
        self.tag = tag
        self.extra_config = ['service_tier="fast"']


settings = {'model': {'main': {}}}


def pick_main(provider, model):
    settings['model']['main'] = {'provider': provider, 'model': model}
    swap_call.clear()


@contextlib.contextmanager
def patched(target, **replacements):
    """Swap attributes on `target` for the duration of the block, then put the originals back."""
    originals = {name: getattr(target, name) for name in replacements}
    for name, value in replacements.items():
        setattr(target, name, value)
    try:
        yield
    finally:
        for name, value in originals.items():
            setattr(target, name, value)


def model_of(cli):
    return getattr(cli, 'model', None)


with contextlib.ExitStack() as stack:
    stack.enter_context(patched(aux_engine, swap=record_swap))
    stack.enter_context(
        patched(
            main,
            CodexCLI=FakeCodex,
            find_codex_cli=lambda: '/usr/bin/codex',
            _apply_codex_hub=lambda cc, root: None,
        )
    )
    stack.enter_context(patched(main.openai_oauth, write_codex_auth=lambda: None))
    stack.enter_context(patched(main.cfgmod, read_settings=lambda: settings))

    build_step = main._workflow_agent_helpers('brain', None)[0]

    # Unpinned agents follow whatever the main model is.
    pick_main('openrouter', 'openai/gpt-4o-mini')
    cli = build_step('prompt', '', '')
    check(
        'unpinned agent on an OpenRouter main goes through aux_engine with the main model',
        swap_call.get('provider') == 'openrouter'
        and swap_call.get('model') == 'openai/gpt-4o-mini'
        and swap_call.get('tag') == 'workflow',
        swap_call,
    )
    check(
        "the main model's name is never fed to a Claude engine",
        model_of(cli) != 'openai/gpt-4o-mini',
    )

    pick_main('openai-oauth', 'gpt-5-codex')
    codex = build_step('prompt', '', '')
    check(
        'unpinned agent on a ChatGPT main runs Codex with the main model',
        isinstance(codex, FakeCodex) and codex.model == 'gpt-5-codex' and codex.tag == 'workflow',
        vars(codex),
    )
    check(
        'that Codex step is pushed back to the normal tier',
        'service_tier="default"' in codex.extra_config
        and 'service_tier="fast"' not in codex.extra_config,
        codex.extra_config,
    )
    check('Codex skips aux_engine', not swap_call, swap_call)

    pick_main('openai-oauth', '')
    codex = build_step('prompt', '', '')
    check(
        'a ChatGPT main with no model still runs Codex (Codex chooses its default)',
        isinstance(codex, FakeCodex),
        type(codex).__name__,
    )

    pick_main('anthropic-cli', 'sonnet')
    cli = build_step('prompt', '', '')
    check(
        'unpinned agent on a Claude Code main runs Claude with the main model',
        not swap_call and model_of(cli) == 'sonnet',
        (swap_call, model_of(cli)),
    )

    # Behaviour that must stay exactly as before.
    pick_main('openrouter', 'openai/gpt-4o-mini')
    cli = build_step('prompt', 'opus', 'anthropic-cli')
    check(
        'a pinned agent keeps its pin over the main model',
        not swap_call and model_of(cli) == 'opus',
        (swap_call, model_of(cli)),
    )

    swap_call.clear()
    build_step('prompt', 'grok-4.6', 'grok-cli')
    check(
        'a pinned agent on another provider still goes through aux_engine',
        swap_call.get('provider') == 'grok-cli',
        swap_call,
    )

    build_gated_step = main._workflow_agent_helpers('brain', ['Read'])[0]
    swap_call.clear()
    cli = build_gated_step('prompt', '', '')
    check(
        'the gated background run stays on Claude Code even with an OpenRouter main',
        not swap_call and not isinstance(cli, FakeCodex),
        swap_call,
    )
    pick_main('openai-oauth', 'gpt-5-codex')
    cli = build_gated_step('prompt', '', '')
    check('nor does the gated background run switch to Codex', not isinstance(cli, FakeCodex))

print()
if failures:
    print(f'FAIL - test_workflow_main_model: {len(failures)}: ' + ', '.join(failures))
    raise SystemExit(1)
print('OK - test_workflow_main_model: all pass')
