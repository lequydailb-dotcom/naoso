"""The "waste" block on the Usage page: Claude Code input tokens that bought nothing, by cause.

    python tests/run.py usage_waste      (no network)

What stays pinned:
1. usage_waste.classify calls a big cache write after an idle hour cold and one after a model
   change a switch, and counts nothing else: not normal growth, not the first request, not a
   sub-agent, not a request outside the period.
2. The real path (Claude transcript, then usage_index.refresh, then summary) carries the
   block, and insights warn once cold rebuilds pass the threshold.
3. The Usage page renders the block from i18n keys present in both languages.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import sys
import tempfile
from datetime import date
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix='naota-waste-'))
for var, sub in (
    ('NAOTA_STATE_DIR', 'state'),
    ('NAOTA_CLAUDE_PROJECTS_DIR', 'claude'),
    ('NAOTA_CODEX_SESSIONS_DIR', 'codex'),
):
    os.environ[var] = str(_TMP / sub)
(_TMP / 'state').mkdir(parents=True, exist_ok=True)

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import usage_waste as uw  # noqa: E402

fails = []
DASHES = ('\u2014', '\u2013')


def check(name, cond, extra=''):
    if cond:
        print('ok   ' + name)
        return
    fails.append(name)
    print('FAIL ' + name + (f'  [{extra}]' if extra else ''))


def no_dash(text):
    return not any(d in text for d in DASHES)


OPUS = 'claude-opus-5-5'
SONNET = 'claude-sonnet-5-5'


def req(ts, write=0, read=0, inp=10, model=OPUS, sid='S', day='2026-07-10', activity='chat'):
    """One request row the way usage_index hands it to classify."""
    return dict(
        ts=ts,
        day=day,
        model=model,
        session_id=sid,
        activity=activity,
        input=inp,
        cache_read=read,
        cache_create=write,
    )


HOUR = 3600
START = 1_780_000_000
later = START + 2 * HOUR

# --- 1. classify ---
out = uw.classify(
    [
        req(START, write=80_000),  # the first request is never a rebuild
        req(START + 60, write=3_000, read=80_000),  # normal growth
        req(later, write=90_000),  # two idle hours: cold
        req(later + 30, write=95_000, model=SONNET),  # model changed: switch
        req(later + 60, write=1_000, read=95_000, model=SONNET),
    ]
)
check(
    'first request is not a rebuild, growth is not either',
    out['cold']['count'] == 1 and out['model_switch']['count'] == 1,
    str(out),
)
check('cold tokens are the cache write', out['cold']['tokens'] == 90_000)
check('switch tokens are the cache write', out['model_switch']['tokens'] == 95_000)
check('every request counts toward the base', out['requests'] == 5)
share = round(90_000 * 100 / out['input_tokens'], 1)
check('shares are of all input tokens', out['cold']['pct'] == share, str(out['cold']))

out = uw.classify([req(START, write=80_000), req(later, write=19_999)])
check('a small write after a break is not counted', out['cold']['count'] == 0)

out = uw.classify(
    [
        req(START, write=80_000),
        req(START + 1800, write=80_000, activity='subagent'),
        req(START + 2400, write=0, read=80_000),
    ]
)
check(
    'sub-agent requests are left out of the sequence',
    out['requests'] == 2 and out['model_switch']['count'] == 0,
)

out = uw.classify([req(START, write=80_000, sid='A'), req(later, write=80_000, sid='B')])
check('two conversations never make a rebuild', out['cold']['count'] == 0)

window = ('2026-07-10', '2026-07-31')
out = uw.classify(
    [req(START, write=80_000, day='2026-07-09'), req(later, write=80_000, day='2026-07-10')],
    *window,
)
check(
    'the day before the period serves as the previous request only',
    out['cold']['count'] == 1 and out['requests'] == 1,
    str(out),
)

out = uw.classify([req(START, inp=10, read=250_000), req(START + 60, read=100_000)])
check(
    'long contexts are counted by size',
    out['long']['count'] == 1 and out['long']['tokens'] == 250_010,
)

junk = [None, {'ts': 'x'}, {'session_id': 'S', 'ts': 0}, req(START, write=50_000)]
check('broken rows are skipped', uw.classify(junk)['requests'] == 1)
nothing = uw.classify([])
check('empty input gives zeros', nothing['input_tokens'] == 0 and nothing['cold']['pct'] == 0.0)

# --- 2. the same through usage_index ---
import usage_index as ui  # noqa: E402


def line(ts_iso, rid, write, read=0, model=OPUS):
    counts = {
        'input_tokens': 10,
        'output_tokens': 50,
        'cache_read_input_tokens': read,
        'cache_creation_input_tokens': write,
    }
    return {
        'type': 'assistant',
        'entrypoint': 'sdk-cli',
        'isSidechain': False,
        'sessionId': 'W1',
        'cwd': 'D:/Project/Demo',
        'timestamp': ts_iso,
        'message': {'id': rid, 'model': model, 'usage': counts},
    }


transcript = _TMP / 'claude' / 'D--Project-Demo' / 'w1.jsonl'
transcript.parent.mkdir(parents=True, exist_ok=True)
rows = [
    line('2026-07-10T01:00:00.000Z', 'r1', 120_000),
    line('2026-07-10T01:01:00.000Z', 'r2', 2_000, read=120_000),
    line('2026-07-10T05:00:00.000Z', 'r3', 122_000),
]
transcript.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
ui.refresh()
july_20 = date(2026, 7, 20)
waste = ui.summary('this_month', today=july_20).get('waste') or {}
check('summary carries the waste block', waste.get('requests') == 3, str(waste))
check(
    'the cold rebuild is found through the real pipeline',
    (waste.get('cold') or {}).get('count') == 1,
    str(waste),
)
codex_view = ui.summary('this_month', provider='codex', today=july_20)
check('a Codex-only view has an empty block', (codex_view.get('waste') or {}).get('requests') == 0)
codes = [item['code'] for item in ui.insights('this_month', today=july_20)]
check('insights warn about the cold cache', 'cache_cold' in codes, str(codes))
check(
    'insight text has no em or en dash',
    all(no_dash(i['title'] + i['detail']) for i in ui.insights('this_month', today=july_20)),
)

# --- 3. the page ---
dashboard = Path(ROOT) / 'dashboard'
script = (dashboard / 'usage.js').read_text(encoding='utf-8')
check('usage.js draws the block', 'wasteTableHtml(summary.waste)' in script)
WASTE_KEYS = (
    'usage.sec.waste',
    'usage.waste.cold',
    'usage.waste.model_switch',
    'usage.waste.long',
    'usage.waste.hint',
    'usage.th.nguyen_nhan',
    'usage.th.lan',
    'usage.th.ty_le_vao',
)
for lang in ('vi', 'en'):
    strings = json.loads((dashboard / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))
    missing = [k for k in WASTE_KEYS if k not in strings]
    check(f'{lang}: every key exists', not missing, str(missing))
    check(f'{lang}: no em or en dash', all(no_dash(strings[k]) for k in WASTE_KEYS if k in strings))

if fails:
    print(f'\nFAIL - {len(fails)} test: {fails}')
    sys.exit(1)
print('\nOK - test_usage_waste')
