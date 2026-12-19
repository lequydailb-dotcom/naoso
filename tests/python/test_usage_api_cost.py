"""Usage costs for API turns: three old faults stay fixed.

DeepSeek turns run in the background were saved with cost 0.0, the "API" filter on the Usage
page could read 0, and team turns wrote no usage line at all.

    python tests/python/test_usage_api_cost.py

Runs on its own: NAOTA_STATE_DIR and the Claude/Codex log folders are temp folders. No network,
no model.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
import traceback
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_TMP = Path(tempfile.mkdtemp(prefix='naota-usage-cost-'))
STATE = _TMP / 'state'
for var, sub in (
    ('NAOTA_STATE_DIR', 'state'),
    ('NAOTA_CLAUDE_PROJECTS_DIR', 'claude'),
    ('NAOTA_CODEX_SESSIONS_DIR', 'codex'),
):
    os.environ[var] = str(_TMP / sub)
STATE.mkdir(parents=True, exist_ok=True)

import usage_index as ui  # noqa: E402
import usage_parsers as up  # noqa: E402
import usage_store as us  # noqa: E402

fails = []
EVENTS = STATE / 'usage-events.jsonl'


def check(name, cond, extra=''):
    if cond:
        print('ok   ' + name)
        return
    fails.append(name)
    print('FAIL ' + name + (f'  {str(extra)[:300]}' if extra else ''))


def lines():
    if not EVENTS.exists():
        return []
    rows = EVENTS.read_text(encoding='utf-8').splitlines()
    return [json.loads(row) for row in rows if row.strip()]


def newest():
    return lines()[-1]


def reset_events():
    if EVENTS.exists():
        EVENTS.unlink()


def api_kpi():
    return ui.summary(period='today', provider='api')['kpi']


PRICED_TURNS = [
    ('openrouter', 'deepseek/deepseek-r1'),
    ('groq', 'llama-3.3-70b-versatile'),
    ('gemini', 'gemini-2.5-flash'),
    ('openai', 'gpt-4o-mini'),
    ('anthropic-api', 'claude-sonnet-5'),
    ('openai-compat', 'gpt-4.1'),
    ('anthropic-compat', 'claude-haiku-4-5'),
]


def section_record():
    """record() prices every per-token API turn."""
    reset_events()
    table = up.load_prices()
    check(
        'price table has the id Naota sends to DeepSeek',
        up._khoa_gia('deepseek-flash', table) == 'deepseek-flash',
    )
    us.record('deepseek', 'deepseek-flash', 1_000_000, 1_000_000)
    row = newest()
    expected = table['deepseek-flash']['in'] + table['deepseek-flash']['out']
    check(
        'DeepSeek background turn: cost from the price table, not 0.0',
        row['cost'] and abs(row['cost'] - expected) < 1e-6,
        row,
    )

    for provider, model in PRICED_TURNS:
        us.record(provider, model, 1000, 1000)
        row = newest()
        check(f'{provider} turn gets a cost', (row['cost'] or 0) > 0, row)

    # (provider, model, tokens in, tokens out, reported cost, expected cost, label)
    cases = [
        (
            'deepseek',
            'mo-hinh-la-hoac',
            500,
            500,
            None,
            None,
            'per-token API model missing from the table: cost null (unknown), never a fake 0.0',
        ),
        (
            'openrouter',
            'deepseek/deepseek-r1:free',
            500,
            500,
            None,
            0.0,
            "OpenRouter ':free' model is known to cost 0",
        ),
        (
            'cli',
            'claude-sonnet-5',
            500,
            500,
            None,
            0.0,
            'plan-based Claude Code without a reported cost stays 0 (not priced as cash)',
        ),
        ('ollama-local', 'llama3', 500, 500, None, 0.0, 'local Ollama is free: cost 0'),
        (
            'deepseek',
            'deepseek-flash',
            10,
            10,
            0.5,
            0.5,
            'a cost the provider reported wins over the table',
        ),
    ]
    for provider, model, n_in, n_out, reported, expected, label in cases:
        extra = () if reported is None else (reported,)
        us.record(provider, model, n_in, n_out, *extra)
        row = newest()
        good = row['cost'] is None if expected is None else row['cost'] == expected
        check(label, good, row)

    today = us.summary()['today']['items']
    flash = next(
        (i for i in today if (i['provider'], i['model']) == ('deepseek', 'deepseek-flash')), {}
    )
    check(
        'usage.json (Telegram /usage) also carries the DeepSeek cost',
        flash.get('cost', 0) > 0.4,
        flash,
    )


def section_index():
    """The index files these lines under "API"."""
    ui.refresh()
    view = ui.summary(period='today', provider='api')
    kpi = view['kpi']
    check(
        'API filter: DeepSeek tokens and turns counted',
        kpi['tokens'] > 0 and kpi['turns'] >= 1,
        kpi,
    )
    check('API filter: estimated real cash is not $0', kpi['cost_est'] > 0, kpi)
    model_keys = {m['key'] for m in view['by_model']}
    check(
        'custom gateway lines (openai-compat / anthropic-compat) are counted under API',
        {'gpt-4.1', 'claude-haiku-4-5'} <= model_keys,
        model_keys,
    )
    providers = {p['key']: p for p in ui.summary(period='today')['by_provider']}
    check(
        'local Ollama has its own column, not API cash',
        'local' in providers and 'llama3' not in model_keys,
        list(providers),
    )


def section_isolation():
    """A broken Claude log no longer hides the API branch."""
    genuine = up.parse_claude_line

    def broken(*a, **k):
        raise ValueError('odd transcript line')

    transcript = _TMP / 'claude' / 'proj' / 's.jsonl'
    transcript.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        'type': 'assistant',
        'message': {
            'model': 'claude-sonnet-5',
            'usage': {'input_tokens': 5, 'output_tokens': 5},
        },
        'timestamp': '2026-10-22T01:00:00Z',
        'sessionId': 'x',
    }
    transcript.write_text(json.dumps(entry) + '\n', encoding='utf-8')
    turns_before = api_kpi()['turns']
    us.record('deepseek', 'deepseek-flash', 2000, 100)
    with patch.object(ui.up, 'parse_claude_line', broken):
        outcome = ui.refresh()
    turns_after = api_kpi()['turns']
    check(
        'Claude transcript scan crashes, API events are still ingested',
        turns_after == turns_before + 1,
        (turns_before, turns_after, outcome),
    )
    check('CANARY: the real parser is back', ui.up.parse_claude_line is genuine)


def tally(events):
    import team_runner as TR

    collector = TR.TextOnlyOutcome()
    for event in events:
        collector.note(event)
    return collector.result()


def section_outcome():
    """Team turns add up their own token counts."""
    got = tally(
        [{'type': 'final', 'content': 'Xong', 'tokens_in': 120, 'tokens_out': 30, 'cost_usd': 0.01}]
    )
    check(
        'Claude/Codex team turn: tokens and cost read from the final event',
        (got['tokens_in'], got['tokens_out'], got.get('cost_usd')) == (120, 30, 0.01),
        got,
    )
    got = tally(
        [
            {'type': 'usage', 'input': 100, 'output': 10},
            {'type': 'usage', 'input': 50, 'output': 5},
            {'type': 'final', 'content': 'Xong'},
        ]
    )
    check(
        'API team turn: per-call usage events are added up',
        (got['tokens_in'], got['tokens_out']) == (150, 15),
        got,
    )
    got = tally(
        [
            {'type': 'usage', 'input_tokens': 7, 'output_tokens': 3},
            {'type': 'final', 'content': 'Xong', 'tokens_in': 999},
        ]
    )
    check(
        "CANARY: a usage event wins over the final's figure (no double count)",
        got['tokens_in'] == 7,
        got,
    )


class FakeEngine:
    model = 'claude-sonnet-5'

    def is_available(self):
        return True

    async def query(self, prompt):
        yield {'type': 'text', 'content': 'Hi'}
        yield {
            'type': 'final',
            'content': 'Proposal ready',
            'tokens_in': 4321,
            'tokens_out': 210,
            'cost_usd': 0.02,
        }


def section_team():
    """A team turn writes exactly one usage line, an API team turn none extra."""
    os.environ.setdefault('NAOTA_NO_REAL_TEAM_ENGINE', '1')
    import main
    import team_engine

    def build(spec, base, tag, settings=None, **_kw):
        return FakeEngine()

    agent = {
        'slug': 'one',
        'name': 'One',
        'system': 'You are One.',
        'model': '',
        'model_provider': '',
    }
    team = {'brain_id': str(_TMP / 'brain'), 'team_id': 'tm-usage-1', 'session_id': ''}
    reset_events()
    with (
        patch.object(main, '_team_agent_info', return_value=agent),
        patch.multiple(main.team_engine, build=build, build_tools=build),
    ):
        provider, model, run = main._team_engine_for(team, 'agent-one', 'member')
        calls = []

        async def engine_started(*a):
            calls.append(a)

        job = {
            'team_id': team['team_id'],
            'turn_id': 'turn-1',
            'system': 'sys',
            'prompt': 'Write',
            'tool_turn': False,
            'engine_started': engine_started,
        }
        result = asyncio.run(run(job))
    written = lines()
    check('team turn writes one usage line', len(written) == 1, written)
    if written:
        first = written[0]
        check(
            'team usage line: Claude provider, real tokens',
            first['provider'] == provider and (first['in'], first['out']) == (4321, 210),
            first,
        )
    check(
        'team turn result carries tokens and cost for the team ledger',
        (result['tokens_in'], result['tokens_out'], result.get('cost_usd')) == (4321, 210, 0.02),
        result,
    )

    reset_events()
    spent = SimpleNamespace(tokens_in=10, tokens_out=5, cost_usd=None)
    main._team_record_usage('deepseek', 'deepseek-flash', spent)
    check(
        'CANARY: API team turns are not recorded twice (the API engine records them itself)',
        lines() == [],
    )
    check('CANARY: team_engine still the real module object', team_engine is main.team_engine)


SECTIONS = {
    'record': section_record,
    'index': section_index,
    'isolation': section_isolation,
    'outcome': section_outcome,
    'team': section_team,
}
for label, section in SECTIONS.items():
    try:
        section()
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        check(f'{label} section ran to the end', False, f'{type(exc).__name__}: {exc}')

verdict = 'FAIL' if fails else 'PASS'
print(f'\n{verdict} - test_usage_api_cost: {len(fails)} failed')
raise SystemExit(1 if fails else 0)
