"""usage_index: the SQLite indexer and the queries on top of it. Run by hand:

    python tests/run.py usage_index

Stands alone: NAOTA_STATE_DIR and the Claude/Codex source folders point into a temp folder.
No network. Exits non-zero when a check fails.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import json
import os
import sqlite3
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix='naota-uidx-'))
for var, sub in (
    ('NAOTA_STATE_DIR', 'state'),
    ('NAOTA_CLAUDE_PROJECTS_DIR', 'claude'),
    ('NAOTA_CODEX_SESSIONS_DIR', 'codex'),
):
    os.environ[var] = str(_TMP / sub)
(_TMP / 'state').mkdir(parents=True, exist_ok=True)

import usage_index as ui  # noqa: E402
import usage_store  # noqa: E402  (shares the temp NAOTA_STATE_DIR)

_fails = []


def check(name, cond):
    if cond:
        print('OK   ' + name)
    else:
        print('FAIL ' + name)
        _fails.append(name)


def _write_lines(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('\n'.join(json.dumps(row) for row in rows), encoding='utf-8')


def claude_row(stamp, sidechain, tokens_in, tokens_out):
    return {
        'type': 'assistant',
        'entrypoint': 'sdk-cli',
        'isSidechain': sidechain,
        'sessionId': 'S1',
        'cwd': 'D:/Project/Demo',
        'timestamp': f'2026-07-05T{stamp}.000Z',
        'message': {
            'model': 'claude-opus-4-8',
            'usage': {'input_tokens': tokens_in, 'output_tokens': tokens_out},
        },
    }


def by_provider():
    return ui.totals_by('provider')


INSERT_DAILY = (
    'INSERT INTO file_daily(path,day,provider,source,activity,model,project,'
    'input,output,cache_read,cache_create) VALUES(?,?,?,?,?,?,?,?,?,?,?)'
)


# Claude source: one file holding a background line and a subagent line, both session S1.
claude_file = _TMP / 'claude' / 'D--Project-Demo' / 'sess.jsonl'
background_line = claude_row('03:00:00', False, 100, 200)
subagent_line = claude_row('03:05:00', True, 50, 80)
_write_lines(claude_file, [background_line, subagent_line])

# Codex source: one rollout.
codex_usage = {
    'input_tokens': 3000,
    'cached_input_tokens': 800,
    'output_tokens': 150,
    'total_tokens': 3150,
}
codex_rows = [
    {
        'timestamp': '2026-07-05T03:00:00.000Z',
        'type': 'session_meta',
        'payload': {'cwd': 'D:/Project/Demo'},
    },
    {
        'timestamp': '2026-07-05T03:00:05.000Z',
        'type': 'turn_context',
        'payload': {'model': 'gpt-5.5'},
    },
    {
        'timestamp': '2026-07-05T03:10:00.000Z',
        'type': 'event_msg',
        'payload': {'type': 'token_count', 'info': {'total_token_usage': codex_usage}},
    },
]
_write_lines(
    _TMP / 'codex' / '2026' / '07' / '05' / 'rollout-2026-07-05T03-00-00-x.jsonl', codex_rows
)

# First refresh.
first = ui.refresh()
check('refresh: the claude file is processed', first['claude_files'] >= 1)
check('refresh: the codex file is processed', first['codex_files'] >= 1)

activity = ui.totals_by('activity')
bg, sub, chat = (activity.get(k, {}) for k in ('background', 'subagent', 'chat'))
check(
    'activity: background = the non-sidechain line',
    bg.get('input') == 100 and activity['background']['output'] == 200,
)
check(
    'activity: subagent = the sidechain line',
    sub.get('input') == 50 and activity['subagent']['output'] == 80,
)
check('activity: chat = codex', chat.get('input') == 2200 and activity['chat']['cache_read'] == 800)

totals = by_provider()
check(
    'provider: claude sums both lines',
    totals['claude']['input'] == 150 and totals['claude']['output'] == 280,
)
check('provider: claude is one session (one file)', totals['claude']['sessions'] == 1)
check('provider: codex', totals['codex']['input'] == 2200 and totals['codex']['output'] == 150)

# Second refresh is idempotent: nothing reprocessed, totals unchanged.
second = ui.refresh()
check('refresh2: claude not reprocessed (idempotent)', second['claude_files'] == 0)
check('refresh2: codex not reprocessed (idempotent)', second['codex_files'] == 0)
check('refresh2: claude total unchanged', by_provider()['claude']['input'] == 150)

# The file grows by one line: only the new part is added.
_write_lines(claude_file, [background_line, subagent_line, claude_row('04:00:00', False, 10, 20)])
third = ui.refresh()
check('refresh3: the changed file is processed again', third['claude_files'] == 1)
check(
    'refresh3: claude grows by exactly the new part (150+10)',
    by_provider()['claude']['input'] == 160,
)
check('refresh3: still one session (same file)', by_provider()['claude']['sessions'] == 1)


# usage_store forward log, quickly loaded under "api" without double counting.
events_path = Path(os.environ['NAOTA_STATE_DIR']) / 'usage-events.jsonl'
usage_store.record('openrouter', 'deepseek/x', 100, 50, 0)
check(
    'events: record writes a line to usage-events.jsonl',
    events_path.exists() and len(events_path.read_text(encoding='utf-8').strip().splitlines()) >= 1,
)

loaded = ui.refresh()
api = by_provider().get('api', {})
check('api: shows up after refresh (100/50)', api.get('input') == 100 and api.get('output') == 50)
check('api: refresh counts api_events', loaded['api_events'] >= 1)

usage_store.record('openrouter', 'deepseek/x', 10, 5, 0)
ui.refresh()
api = by_provider()['api']
check('api: only the new part is added (110/55)', api['input'] == 110 and api['output'] == 55)

ui.refresh()
check('api: idempotent (the offset does not reload)', by_provider()['api']['input'] == 110)

# A codex line in the events must not land under "api": it is the ChatGPT engine, kept apart.
usage_store.record('codex', 'gpt-5.5', 999, 999, 0)
ui.refresh()
check('api: a codex line in events does not leak into api', by_provider()['api']['input'] == 110)


# cli/codex events stand in when raw logs are missing (fix for a VPS that reported 0 tokens).
vn_today = datetime.now(timezone(timedelta(hours=7))).strftime('%Y-%m-%d')
# A Claude turn through the SDK writes provider "cli" to usage-events; no raw claude log today.
claude_start = by_provider()['claude']['input']  # 150, from the raw log of 2026-07-05
usage_store.record('cli', 'sonnet', 700, 30, 0)
ui.refresh()
check(
    'events: a cli turn (Claude SDK) counts as claude when that day has no raw log',
    by_provider()['claude']['input'] == claude_start + 700,
)

# Dedup: a raw claude log for the SAME day removes that day's cli turn, the raw log wins.
conn = ui._connect()
conn.execute(
    INSERT_DAILY,
    ('/raw/today.jsonl', vn_today, 'claude', 'naota', 'chat', 'sonnet', 'Demo', 1000, 40, 0, 0),
)
conn.commit()
conn.close()
ui.refresh()  # refresh runs _dedup_events_vs_raw
check(
    "events: dedup, a raw log covering a day removes that day's events (no double count)",
    by_provider()['claude']['input'] == claude_start + 1000,
)


# summary(): period, comparison and breakdowns.
def _seed(
    path,
    day,
    provider,
    model,
    inp,
    out,
    cread=0,
    ccreate=0,
    source='naota',
    activity='chat',
    project='Demo',
):
    db = sqlite3.connect(str(ui.DB_PATH))
    db.execute(
        INSERT_DAILY,
        (path, day, provider, source, activity, model, project, inp, out, cread, ccreate),
    )
    db.commit()
    db.close()


# March/February rows, apart from the July fixture, with a fixed "today" of 2026-03-15.
OPUS = 'claude-opus-4-8'
for args in (
    ('p_mar_cl', '2026-03-15', 'claude', OPUS, 1000, 500),
    ('p_mar_api', '2026-03-15', 'api', '?', 200, 100),
    ('p_mar_y', '2026-03-14', 'claude', OPUS, 400, 200),
    ('p_feb', '2026-02-10', 'claude', OPUS, 300, 0),
):
    _seed(*args)
march_15 = date(2026, 3, 15)

day_view = ui.summary('today', today=march_15)
day_kpi = day_view['kpi']
check('summary today: tokens = 1800 (claude 1500 + api 300)', day_kpi['tokens'] == 1800)
check('summary today: tokens_prev = 600 (yesterday)', day_kpi['tokens_prev'] == 600)
check('summary today: delta = 200%', day_kpi['delta_pct'] == 200.0)
check('summary today: sessions = 2 files', day_kpi['sessions'] == 2)
per_provider = {p['key']: p for p in day_view['by_provider']}
check('summary today: by_provider claude=1500', per_provider['claude']['tokens'] == 1500)
check('summary today: by_provider api=300', per_provider['api']['tokens'] == 300)
check('summary today: opus cost > 0 (converted)', day_kpi['cost_est'] > 0)

month_view = ui.summary('this_month', today=march_15)
check('summary this_month: 14th + 15th = 2400', month_view['kpi']['tokens'] == 2400)
check('summary this_month: prev = February (02-10 = 300)', month_view['kpi']['tokens_prev'] == 300)
check('summary this_month: timeseries of 15 days', len(month_view['timeseries']) == 15)

check(
    'summary last_month: February = 300',
    ui.summary('last_month', today=march_15)['kpi']['tokens'] == 300,
)

# Period edge: 'today' leaves yesterday out.
check('summary today: yesterday not mixed in (1800 != 2400)', day_kpi['tokens'] == 1800)

# Provider filter.
claude_only = ui.summary('today', provider='claude', today=march_15)
check('summary filtered provider=claude: only 1500', claude_only['kpi']['tokens'] == 1500)


# insights().
def _codes(period, t):
    return {item['code'] for item in ui.insights(period, today=t)}


# The fallback fixture above wrote rows on the REAL date (vn_today). The insights below compare a
# period with the one before it on FIXED dates, so when the real date falls inside the comparison
# window of a fixed date those rows raise a false warning. Real case: at 00:07 on the 1st (VN
# time) the real-date row sat in September's previous period (01-15/08) and "insight Sep: clean"
# went red with nobody touching anything. Clear them out before the insight part.
conn = ui._connect()
conn.execute('DELETE FROM file_daily WHERE day=?', (vn_today,))
conn.commit()
ui.refresh()

# May: cache_low + background_heavy + expensive_model (opus, no cache, heavy background).
_seed('p_may_bg', '2026-05-15', 'claude', OPUS, 500000, 10000, cread=0, activity='background')
_seed('p_may_chat', '2026-05-15', 'claude', OPUS, 100000, 5000, cread=0, activity='chat')
may = _codes('this_month', date(2026, 5, 15))
for code in ('cache_low', 'background_heavy'):
    check(f'insight May: has {code}', code in may)
check('insight May: has expensive_model (opus)', 'expensive_model' in may)

# September: clean (sonnet, high cache, all chat, empty August before it).
SONNET = 'claude-sonnet-4-6'
_seed('p_sep', '2026-09-15', 'claude', SONNET, 10000, 5000, cread=90000, activity='chat')
check('insight Sep: no warning at all (clean)', not _codes('this_month', date(2026, 9, 15)))

# October: session_bloat + spike (one 2M-input session against a small September).
_seed('p_oct', '2026-10-15', 'claude', SONNET, 2000000, 10000, cread=0, activity='chat')
october = _codes('this_month', date(2026, 10, 15))
for code in ('session_bloat', 'spike'):
    check(f'insight Oct: has {code}', code in october)


if _fails:
    print('\n%d FAIL' % len(_fails))
    sys.exit(1)
print('\nALL PASS')
