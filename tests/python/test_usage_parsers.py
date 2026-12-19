"""usage_parsers: pure parsing, no I/O beyond the path it is handed. Run by hand:

    python tests/run.py usage_parsers

No pytest, no network. Exits non-zero when a check fails. The Codex part, which reads a file,
gets its own temp folder.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import json
import sys
import tempfile
from pathlib import Path

import usage_parsers as up  # noqa: E402

_fails = []


def check(name, cond):
    if cond:
        print('OK   ' + name)
    else:
        print('FAIL ' + name)
        _fails.append(name)


def claude(line, chat_sessions=()):
    return up.parse_claude_line(line, set(chat_sessions))


def spend(model, tokens_in=0, tokens_out=0, cache_read=0, cache_create=0):
    return {
        'model': model,
        'input': tokens_in,
        'output': tokens_out,
        'cache_read': cache_read,
        'cache_create': cache_create,
    }


def token_count(stamp, tokens_in, cached, tokens_out):
    totals = {
        'input_tokens': tokens_in,
        'cached_input_tokens': cached,
        'output_tokens': tokens_out,
        'total_tokens': tokens_in + tokens_out,
    }
    return {
        'timestamp': f'2026-07-05T{stamp}.000Z',
        'type': 'event_msg',
        'payload': {'type': 'token_count', 'info': {'total_token_usage': totals}},
    }


# --- parse_claude_line ---
# A real assistant line from sdk-cli with cache. 18:30 UTC is 01:30 (+7) on the NEXT day (the
# 30th), which catches a time zone slip.
STAMP = '2026-06-29T18:30:00.000Z'
OPUS = 'claude-opus-4-8'
bg_line = {
    'type': 'assistant',
    'entrypoint': 'sdk-cli',
    'isSidechain': False,
    'sessionId': 'sess-bg',
    'cwd': 'D:\\Project\\naota',
    'timestamp': STAMP,
    'message': {
        'model': OPUS,
        'usage': {
            'input_tokens': 10,
            'output_tokens': 300,
            'cache_read_input_tokens': 14447,
            'cache_creation_input_tokens': 18184,
        },
    },
}
row = claude(bg_line)
check('claude: provider=claude', bool(row) and row['provider'] == 'claude')
check('claude: source=naota (sdk)', row['source'] == 'naota')
check('claude: activity=background (session outside the chat set)', row['activity'] == 'background')
check(
    'claude: input and cache kept in full',
    (row['input'], row['cache_read'], row['cache_create']) == (10, 14447, 18184),
)
check('claude: output', row['output'] == 300)
check('claude: day moved to UTC+7 (next day)', row['day'] == '2026-06-30')
check('claude: project = basename of cwd', row['project'] == 'naota')
check('claude: model kept as is', row['model'] == OPUS)

check(
    'claude: activity=chat when the session is in the chat set',
    claude(bg_line, ['sess-bg'])['activity'] == 'chat',
)
check(
    'claude: activity=subagent when isSidechain (takes priority)',
    claude({**bg_line, 'isSidechain': True}, ['sess-bg'])['activity'] == 'subagent',
)
desktop = claude({**bg_line, 'entrypoint': 'claude-desktop'})
check('claude: desktop entrypoint -> source=manual', desktop['source'] == 'manual')
check('claude: manual -> activity=manual', desktop['activity'] == 'manual')

synthetic = {**bg_line, 'message': {'model': '<synthetic>', 'usage': {'input_tokens': 5}}}
check('claude: synthetic -> None', claude(synthetic) is None)
check('claude: non-assistant -> None', claude({'type': 'user'}) is None)
check(
    'claude: no usage -> None',
    claude({'type': 'assistant', 'message': {'model': OPUS}}) is None,
)
empty_usage = {
    'type': 'assistant',
    'entrypoint': 'sdk-cli',
    'timestamp': STAMP,
    'message': {'model': OPUS, 'usage': {'input_tokens': 0, 'output_tokens': 0}},
}
check('claude: 0 tokens -> None', claude(empty_usage) is None)


# --- parse_codex_file ---
rollout_rows = [
    {
        'timestamp': '2026-07-05T02:00:00.000Z',
        'type': 'session_meta',
        'payload': {'id': 'abc', 'cwd': 'D:\\Project\\Demo', 'model_provider': 'openai'},
    },
    {
        'timestamp': '2026-07-05T02:00:05.000Z',
        'type': 'turn_context',
        'payload': {'model': 'gpt-5.5'},
    },
    # token_count is CUMULATIVE: the LAST line is the session total, the lines are not summed.
    token_count('02:01:00', 1000, 200, 50),
    token_count('18:30:00', 3000, 800, 150),
]
work = Path(tempfile.mkdtemp(prefix='naota-codextest-'))
rollout = work / 'rollout-2026-07-05T02-00-00-abc.jsonl'
rollout.write_text('\n'.join(json.dumps(r) for r in rollout_rows), encoding='utf-8')

codex = up.parse_codex_file(str(rollout))
check('codex: provider=codex', bool(codex) and codex['provider'] == 'codex')
expected = [
    ('codex: session total = the last line (not summed)', 'output', 150),
    ('codex: fresh input = input - cached', 'input', 2200),
    ('codex: cache_read = cached', 'cache_read', 800),
    ('codex: cache_create = 0', 'cache_create', 0),
    ('codex: model from the payload', 'model', 'gpt-5.5'),
    ('codex: project from session_meta cwd', 'project', 'Demo'),
    ('codex: day in UTC+7 (18:30Z -> next day)', 'day', '2026-07-06'),
    ('codex: source=naota', 'source', 'naota'),
]
for label, field, value in expected:
    check(label, codex[field] == value)

no_counts = work / 'rollout-empty.jsonl'
no_counts.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'x'}}), encoding='utf-8')
check('codex: no token_count -> None', up.parse_codex_file(str(no_counts)) is None)


# --- estimate_cost and load_prices ---
opus_prices = {'claude-opus': {'in': 15.0, 'out': 75.0, 'cache_read': 1.5, 'cache_write': 18.75}}
million = 1_000_000
check(
    'cost: 1M of each kind on opus = 15+75+1.5+18.75',
    abs(up.estimate_cost(spend(OPUS, million, million, million, million), opus_prices) - 110.25)
    < 1e-6,
)
check(
    'cost: unmatched model -> 0',
    up.estimate_cost(spend('weird-model', 1000, 1000), opus_prices) == 0,
)

free_parts = {'out': 0, 'cache_read': 0, 'cache_write': 0}
prefix_prices = {'gpt': {'in': 1.0, **free_parts}, 'gpt-5': {'in': 2.0, **free_parts}}
check(
    'cost: LONGEST prefix wins (gpt-5, not gpt)',
    abs(up.estimate_cost(spend('gpt-5.5', million), prefix_prices) - 2.0) < 1e-6,
)

table = up.load_prices()
check(
    'cost: load_prices reads usage_pricing.json',
    isinstance(table, dict) and 'claude-opus' in table,
)


if _fails:
    print('\n%d FAIL' % len(_fails))
    sys.exit(1)
print('\nALL PASS')
