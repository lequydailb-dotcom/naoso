"""Tests for naota_scout: the main model hands a reading job to the owner's background model
and gets back only the findings.

    python tests/run.py scout

Guarantees covered here, no matter what the brief asks for:
  - the main model chooses the job and the moment, the model itself is the owner's background pick;
  - a scout only reads (permission level `suggest`, read tools only);
  - no scout inside a scout, a cap on parallel scouts, a time limit per run;
  - whenever the scout cannot help (off, full, slow, crashed, empty) the main model gets a single
    line asking it to read the data itself, exactly the behaviour from before the tool;
  - customer bots never see the tool.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-scout-'))

import aux_engine  # noqa: E402
import config  # noqa: E402
import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402
import mcp_store  # noqa: E402
import scout  # noqa: E402
import tool_result_store as store  # noqa: E402
import turn_context  # noqa: E402

failures = []


def check(name, cond, extra=None):
    label = 'ok   ' if cond else 'FAIL '
    detail = '' if cond or extra is None else f'  [{extra}]'
    print(label + name + detail)
    if not cond:
        failures.append(name)


def run(coro):
    return asyncio.run(coro)


BRIEF = 'Read the orders of shop Seego for 2026-10-01 to 2026-10-31 and return revenue per day and the total.'
VAULT = tempfile.mkdtemp(prefix='scout-brain-')
GOOD_REPORT = 'FINDINGS: revenue 12,300,000 VND (pos_statistics)\nREFS: tr_x\nGAPS: none'
calls = []


def last_call():
    return calls[-1]


async def good_runner(vault_root, prompt, tag, wall_s):
    context = turn_context.current() or {}
    calls.append(
        {
            'vault': vault_root,
            'prompt': prompt,
            'tag': tag,
            'wall': wall_s,
            'job': context.get('job'),
        }
    )
    return {
        'text': GOOD_REPORT,
        'error': '',
        'model': 'openrouter test/model',
        'usage': {'input': 5000, 'output': 300},
    }


def scout_with(runner, brief=BRIEF, **kwargs):
    """Install a runner, send one scout, return its answer."""
    scout.configure(runner)
    return run(scout.run(VAULT, brief, **kwargs))


def is_error(answer):
    return answer.startswith('ERROR:')


# ---- Part 1: nothing happens until the host provides a runner ----

scout.configure(None)
check('without a runner the scout reports unavailable', not scout.available())
answer = run(scout.run(VAULT, BRIEF))
check(
    'without a runner the main model is asked to read the data itself',
    is_error(answer) and 'yourself' in answer,
    answer,
)

# ---- Part 2: an ordinary run ----

scout.configure(good_runner)
check('installing a runner makes the scout available', scout.available())
answer = run(scout.run(VAULT, BRIEF))
check(
    'the scout returns its findings',
    'revenue 12,300,000 VND' in answer and not is_error(answer),
    answer,
)
check(
    'the answer names the model that read and the tokens it spent',
    'model=openrouter test/model' in answer and 'tokens in=5000 out=300' in answer,
    answer[:200],
)
seen = last_call()
check(
    'by default the runner receives the vault, the time limit and the careful tag',
    seen['vault'] == VAULT and seen['tag'] == 'scout' and seen['wall'] == scout.wall_seconds(),
)
check('the brief arrives at the scout unchanged', BRIEF in last_call()['prompt'])
check('the hub sees the run as a scout job', str(last_call()['job']).startswith('scout:'))
check('the scout job mark is cleared after the run', turn_context.current() is None)

run(scout.run(VAULT, BRIEF, effort='quick'))
check('effort=quick selects the light tag', last_call()['tag'] == 'scout-quick')
check(
    'the quick tag maps to the light tier, the careful tag to the mid tier',
    aux_engine.tier_for_tag('scout-quick') == 'light' and aux_engine.tier_for_tag('scout') == 'mid',
)
check(
    'a brief too thin to stand on its own is rejected before a model runs',
    is_error(run(scout.run(VAULT, 'sales?'))) and 'too short' in run(scout.run(VAULT, 'sales?')),
)

# The scout keeps who is speaking (channel, owner flag) and only adds its own job.
owner_turn = turn_context.make('dashboard', chat_id='web:abc', la_chu=True, session_id='s1')
binding = turn_context.bind(owner_turn)
context_inside_scout = None


async def identity_runner(vault_root, prompt, tag, wall_s):
    global context_inside_scout
    context_inside_scout = turn_context.current()
    return {'text': 'FINDINGS: ok'}


scout.configure(identity_runner)
try:
    asyncio.run(scout.run(VAULT, BRIEF))
finally:
    turn_context.reset(binding)
inner = context_inside_scout
check(
    'inside the scout the caller turn survives and gains a scout job',
    inner
    and inner['kenh'] == 'dashboard'
    and inner['la_chu'] is True
    and inner['job'].startswith('scout:'),
    inner,
)


# ---- Part 3: limits and failures ----


async def recursive_runner(vault_root, prompt, tag, wall_s):
    nested = await scout.run(vault_root, BRIEF)
    return {'text': nested}


answer = scout_with(recursive_runner)
check(
    'a scout is not allowed to start another scout',
    'a scout cannot send another scout' in answer,
    answer,
)


class ParallelProbe:
    """Holds every runner at a gate so the test can count how many ran together."""

    def __init__(self):
        self.gate = None
        self.now = 0
        self.highest = 0

    async def runner(self, vault_root, prompt, tag, wall_s):
        self.now += 1
        self.highest = max(self.highest, self.now)
        await self.gate.wait()
        self.now -= 1
        return {'text': 'FINDINGS: done'}

    async def launch(self, count):
        self.gate = asyncio.Event()
        pending = [asyncio.create_task(scout.run(VAULT, BRIEF)) for _ in range(count)]
        await asyncio.sleep(0.05)
        self.gate.set()
        return await asyncio.gather(*pending)


probe = ParallelProbe()
scout.configure(probe.runner)
answers = run(probe.launch(5))
refused = sum(1 for item in answers if 'already running' in item)
check(
    'the number of scouts running together is capped',
    probe.highest == scout.max_parallel() and refused == 5 - scout.max_parallel(),
    (probe.highest, [item[:60] for item in answers]),
)
check('every slot is released after the burst', scout._active == 0)


async def crashing_runner(vault_root, prompt, tag, wall_s):
    raise RuntimeError('engine exploded')


async def silent_runner(vault_root, prompt, tag, wall_s):
    return {'text': '', 'error': 'plan limit reached'}


async def endless_runner(vault_root, prompt, tag, wall_s):
    await asyncio.sleep(3600)


answer = scout_with(crashing_runner)
check(
    'a crashing engine hands the reading back to the main model',
    is_error(answer) and 'engine exploded' in answer and 'yourself' in answer,
    answer,
)
answer = scout_with(silent_runner)
check(
    'an empty report hands back with the reason the engine gave',
    is_error(answer) and 'plan limit reached' in answer,
    answer,
)

# Shrink every wait_for timeout so the endless runner is abandoned at once.
os.environ['NAOTA_SCOUT_MAX_WALL_S'] = '30'
scout.configure(endless_runner)
original_wait_for = asyncio.wait_for


async def instant_timeout(awaitable, timeout=None):
    return await original_wait_for(awaitable, timeout=0.05)


asyncio.wait_for = instant_timeout
try:
    answer = run(scout.run(VAULT, BRIEF))
finally:
    asyncio.wait_for = original_wait_for
    os.environ.pop('NAOTA_SCOUT_MAX_WALL_S')
check(
    'a scout that runs forever is abandoned',
    is_error(answer) and 'still working' in answer,
    answer,
)
check('failed runs leave no slot taken', scout._active == 0)


async def verbose_runner(vault_root, prompt, tag, wall_s):
    lines = [f'FINDING {i}: ' + 'detail ' * 30 for i in range(200)]
    return {'text': '\n'.join(lines)}


answer = scout_with(verbose_runner)
check(
    'a very long report is saved in full and shown as a short view',
    len(answer) <= scout.ANSWER_CHARS + 800
    and 'naota_stored_result ref=tr_' in answer
    and 'FINDING 0:' in answer,
    len(answer),
)
stored_ref = answer.split('ref=')[1].split()[0]
saved = store.get(stored_ref, VAULT) or {}
check(
    'the saved report opens by its reference, and only from the same vault',
    'FINDING 199:' in saved.get('text', '') and store.get(stored_ref, '/other') is None,
)

os.environ['NAOTA_SCOUT'] = '0'
check(
    'setting NAOTA_SCOUT=0 turns the scout off',
    not scout.available() and is_error(run(scout.run(VAULT, BRIEF))),
)
os.environ.pop('NAOTA_SCOUT')
real_read_settings = config.read_settings
config.read_settings = lambda: {'mcp': {'scout': False}}
check('the setting mcp.scout=false turns the scout off', not scout.enabled())
config.read_settings = real_read_settings


# ---- Part 4: the hub offers it to the owner and hides it from customer bots ----


async def discover_nothing(conns, bo_qua=None):
    return [], {}


def use_lazy_tools(mode):
    config.read_settings = lambda: {'mcp': {'lazy_tools': mode}}


def discover(level='full', **extra):
    return run(
        mcp_hub.discover_all(
            level, vault_root=VAULT, include_plugins=False, force_refresh=True, **extra
        )
    )


def call_lazy(route, name, args):
    return run(mcp_client.call_route(route, name, args))


mcp_store.resolved = lambda enabled_only=True: []
mcp_client.discover_resolved = discover_nothing
mcp_hub._builtin_tools = lambda *a, **k: ([], {})
use_lazy_tools('on')
scout.configure(good_runner)
mcp_hub._cache.clear()

owner_tools, owner_route = discover()
owner_names = {tool['fn'] for tool in owner_tools}
lazy_search = next(tool for tool in owner_tools if tool['fn'] == mcp_hub._LAZY_SEARCH)
check(
    'with the tool search on, the scout is one line in the search tool, not a tool of its own',
    'naota_scout' not in owner_names and 'naota_scout(task)' in lazy_search['description'],
    sorted(owner_names),
)
hint_text = mcp_hub.SCOUT_HINT.format(run=mcp_hub._LAZY_RUN)
check('the hint line is kept short', len(hint_text) < 160, len(hint_text))

search_result = json.loads(call_lazy(owner_route, mcp_hub._LAZY_SEARCH, {'query': 'naota_scout'}))
first_hit = search_result['tools'][0]
check(
    'searching for the scout by name returns it with its parameters',
    first_hit['name'] == 'naota_scout' and 'task' in first_hit['schema']['properties'],
    first_hit['name'],
)
answer = call_lazy(
    owner_route,
    mcp_hub._LAZY_RUN,
    {'name': 'naota_scout', 'args': {'task': BRIEF, 'effort': 'quick'}},
)
check(
    'running it through the hub sends a scout for that vault',
    'revenue 12,300,000 VND' in answer
    and last_call()['vault'] == VAULT
    and last_call()['tag'] == 'scout-quick',
    answer[:120],
)
check(
    'a vault with no data source does not pay for naota_query every turn',
    'naota_query' not in owner_names,
)

_readonly_tools, readonly_route = discover('suggest')
answer = call_lazy(
    readonly_route, mcp_hub._LAZY_RUN, {'name': 'naota_scout', 'args': {'task': BRIEF}}
)
check(
    'a read-only run may also send a scout, since the scout only reads',
    'revenue 12,300,000 VND' in answer,
    answer[:120],
)

bot_tools, bot_route = discover(for_bot=True)
bot_searches = [tool for tool in bot_tools if tool['fn'] == mcp_hub._LAZY_SEARCH]


def bot_cannot_call_scout():
    if mcp_hub._LAZY_RUN not in bot_route:
        return True
    reply = call_lazy(
        bot_route, mcp_hub._LAZY_RUN, {'name': 'naota_scout', 'args': {'task': BRIEF}}
    )
    return is_error(reply)


check(
    'customer bots get no scout: not in the list, not in a hint, not runnable',
    'naota_scout' not in {tool['fn'] for tool in bot_tools}
    and 'naota_scout' not in bot_route
    and all('naota_scout' not in tool['description'] for tool in bot_searches)
    and bot_cannot_call_scout(),
)

use_lazy_tools('off')
mcp_hub._cache.clear()
eager_tools, _ = discover()
scout_spec = next(tool for tool in eager_tools if tool['fn'] == 'naota_scout')
check(
    'with the tool search off the scout is a normal tool with a small fixed spec',
    len(json.dumps(scout_spec, ensure_ascii=False)) < 1500,
    len(json.dumps(scout_spec)),
)

scout.configure(None)
mcp_hub._cache.clear()
use_lazy_tools('on')
runnerless_tools, _ = discover()
check(
    'with no runner the scout is neither listed nor mentioned',
    'naota_scout' not in {tool['fn'] for tool in runnerless_tools}
    and all('naota_scout' not in tool.get('description', '') for tool in runnerless_tools),
)
config.read_settings = real_read_settings

if failures:
    raise SystemExit(f'{len(failures)} FAIL: ' + '; '.join(failures))
print('All green')
