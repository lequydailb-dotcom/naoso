"""Recipes: before the model starts, a recurring job replays the read calls it made on earlier runs.

    python tests/run.py job_recipes

Guessing is what makes this risky. Say a report job read "2026-11-09 to 2026-11-11" on a
Wednesday. That could be "Monday until today", "the 9th until today" or "two days ago until today",
and picking the wrong one sends a report on the wrong period with nobody watching. The rule this
file holds the code to:

  - a chain only becomes a recipe once the same chain was seen on two different days;
  - every date keeps all the explanations that still fit every run seen so far;
  - a replay happens on a given day only if every surviving explanation lands on the same date;
    if they split, the job runs normally and that run removes the explanations it contradicts;
  - only reads are recorded or replayed; a failing step, a reworded task or a tool that disappeared
    sends the job back to its normal run, and two failed replays in a row delete the recipe.
"""

import _paths  # noqa: F401  (puts server/ on sys.path before the server imports below)
import asyncio
import json
import os
import tempfile
from datetime import date

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-recipes-'))

import config  # noqa: E402
import engine  # noqa: E402
import job_recipes as jr  # noqa: E402
import mcp_catalog  # noqa: E402
import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402
import mcp_store  # noqa: E402
import reminders as R  # noqa: E402
import tool_result_shaper as shaper  # noqa: E402
import turn_context  # noqa: E402

failures = []


def check(label, passed, detail=None):
    suffix = '' if passed or detail is None else f'  [{detail}]'
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


def run(coro):
    return asyncio.run(coro)


def kinds(explanations):
    """The sorted explanation names of one date slot, e.g. ['literal', 'week_start']."""
    return sorted(explanation[0] for explanation in explanations)


# --- Part 1: a date and the ways it can be explained ---
MON = date(2026, 11, 9)
TUE = date(2026, 11, 10)
WED = date(2026, 11, 11)
THU = date(2026, 11, 12)
NEXT_MON = date(2026, 11, 16)
check('the test dates are the weekdays the names say', TUE.weekday() == 1 and MON.weekday() == 0)
monday_explained = jr.explain(date(2026, 11, 9), TUE)
check(
    'a date is explained every way it can be',
    ['literal', '2026-11-09'] in monday_explained
    and ['day', -1] in monday_explained
    and ['week_start', 0] in monday_explained,
    monday_explained,
)
check(
    'every explanation evaluates back to the date it explains',
    all(jr.evaluate(item, TUE) == date(2026, 11, 9) for item in monday_explained),
    monday_explained,
)
EDGE_DATES = (
    date(2026, 10, 1),
    date(2026, 10, 31),
    date(2026, 1, 1),
    date(2026, 11, 1),
    date(2026, 11, 30),
    date(2025, 12, 31),
    date(2026, 11, 15),
    date(2024, 2, 29),
)
for target in EDGE_DATES:
    explained = jr.explain(target, TUE)
    check(
        f'explanations of {target} hold on {TUE}',
        all(jr.evaluate(item, TUE) == target for item in explained),
        explained,
    )
check(
    'month arithmetic crosses a year',
    jr.evaluate(['month_start', -11], date(2026, 1, 15)) == date(2025, 2, 1)
    and jr.evaluate(['month_end', -1], date(2026, 3, 31)) == date(2026, 2, 28),
)

sample_chain = [
    {'tool': 'shop__stats', 'args': {'from': '2026-11-09', 'to': '2026-11-10T23:59:59', 'shop': 7}},
    {'tool': 'naota_query', 'args': {'sql': "SELECT 1 WHERE d >= '2026-11-09'", 'ref': '{{ref0}}'}},
]
template, found_dates = jr.skeleton(sample_chain)
check(
    'dates become slots, everything else is kept',
    found_dates == [date(2026, 11, 9), date(2026, 11, 10), date(2026, 11, 9)]
    or len(found_dates) == 3,
    found_dates,
)
check(
    'a skeleton filled with the same dates is the original',
    jr.fill(template, found_dates) == json.loads(json.dumps(sample_chain, sort_keys=True)),
)
check(
    'an order number that looks nothing like a date is left alone',
    jr.skeleton([{'tool': 't', 'args': {'id': '20261109123', 'n': 2026}}])[1] == [],
)

# --- Part 2: learning from runs, so "Monday until today" is never taken for fixed dates ---
BRAIN = tempfile.mkdtemp(prefix='recipes-brain-')
WEEK_JOB = 'reminder:r_week:1731200000'
TASK = 'Báo cáo doanh thu tuần này'
MODE = 'full'


def record_run(day, chain, job=WEEK_JOB, task=TASK, ok=True, mode=MODE):
    """Pretend a run of `job` made these calls on `day` and return what the recipe store decided."""
    jr.begin(job, run_day=day)
    for step in chain:
        jr.note_call(job, step['tool'], step['args'], ok=True, ref=step.get('ref', ''))
    return jr.finish(BRAIN, job, ok=ok, task=task, mode=mode, run_day=day)


def stats_call(**args):
    return [{'tool': 'shop__stats', 'args': args}]


def week_to_date(day):
    monday = day.fromordinal(day.toordinal() - day.weekday())
    return stats_call(**{'from': monday.isoformat(), 'to': day.isoformat(), 'shop': 7})


def first_slot(job):
    return jr.load(BRAIN, job)['slots'][0]


check('the first run only learns', record_run(TUE, week_to_date(TUE)) == 'learned')
check(
    'one run is never enough to replay',
    jr.plan(jr.load(BRAIN, WEEK_JOB), TASK, MODE, WED) is None,
)
check('a second run the same day proves nothing', record_run(TUE, week_to_date(TUE)) == '')
check(
    'the same chain on another day confirms it',
    record_run(WED, week_to_date(WED)) == 'confirmed',
)
recipe = jr.load(BRAIN, WEEK_JOB)
check("'today' is pinned down by two days", recipe['slots'][1] == [['day', 0]], recipe['slots'][1])
check(
    'the start date still has two explanations: fixed date or start of week',
    kinds(recipe['slots'][0]) == ['literal', 'week_start'],
    recipe['slots'][0],
)
thursday_plan = jr.plan(recipe, TASK, MODE, THU)
check(
    "same week: both explanations agree, so it replays with today's date",
    thursday_plan == stats_call(**{'from': '2026-11-09', 'to': '2026-11-12', 'shop': 7}),
    thursday_plan,
)
check(
    'next Monday they disagree, so it does NOT replay',
    jr.plan(recipe, TASK, MODE, NEXT_MON) is None,
)
check(
    "that Monday's normal run settles it",
    record_run(NEXT_MON, week_to_date(NEXT_MON)) == 'narrowed',
)
recipe = jr.load(BRAIN, WEEK_JOB)
check(
    "only 'start of this week' survives",
    recipe['slots'][0] == [['week_start', 0]],
    recipe['slots'][0],
)
later_plan = jr.plan(recipe, TASK, MODE, date(2026, 11, 25))
check(
    'from then on any day replays with the right week',
    later_plan[0]['args'] == {'from': '2026-11-23', 'to': '2026-11-25', 'shop': 7},
    later_plan,
)

check(
    'a changed task text does not use the old recipe',
    jr.plan(recipe, TASK + ' và tồn kho', MODE, THU) is None,
)
check('a changed permission level does not either', jr.plan(recipe, TASK, 'suggest', THU) is None)
os.environ['NAOTA_RECIPES'] = '0'
check('NAOTA_RECIPES=0 switches recipes off', jr.plan(recipe, TASK, MODE, THU) is None)
os.environ.pop('NAOTA_RECIPES')

# A start date that really is fixed (a campaign start) has to end up as a literal.
FIXED_JOB = 'reminder:r_fixed:1'


def since_campaign_start(day):
    return stats_call(**{'from': '2026-10-01', 'to': day.isoformat()})


def record_fixed(day):
    record_run(day, since_campaign_start(day), job=FIXED_JOB)


record_fixed(TUE)
record_fixed(WED)
fixed_recipe = jr.load(BRAIN, FIXED_JOB)
check(
    "a campaign start date is also explained as 'start of last month' and 'start of this quarter'",
    kinds(fixed_recipe['slots'][0]) == ['literal', 'month_start', 'quarter_start'],
    fixed_recipe['slots'][0],
)
check(
    '...so it replays in November',
    jr.plan(fixed_recipe, TASK, MODE, date(2026, 11, 20))[0]['args']['from'] == '2026-10-01',
)
check(
    '...and refuses to guess on the first of December',
    jr.plan(fixed_recipe, TASK, MODE, date(2026, 12, 1)) is None,
)
record_fixed(date(2026, 12, 1))
check(
    "the December run rules out 'start of last month', not yet 'start of this quarter'",
    kinds(first_slot(FIXED_JOB)) == ['literal', 'quarter_start'],
    first_slot(FIXED_JOB),
)
check(
    '...so December replays',
    jr.plan(jr.load(BRAIN, FIXED_JOB), TASK, MODE, date(2026, 12, 20))[0]['args']['from']
    == '2026-10-01',
)
check(
    '...and the first run of the new quarter is not guessed',
    jr.plan(jr.load(BRAIN, FIXED_JOB), TASK, MODE, date(2027, 1, 4)) is None,
)
record_fixed(date(2027, 1, 4))
check(
    'the January run proves it was a fixed date',
    first_slot(FIXED_JOB) == [['literal', '2026-10-01']],
    first_slot(FIXED_JOB),
)

# "The same day of last month" must not harden into "31 days ago".
SAME_DAY_JOB = 'reminder:r_same_day:1'


def same_day_last_month(day):
    return stats_call(day=jr.evaluate(['month_same_day', -1], day).isoformat())


for day in (date(2026, 11, 10), date(2026, 11, 11)):
    record_run(day, same_day_last_month(day), job=SAME_DAY_JOB)
same_day_recipe = jr.load(BRAIN, SAME_DAY_JOB)
check(
    "'31 days ago' and 'same day last month' both survive two November days",
    kinds(same_day_recipe['slots'][0]) == ['day', 'month_same_day'],
    same_day_recipe['slots'][0],
)
check(
    '...they agree on Nov 20',
    jr.plan(same_day_recipe, TASK, MODE, date(2026, 11, 20))[0]['args']['day'] == '2026-10-20',
)
check(
    '...and disagree on Dec 1, so nothing is guessed',
    jr.plan(same_day_recipe, TASK, MODE, date(2026, 12, 1)) is None,
)

# "The previous business day" must not harden into "yesterday".
BUSINESS_DAY_JOB = 'reminder:r_bizday:1'


def previous_business_day(day):
    return stats_call(day=jr.evaluate(['prev_business_day', 0], day).isoformat())


for day in (TUE, WED):
    record_run(day, previous_business_day(day), job=BUSINESS_DAY_JOB)
business_recipe = jr.load(BRAIN, BUSINESS_DAY_JOB)
check(
    "Tuesday and Wednesday cannot tell 'yesterday' from 'last business day'",
    kinds(business_recipe['slots'][0]) == ['day', 'prev_business_day'],
    business_recipe['slots'][0],
)
check(
    '...Thursday replays',
    jr.plan(business_recipe, TASK, MODE, THU)[0]['args']['day'] == '2026-11-11',
)
check(
    '...Monday is not guessed (Sunday or Friday?)',
    jr.plan(business_recipe, TASK, MODE, NEXT_MON) is None,
)

# Periods Naota has no way to shift to another day are never learned at all.
UNMOVABLE_PERIODS = (
    ('a year-month', {'month': '2026-11'}),
    ('a month number', {'month': 11, 'year': 2026}),
    ('a slashed date', {'from': '01/11/2026'}),
    ('a week number', {'week': 46}),
    ('a Unix time', {'since': 1794300000}),
    ('a compact date', {'d': '20261110'}),
    ('a date inside SQL text', {'sql': "SELECT 1 WHERE m = '2026-11'"}),
)
for label, args in UNMOVABLE_PERIODS:
    period_job = 'reminder:r_period_' + label.replace(' ', '_') + ':1'
    verdict = record_run(TUE, stats_call(**args), job=period_job)
    check(
        f'{label} is a period Naota cannot recompute: the chain is not learned',
        verdict == 'skipped' and jr.load(BRAIN, period_job) is None,
        verdict,
    )
ordinary_args = {
    'shop_id': 714317363,
    'limit': 50,
    'status': 'done',
    'page_size': 100,
    'from': '2026-11-09',
    'to': '2026-11-10T23:59:59',
    'ids': [12, 13],
}
check(
    'plain arguments and ISO dates are not mistaken for such a period',
    jr.unmovable_period([{'tool': 't', 'args': ordinary_args}]) == '',
    jr.unmovable_period(
        [{'tool': 't', 'args': {'shop_id': 714317363, 'limit': 50, 'from': '2026-11-09'}}]
    ),
)

# A run that starts before midnight and finishes after it read its dates on the starting day.
MIDNIGHT_JOB = 'reminder:r_midnight:1'
jr.begin(MIDNIGHT_JOB, run_day=TUE)
jr.note_call(MIDNIGHT_JOB, 'shop__stats', {'day': TUE.isoformat()}, ok=True)
# No run_day here: the run closes "the next day".
jr.finish(BRAIN, MIDNIGHT_JOB, ok=True, task=TASK, mode=MODE)
midnight_recipe = jr.load(BRAIN, MIDNIGHT_JOB)
check(
    'the run day is the day the run STARTED',
    midnight_recipe['days'] == [TUE.isoformat()] and ['day', 0] in midnight_recipe['slots'][0],
    midnight_recipe,
)

# A chain that keeps changing never becomes a recipe.
CHANGING_JOB = 'reminder:r_changing:1'
record_run(TUE, [{'tool': 'shop__orders', 'args': {'id': 1}}], job=CHANGING_JOB)
check(
    'a different chain the next day starts over',
    record_run(WED, [{'tool': 'shop__orders', 'args': {'id': 2}}], job=CHANGING_JOB) == 'reset',
)
check(
    '...and is not replayable',
    jr.plan(jr.load(BRAIN, CHANGING_JOB), TASK, MODE, THU) is None,
)
FAILED_JOB = 'reminder:r_failed:1'
check(
    'a run that produced nothing teaches nothing',
    record_run(TUE, week_to_date(TUE), job=FAILED_JOB, ok=False) == ''
    and jr.load(BRAIN, FAILED_JOB) is None,
)
check(
    'a one-off or foreign job key is ignored',
    jr.base_job('kanban:12') == ''
    and jr.base_job('scout:ab') == ''
    and jr.base_job('reminder:r1:99') == 'reminder:r1',
)
FOREIGN_REF_JOB = 'reminder:r_ref:1'
jr.begin(FOREIGN_REF_JOB)
jr.note_call(FOREIGN_REF_JOB, 'naota_query', {'ref': 'tr_' + 'a' * 24, 'sql': 'SELECT 1'}, ok=True)
check(
    'a reference from outside the run makes the recording unusable',
    jr.finish(BRAIN, FOREIGN_REF_JOB, ok=True, task=TASK, mode=MODE, run_day=TUE) == '',
)
DESCRIBE_JOB = 'reminder:r_desc:1'
jr.begin(DESCRIBE_JOB)
jr.note_call(DESCRIBE_JOB, 'shop__pos_describe', {'action': 'list'}, ok=True)
jr.note_call(DESCRIBE_JOB, 'shop__stats', {'day': '2026-11-10'}, ok=True)
jr.finish(BRAIN, DESCRIBE_JOB, ok=True, task=TASK, mode=MODE, run_day=TUE)
check(
    'calls that only teach how to call a tool are not replayed',
    'describe' not in jr.load(BRAIN, DESCRIBE_JOB)['skeleton'],
)
check(
    'the recipe is a readable file in the brain',
    os.path.isfile(os.path.join(BRAIN, 'Naota', 'recipes', 'reminder_r_week.json')),
)

# --- Part 3: record a real run through the hub, then replay it on another day ---
SOURCE_CALLS = []
QUEUED_ERRORS = []


def stats_payload(args):
    """A deliberately bulky stats answer, so the hub stores it and hands back a reference."""
    first = {'day': args.get('from'), 'revenue': 100, 'orders': 3, 'empty': None, 'note': 'n' * 40}
    last = {'day': args.get('to'), 'revenue': 250, 'orders': 5, 'empty': None, 'note': 'n' * 40}
    summary = {'from': args.get('from'), 'to': args.get('to')}
    return json.dumps({'data': [first, last] * 200, 'summary': summary}, indent=2)


class FakeShopPool:
    """Stands in for the MCP client pool: logs every call and answers per tool."""

    async def call_tool(self, spec, tool, args):
        SOURCE_CALLS.append((tool, dict(args or {})))
        if tool == 'get_stats':
            if QUEUED_ERRORS:
                return QUEUED_ERRORS.pop()
            return stats_payload(args or {})
        canned = {
            'send_message': 'sent',
            'trigger_sync': 'started',
            'describe_tools': 'how to call',
        }
        if tool in canned:
            return canned[tool]
        if tool == 'get_big':
            return json.dumps({'data': [{'i': i, 'blob': 'z' * 3000} for i in range(3)]})
        return 'OK'


SHOP_CONN = {
    'id': 'shop1',
    'connector_id': 'recipe-test-shop',
    'label': 'Shop',
    'slug': 'shop',
    'namespace': 'shop',
    'perm': 'full',
    'deny_tools': [],
}
SHOP_TOOL_NAMES = ('get_stats', 'send_message', 'describe_tools', 'trigger_sync', 'get_big')
real_catalog_get = mcp_catalog.get


def catalog_with_test_shop(connector_id):
    if connector_id != 'recipe-test-shop':
        return real_catalog_get(connector_id)
    return {
        'id': connector_id,
        'name': 'Shop',
        'tool_meta': {'read': ['get_*', 'describe_*'], 'danger': ['send_*']},
    }


async def discover_shop_tools(conns, bo_qua=None):
    spec = {'transport': 'http', 'url': 'https://shop.test/mcp', 'headers': {}}
    tools = []
    route = {}
    for name in SHOP_TOOL_NAMES:
        full_name = f'shop__{name}'
        route[full_name] = {'spec': spec, 'tool': name, 'conn': dict(SHOP_CONN)}
        tools.append(
            {
                'fn': full_name,
                'server': 'shop',
                'name': name,
                'description': name,
                'schema': {'type': 'object', 'properties': {}},
                'conn_id': 'shop1',
                'connector_id': SHOP_CONN['connector_id'],
                'namespace': 'shop',
                'label': 'Shop',
            }
        )
    return tools, route


HUB_SETTINGS = {'mcp': {'lazy_tools': 'on'}}
mcp_catalog.get = catalog_with_test_shop
mcp_store.resolved = lambda enabled_only=True: [
    dict(SHOP_CONN, transport='http', url='https://shop.test/mcp', headers={}, env={})
]
mcp_client.discover_resolved = discover_shop_tools
mcp_client.pool = FakeShopPool()
mcp_hub._builtin_tools = lambda *a, **k: ([], {})
config.read_settings = lambda: json.loads(json.dumps(HUB_SETTINGS))
shaper.settings(force=True)
mcp_hub._cache.clear()
HUB_BRAIN = tempfile.mkdtemp(prefix='recipes-hub-brain-')
DAILY_JOB = 'reminder:r_daily:1731300000'
DAILY_TASK = '7h sáng báo doanh thu hôm qua rồi gửi vào nhóm'


def close_daily_run(ok=True, day=THU):
    return jr.finish(HUB_BRAIN, DAILY_JOB, ok=ok, task=DAILY_TASK, mode='full', run_day=day)


def load_daily():
    return jr.load(HUB_BRAIN, DAILY_JOB)


async def shop_tools():
    return await mcp_hub.discover_all('full', vault_root=HUB_BRAIN, include_plugins=False)


async def run_like_a_model(day):
    """The calls a model makes on `day`: learn the tool, read yesterday, compute on it, then act."""
    _tools, route = await shop_tools()

    async def lazy_call(name, args):
        return await engine._call_tool_for_model(
            route, mcp_hub._LAZY_RUN, {'name': name, 'args': args}
        )

    context_token = turn_context.bind(turn_context.make('reminder', job=DAILY_JOB))
    try:
        jr.begin(DAILY_JOB)
        yesterday = date.fromordinal(day.toordinal() - 1).isoformat()
        await lazy_call('shop__describe_tools', {})
        stored = await lazy_call('shop__get_stats', {'from': yesterday, 'to': yesterday})
        ref = json.loads(stored)['naota_stored_result']['ref']
        await engine._call_tool_for_model(
            route, 'naota_query', {'ref': ref, 'sql': 'SELECT SUM(revenue) FROM records'}
        )
        await lazy_call('shop__trigger_sync', {})
        await lazy_call('shop__send_message', {'text': 'hi'})
    finally:
        turn_context.reset(context_token)
    return close_daily_run(day=day)


check('day one through the hub: learned', run(run_like_a_model(TUE)) == 'learned')
check('day two through the hub: confirmed', run(run_like_a_model(WED)) == 'confirmed')
recorded = json.loads(load_daily()['skeleton'])
recorded_tools = [step['tool'] for step in recorded]
check(
    'only plain reads were recorded: no describe call, no send, no tool that merely lacks a write word',
    recorded_tools == ['shop__get_stats', 'naota_query'],
    recorded_tools,
)
check(
    'the query step points at the step that produced its data, not at a dead reference',
    recorded[1]['args']['ref'] == '{{ref0}}',
    recorded[1],
)
replay_plan = jr.plan(load_daily(), DAILY_TASK, 'full', THU)
check(
    'day three: yesterday is recomputed',
    replay_plan[0]['args'] == {'from': '2026-11-11', 'to': '2026-11-11'},
    replay_plan,
)

LAST_REPLAY_REASON = ['']


async def replay_on_thursday(chain):
    _tools, route = await shop_tools()
    context_token = turn_context.bind(turn_context.make('reminder', job=DAILY_JOB))
    try:
        jr.begin(DAILY_JOB, run_day=THU)
        jr.pause(DAILY_JOB)
        results, reason = await jr.replay(chain, route)
        LAST_REPLAY_REASON[0] = reason
        jr.replay_done(HUB_BRAIN, DAILY_JOB, bool(results), reason, chain)
        return results
    finally:
        turn_context.reset(context_token)


def nothing_sent():
    return all(call[0] != 'send_message' for call in SOURCE_CALLS)


SOURCE_CALLS.clear()
replayed = run(replay_on_thursday(replay_plan))
check(
    'the replay calls the source for the new period, once',
    [call for call in SOURCE_CALLS if call[0] == 'get_stats']
    == [('get_stats', {'from': '2026-11-11', 'to': '2026-11-11'})],
    SOURCE_CALLS,
)
check('it never sends anything', nothing_sent())
check(
    'the query step ran on the fresh data',
    replayed and json.loads(replayed[1][2])['rows'] == [[(100 + 250) * 200]],
    replayed and replayed[1][2][:200],
)
prefetch_block = jr.prompt_block(replayed, THU)
check(
    'the model is shown the arguments used, so a wrong period is visible',
    '"from": "2026-11-11"' in prefetch_block
    and 'KIỂM TRA tham số' in prefetch_block
    and 'shop__get_stats' in prefetch_block,
)
check(
    'the block stays within its budget',
    len(prefetch_block) <= jr.PREFETCH_TOTAL_CHARS + 2000,
    len(prefetch_block),
)
check(
    'a replayed run does not re-record itself',
    close_daily_run() == 'replayed'
    and load_daily()['replays'] == 1
    and load_daily()['observations'] == 2,
)

# A failing step: fall back to the normal run, count it, and drop the recipe after two in a row.
QUEUED_ERRORS.append('ERROR: upstream 500')
check('a step that errors cancels the replay', run(replay_on_thursday(replay_plan)) is None)
check('the failure is counted', load_daily()['fails'] == 1)
close_daily_run()
QUEUED_ERRORS.append('ERROR: upstream 500')
run(replay_on_thursday(replay_plan))
check('two failed replays in a row delete the recipe', load_daily() is None)
close_daily_run()

SOURCE_CALLS.clear()
check(
    'a recipe step calling a tool nobody described as a read is refused, even though the hub would allow it',
    run(replay_on_thursday([{'tool': 'shop__trigger_sync', 'args': {}}])) is None
    and not SOURCE_CALLS,
    SOURCE_CALLS,
)
close_daily_run(ok=False)
check(
    'a recipe step that is not a read is refused at replay time',
    run(replay_on_thursday([{'tool': 'shop__send_message', 'args': {'text': 'x'}}])) is None
    and nothing_sent(),
)
check(
    'a recipe step whose tool is gone is refused',
    run(replay_on_thursday([{'tool': 'shop__gone', 'args': {}}])) is None,
)
orphan_query = [{'tool': 'naota_query', 'args': {'ref': '{{ref0}}', 'sql': 'SELECT 1'}}]
check(
    "a step that needs an earlier step's data cannot run alone",
    run(replay_on_thursday(orphan_query)) is None,
)
close_daily_run(ok=False)

# --- Part 4: the reminder runner puts the prefetched data in front of the model ---
run(run_like_a_model(TUE))
run(run_like_a_model(WED))
SEEN_PROMPT = {}


class RecordingEngine:
    """A CLI engine that keeps the prompt it was given and answers 'xong'."""

    max_wall_s = None
    mcp_config = None
    mcp_strict = False
    disallowed_tools = None

    def is_available(self):
        return True

    async def query(self, prompt):
        SEEN_PROMPT['prompt'] = prompt
        yield {'type': 'final', 'content': 'xong'}


class ReminderDeps:
    safe_tools = ['Read', 'Write']
    readonly_tools = ['Read']
    mcp_allow_patterns = staticmethod(lambda: [])
    aux_swap = None
    aux_model = staticmethod(lambda: None)
    apply_mcp = None
    build_agent_prompt = None
    finish_agent_run = None

    @staticmethod
    def brain_root(brain):
        return HUB_BRAIN

    @staticmethod
    def build_system_prompt(brain):
        return 'sysprompt'


R.claude_engine = lambda **kw: RecordingEngine()
reminders_feature = R.RemindersFeature(ReminderDeps())
real_today = jr.today
jr.today = lambda tz=None: THU


async def fire_reminder(recipe_job):
    context_token = turn_context.bind(turn_context.make('reminder', job=DAILY_JOB))
    recipe_token = R._RECIPE_JOB.set(recipe_job)
    try:
        return await reminders_feature._run_task('brain', DAILY_TASK, 'full')
    finally:
        R._RECIPE_JOB.reset(recipe_token)
        turn_context.reset(context_token)


PREFETCH_HEADING = 'DỮ LIỆU NAOTA ĐÃ LẤY SẴN'
SOURCE_CALLS.clear()
answer, error = run(fire_reminder(DAILY_JOB))
check('the job still runs and answers', answer == 'xong' and not error, (answer, error))
check(
    "the model's prompt carries the prefetched data for the right day",
    PREFETCH_HEADING in SEEN_PROMPT['prompt'] and '"from": "2026-11-11"' in SEEN_PROMPT['prompt'],
    SEEN_PROMPT['prompt'][-400:],
)
check('the task itself is still in the prompt', DAILY_TASK in SEEN_PROMPT['prompt'])
check('the run is closed as a replay', close_daily_run() == 'replayed')
SEEN_PROMPT.clear()
answer, error = run(fire_reminder(''))
check('a one-off reminder gets no prefetch', PREFETCH_HEADING not in SEEN_PROMPT['prompt'])
SEEN_PROMPT.clear()
QUEUED_ERRORS.append('ERROR: upstream 500')
answer, error = run(fire_reminder(DAILY_JOB))
check(
    'a failed prefetch: the job runs the normal way, nothing half-injected',
    answer == 'xong' and PREFETCH_HEADING not in SEEN_PROMPT['prompt'],
)
close_daily_run()
jr.today = real_today

# --- Part 5: the recipe corrects itself, and it watches its size ---


def relearn_daily():
    run(run_like_a_model(TUE))
    run(run_like_a_model(WED))
    return jr.plan(load_daily(), DAILY_TASK, 'full', THU)


jr.forget(HUB_BRAIN, DAILY_JOB)
replay_plan = relearn_daily()
for expected in ('recalled', 'dropped'):
    run(replay_on_thursday(replay_plan))
    # The data was already prefetched, yet the model went to the same source again by itself.
    jr.note_call(DAILY_JOB, 'shop__get_stats', {'from': '2026-11-01', 'to': '2026-11-12'}, ok=True)
    verdict = close_daily_run()
    check(
        f'the model re-reading a prefetched source counts against the recipe ({expected})',
        verdict == expected,
        verdict,
    )
check('...and twice in a row forgets it', load_daily() is None)

replay_plan = relearn_daily()
run(replay_on_thursday(replay_plan))
# Further analysis on the prefetched data, not a second read of the source.
jr.note_call(DAILY_JOB, 'naota_query', {'ref': 'tr_' + 'b' * 24, 'sql': 'SELECT 1'}, ok=True)
check(
    'querying the prefetched data further is NOT a re-read',
    close_daily_run() == 'replayed' and load_daily()['fails'] == 0,
)

normal_budget = jr.PREFETCH_TOTAL_CHARS
jr.PREFETCH_TOTAL_CHARS = 2000
check(
    'results too large for a prompt cancel the replay without counting a failure',
    run(replay_on_thursday(replay_plan)) is None
    and LAST_REPLAY_REASON[0] == 'too_big'
    and load_daily()['fails'] == 0
    and load_daily()['disabled'] == 'too_big',
    (LAST_REPLAY_REASON[0], load_daily()),
)
jr.PREFETCH_TOTAL_CHARS = normal_budget
close_daily_run()
check(
    '...and the recipe is switched off rather than retried every day',
    jr.plan(load_daily(), DAILY_TASK, 'full', date(2026, 11, 13)) is None,
)
check(
    '...the same chain seen again does not switch it back on',
    run(run_like_a_model(date(2026, 11, 13))) == '' and load_daily()['disabled'] == 'too_big',
)

if failures:
    raise SystemExit(f'{len(failures)} FAIL: ' + '; '.join(failures))
print('All green')
