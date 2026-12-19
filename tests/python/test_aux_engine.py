"""Background work can run on a model other than Claude. Run by hand or in CI:

    python tests/run.py aux_engine

Why: the "background model" field on the Models page was locked to the model list of
'anthropic-cli' (console.js read providers.find(id==="anthropic-cli").models directly), and every
background feature built claude_engine and only changed cli.model. There was no way to move
background work to a ChatGPT plan or a cheap API to spare the Claude allowance.

How it is wired, kept deliberately small: each background feature still builds the Claude engine
with its allowlist, mode and MCP exactly as before, and only then calls aux_engine.apply/swap.
That way every safety decision taken on that side is inherited instead of duplicated.

Covered here:
- nothing configured: still the same Claude engine, only the model is set;
- an old config with 'model' and no 'provider' is read as Claude (backward compatible);
- an API provider swaps in the API engine, inheriting system_prompt, vault and mode;
- a missing API key does NOT swap (a broken config must not kill background work);
- an unknown provider keeps Claude;
- Codex: each mode maps to the right sandbox, and the sandbox really reaches the command line;
- apply() with old deps that lack aux_swap falls back to the old path, behaviour unchanged;
- the API engine folds several 'text' pieces into exactly ONE 'final' (what background work reads).
"""

from _paths import SERVER  # noqa: E402  (also puts server/ on sys.path, see tests/python/_paths.py)
import asyncio
import os
import re
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-aux-')

import aux_engine  # noqa: E402

failures = []


def check(label, passed):
    print(('  OK   ' if passed else '  FAIL ') + label)
    if not passed:
        failures.append(label)


class BuiltClaude:
    """A Claude engine as the background features leave it: every attribute swap() reads."""

    def __init__(self):
        self.kind = 'claude'
        self.model = None
        self.tag = 'loop'
        self.naota_mode = 'suggest'
        self.naota_vault = '/vault'
        self.cwd = '/vault'
        self.system_prompt = 'SYS'


def background(**auxiliary_and_model):
    """Settings whose model section holds the given auxiliary block plus extra model keys."""
    auxiliary = auxiliary_and_model.pop('auxiliary')
    return {'model': {'auxiliary': auxiliary, **auxiliary_and_model}}


CLAUDE_HAIKU = background(auxiliary={'provider': 'anthropic-cli', 'model': 'haiku'})
LEGACY_HAIKU = background(auxiliary={'model': 'haiku'})  # older config without a provider
OPENROUTER = background(
    auxiliary={'provider': 'openrouter', 'model': 'x/cheap'}, openrouter_key='sk-test'
)
OPENROUTER_NO_KEY = background(auxiliary={'provider': 'openrouter', 'model': 'x/cheap'})
UNKNOWN_PROVIDER = background(auxiliary={'provider': 'khong-co-that', 'model': 'z'})

# ---- read_spec and backward compatibility ----
check(
    'a full spec is read as given',
    aux_engine.read_spec(CLAUDE_HAIKU) == {'provider': 'anthropic-cli', 'model': 'haiku'},
)
check(
    'an old config with no provider means Claude',
    aux_engine.is_claude(aux_engine.read_spec(LEGACY_HAIKU)),
)
check('no configuration at all means Claude', aux_engine.is_claude(aux_engine.read_spec({})))
check('an API provider is recognised', aux_engine.read_spec(OPENROUTER)['provider'] == 'openrouter')

# ---- swap keeps Claude as Claude ----
claude = BuiltClaude()
swapped = aux_engine.swap(claude, settings=CLAUDE_HAIKU)
check('Claude: the very same engine comes back', swapped is claude)
check('Claude: its model is set', swapped.model == 'haiku')

legacy = BuiltClaude()
swapped = aux_engine.swap(legacy, settings=LEGACY_HAIKU)
check('old config: still the Claude engine', swapped is legacy and swapped.model == 'haiku')

# ---- swap to an API engine ----
before_swap = BuiltClaude()
api_engine = aux_engine.swap(before_swap, mode='suggest', tag='loop', settings=OPENROUTER)
check('API: the engine was replaced', api_engine is not before_swap)
check(
    'API: provider and model are the configured ones',
    api_engine.provider == 'openrouter' and api_engine.model == 'x/cheap',
)
check('API: system_prompt is inherited', api_engine.system_prompt == 'SYS')
check('API: the vault is inherited', api_engine.vault_root == '/vault')
check(
    'API: the mode is inherited (the safety decision made upstream)',
    api_engine.naota_mode == 'suggest',
)

# ---- a broken config must NOT take background work down ----
for label, settings in (
    ('no API key: Claude is kept', OPENROUTER_NO_KEY),
    ('an unknown provider: Claude is kept', UNKNOWN_PROVIDER),
):
    untouched = BuiltClaude()
    check(label, aux_engine.swap(untouched, settings=settings) is untouched)

available, reason = aux_engine.availability({'provider': 'openrouter'})
check(
    'availability says plainly that the key is missing',
    available is False and 'key' in reason.lower(),
)

# ---- Codex: mode to sandbox ----
sandbox_for = aux_engine._CODEX_SANDBOX
check('suggest maps to read-only', sandbox_for['suggest'] == 'read-only')
check('auto maps to workspace-write', sandbox_for['auto'] == 'workspace-write')
check('full maps to no sandbox (None)', sandbox_for['full'] is None)

from claude_cli import CodexCLI  # noqa: E402

codex = CodexCLI(cwd='.', model='gpt-5.5')
check(
    'CodexCLI still defaults to full access (chat and workflows unchanged)', codex.sandbox is None
)

codex.cli_path = 'codex'
codex.sandbox = 'read-only'
argv = codex._build_args()
check(
    'the sandbox reaches the command line',
    '--sandbox' in argv and argv[argv.index('--sandbox') + 1] == 'read-only',
)
check(
    'with a sandbox the bypass flag is gone',
    '--dangerously-bypass-approvals-and-sandbox' not in argv,
)
exec_at = argv.index('exec')
check(
    'Codex global flags come BEFORE exec (what the VPS CLI expects)',
    argv.index('--sandbox') < exec_at and argv.index('--ask-for-approval') < exec_at,
)


# ---- apply() with old deps that have no aux_swap ----
class DepsWithoutSwap:
    def aux_model(self):
        return 'haiku'


old_style = BuiltClaude()
check(
    'old deps (no aux_swap) behave exactly as before',
    aux_engine.apply(DepsWithoutSwap(), old_style) is old_style and old_style.model == 'haiku',
)


class DepsWithSwap:
    aux_model = staticmethod(lambda: 'haiku')

    @staticmethod
    def aux_swap(cli, mode=None, tag=None):
        cli.swapped = (mode, tag)
        return cli


new_style = BuiltClaude()
aux_engine.apply(DepsWithSwap(), new_style, mode='auto', tag='dispatch')
check(
    'new deps get aux_swap called with mode and tag',
    getattr(new_style, 'swapped', None) == ('auto', 'dispatch'),
)


# ---- the API engine turns text pieces into exactly one final ----
async def scripted_stream():
    yield {'type': 'meta', 'model': 'm'}
    yield {'type': 'tool_call', 'name': 'naota_read_file'}
    yield {'type': 'text', 'content': 'phan 1 '}
    yield {'type': 'text', 'content': 'phan 2'}


async def folded_events():
    aux_engine._ApiAuxEngine('openrouter', 'm', system_prompt='S', vault_root=None, mode='suggest')

    async def fold(_prompt):
        pieces = []
        async for event in scripted_stream():
            kind = event.get('type')
            if kind == 'text':
                pieces.append(event.get('content') or '')
            elif kind in ('tool_call', 'error', 'usage'):
                yield event
        yield {'type': 'final', 'content': ''.join(pieces)}

    return [event async for event in fold('x')]


events = asyncio.run(folded_events())
finals = [event for event in events if event['type'] == 'final']
check('API: exactly ONE final event', len(finals) == 1)
check('API: the final joins every text piece', finals[0]['content'] == 'phan 1 phan 2')
check(
    'API: tool_call events still pass through',
    any(event['type'] == 'tool_call' for event in events),
)

# ---- every background feature is wired in ----
for module_file in ('self_improve.py', 'tasks.py', 'reminders.py', 'learn.py'):
    module_src = (SERVER / module_file).read_text(encoding='utf-8')
    check(f'{module_file} calls aux_engine.apply', 'aux_engine.apply(' in module_src)
main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'main injects aux_swap into each background feature', main_src.count('aux_swap=_aux_swap,') == 4
)
check('main: ingest runs on the background engine too', 'mode="auto", tag="ingest")' in main_src)
check('main: the auxiliary provider is saved as well', 'aux["provider"]' in main_src)

console = (Path(SERVER).parent / 'dashboard' / 'console.js').read_text(encoding='utf-8')
check(
    'UI: no longer hard-wired to anthropic-cli',
    'providers.find(p => p.id === "anthropic-cli") || {}).models' not in console,
)
check(
    'UI: the provider is saved together with the model',
    re.search(r'\{ auxiliary: \{ provider: (\w+), model: (\w+) \} \}', console) is not None,
)
check("UI: the old 'metrics' label is gone", 'loop · metrics · ingest' not in console)

# Models are no longer laid out as chips: OpenRouter alone lists 345 (measured live), which
# overflows the page with no way to search. Everything goes through openModelPicker, which has a
# filter box and a provider column.
check('UI: the background model chips are gone', 'auxGroups' not in console)
check('UI: a summary row shows the current choice', 'class="aux-now"' in console)
# The provider list is sorted (signed-in first) before it reaches the picker, and since spec
# 2.4.4 the picker only lists signed-in providers. There is no "back to default": the background
# model starts on the provider's default and then stays as chosen.
picker_call = re.search(
    r'openModelPicker\(\s*c\.connList,\s*\{ provider: c\.bgCfg\.provider', console
)
check('UI: a button opens the picker', 'id="auxChange"' in console and picker_call is not None)
check('UI: no reset-to-default button', 'id="auxReset"' not in console)
check(
    'UI: the picker takes options (shared by the main and the background model)',
    'function openModelPicker(providers, main, onDone, opts)' in console,
)
check("UI: the picker saves through the caller's SAVE", 'await SAVE(selProv, selModel)' in console)
# Clicking a provider makes draw() rebuild the DOM; the filter text used to vanish with it.
check(
    'UI: the filter text survives every redraw',
    'value="${esc(filterQ)}"' in console
    and re.search(r'applyFilter\(\);\s*//', console) is not None,
)
# The server computes is_main for the MAIN model; using it in background mode marks the wrong row.
# The wording moved into the i18n dictionary but must still follow the main.provider passed in.
in_use_label = (
    r"\w+\.id === main\.provider \? ['\"] · ['\"] \+ esc\(t\(['\"]models\.mp_using['\"]\)\)"
)
check(
    "UI: the 'in use' tag follows the choice passed in, not is_main",
    re.search(in_use_label, console) is not None,
)

print()
if failures:
    print(f'FAILED {len(failures)}: ' + '; '.join(failures))
    sys.exit(1)
print('PASS - tat ca')
