"""The Usage page has to answer the three questions people open it for, and answer them TRUTHFULLY.

    python tests/run.py muc_dung_moi

The three questions: how much REAL CASH went out this month, is the subscription worth its price,
and how close is the cap. The old page answered none of them: six equal number boxes, and the
biggest one ("converted cost") was NOT real money while it sat right next to the OpenRouter
balance, which is.

The worst bug fixed here, and the reason this file exists: the "tokens saved" block VANISHED
exactly when the saving mode worked best. The old measure compared average tokens between
full-path turns and saving-path turns inside the same 24 hours, so it only had a number during the
few hours right after a level change. Turn saving on, leave it for a day, and every turn takes the
new path, no control turns remain, `du_du_lieu` goes False and the whole block switches off. That
was reported: the usage page did not show the tokens really saved.
"""

from _paths import ROOT  # noqa: E402  (also puts server/ on sys.path)

import asyncio
import importlib
import json
import os
import re
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-mdm-')
CLAUDE_PROJECTS = os.path.join(STATE_DIR, 'claude-projects')
CODEX_SESSIONS = os.path.join(STATE_DIR, 'codex-sessions')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
os.environ['NAOTA_CLAUDE_PROJECTS_DIR'] = CLAUDE_PROJECTS
os.environ['NAOTA_CODEX_SESSIONS_DIR'] = CODEX_SESSIONS
for folder in (CLAUDE_PROJECTS, CODEX_SESSIONS):
    os.makedirs(folder, exist_ok=True)

import aux_engine  # noqa: E402
import usage_index as ui  # noqa: E402
import usage_parsers as up  # noqa: E402
import usage_saving as us  # noqa: E402

VN = timezone(timedelta(hours=7))
failed = []


def check(label, passed):
    print(f'{"ok   " if passed else "FAIL "}{label}')
    if not passed:
        failed.append(label)


def read_repo(*parts):
    return ROOT.joinpath(*parts).read_text(encoding='utf-8')


USAGE_JS = read_repo('dashboard', 'usage.js')
MAIN_PY = read_repo('server', 'main.py')
# The dashboard's Vietnamese text moved into the i18n dictionary and the .js only calls
# window.t("key"). So every "the page must say X" claim checks BOTH halves: usage.js uses the right
# key, AND vi.json gives that key the right sentence. Missing either half leaves the test open.
VI = json.loads(read_repo('dashboard', 'i18n', 'vi.json'))


def ui_has(*snippets):
    return all(snippet in USAGE_JS for snippet in snippets)


def says(key, phrase):
    """usage.js uses the i18n key and the Vietnamese dictionary gives it this phrase."""
    return key in USAGE_JS and phrase in VI.get(key, '')


def jsonl(path, *records):
    Path(path).write_text(
        ''.join(json.dumps(record) + '\n' for record in records), encoding='utf-8'
    )


# Part 1: counting TURNS, the denominator of every saving figure.
# Without a turn count there is no way to multiply "how much cheaper per turn" into a total. The old
# page only had `sessions`, the number of distinct FILES, not the number of model calls.
claude_line = up.parse_claude_line(
    {
        'type': 'assistant',
        'timestamp': '2026-08-10T03:00:00Z',
        'sessionId': 's1',
        'message': {'model': 'claude-opus-5', 'usage': {'input_tokens': 100, 'output_tokens': 20}},
    },
    set(),
    {},
)
claude_line = claude_line or {}
check('each Claude assistant line is ONE turn', claude_line.get('turns') == 1)
check('and carries its timestamp for the sliding window', claude_line.get('ts', 0) > 0)


def codex_token_count(hour, total):
    usage = {
        'total_tokens': total,
        'input_tokens': total - 10,
        'output_tokens': 10,
        'cached_input_tokens': 0,
    }
    return {
        'timestamp': f'2026-08-10T0{hour}:00:00Z',
        'model': 'gpt-5',
        'payload': {'type': 'token_count', 'info': {'total_token_usage': usage}},
    }


rollout = os.path.join(CODEX_SESSIONS, 'rollout-test.jsonl')
jsonl(
    rollout,
    {'type': 'session_meta', 'payload': {'cwd': '/x/duan'}},
    *(codex_token_count(n, total) for n, total in enumerate((100, 400, 900), start=1)),
)
codex = up.parse_codex_file(rollout) or {}
# Before this, a 200-turn Codex session and a 2-turn one both counted as ONE, so Codex "tokens per
# turn" was off by a hundred times, and that is the denominator of the engine comparison.
check(
    'CANARY: a Codex session counts every model call instead of collapsing to 1',
    codex.get('turns') == 3,
)
check('and still takes the token total of the final state', codex.get('input') == 890)

# Part 2: the store keeps the turn count and keeps the HOUR.
db = ui._connect()
try:
    daily_columns = {row[1] for row in db.execute('PRAGMA table_info(file_daily)')}
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
finally:
    db.close()
check('the daily table has a turns column', 'turns' in daily_columns)
check('there is an HOUR grain table for the sliding window', 'file_hourly' in tables)
# file_daily groups by day BEFORE writing, so the hour is lost on the spot. Answering "how much is
# left in my 5 hour window" per day would report almost nothing at 8 am on the 1st even when the
# limit was burned through 5 hours earlier.
check(
    'CANARY: hours live in their own table, no extra dimension on the daily one',
    'hour' not in daily_columns,
)

now = datetime.now(VN)


def seed(
    when,
    tokens,
    turns,
    provider='claude',
    path='p1',
    day=None,
    activity='chat',
    model='claude-opus-5',
    inp=None,
    source='naota',
):
    """Write one hourly row and its daily counterpart straight into the index."""
    hourly = (path, when.strftime('%Y-%m-%dT%H'), provider, tokens, turns)
    daily = (
        path,
        day or when.strftime('%Y-%m-%d'),
        provider,
        source,
        activity,
        model,
        'brainX',
        tokens if inp is None else inp,
        0,
        0,
        0,
        turns,
    )
    db = ui._connect()
    try:
        db.execute(
            'INSERT INTO file_hourly(path,hour,provider,tokens,turns) VALUES(?,?,?,?,?)', hourly
        )
        db.execute(
            'INSERT INTO file_daily(path,day,provider,source,activity,model,project,'
            'input,output,cache_read,cache_create,turns) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
            daily,
        )
        db.commit()
    finally:
        db.close()


seed(now - timedelta(hours=1), 30_000, 3)
seed(now - timedelta(hours=4), 20_000, 2)
seed(now - timedelta(hours=30), 500_000, 40)  # outside the 5 hour window
window = ui.cua_so(5.0, now=now)
check('the 5 hour window only adds what is inside it', window['tokens'] == 50_000)
check('and counts the turns in it', window['turns'] == 5)
check('CANARY: tokens older than the window are not pulled in', window['tokens'] < 500_000)

# The peak answers "where am I compared with myself" when a provider publishes no numeric limit. It
# must slide over a CONTINUOUS run of hours: the DB has no rows for idle hours, so without filling
# the gaps "5 hours" would become 5 scattered active hours across a week and inflate the peak.
peak = ui.dinh_cua_so(5.0, 60, now=now)
check('the historical 5 hour peak is measured', peak['tokens'] >= 500_000)
check('CANARY: the peak does not add up hours that are far apart', peak['tokens'] < 550_000)

# A Claude Code turn is written TWICE: once in the raw log (~/.claude/projects) and once in
# usage-events.jsonl, which usage_store.record() writes as a backup. `_dedup_events_vs_raw` removes
# that duplicate, and it must do so in BOTH tables. The first version only did the daily table, so
# days were right while the 5 hour window showed DOUBLE, wrong in the most dangerous direction,
# since that is the figure used to guess whether the plan cap is near.
moment = datetime.now(VN)
backup_event = {
    'ts': int(moment.timestamp()),
    'day': moment.strftime('%Y-%m-%d'),
    'provider': 'cli',
    'model': 'claude-opus-5',
    'in': 1000,
    'out': 0,
    'cost': 0,
}


def separate_store(with_raw_log):
    """A fresh state folder holding the backup event, plus the raw Claude log when asked."""
    state = tempfile.mkdtemp(prefix='naota-dup-' if with_raw_log else 'naota-dp-')
    projects = os.path.join(state, 'cp')
    os.makedirs(projects, exist_ok=True)
    if with_raw_log:
        raw_turn = {
            'type': 'assistant',
            'timestamp': moment.astimezone(timezone.utc).isoformat(),
            'sessionId': 's-dup',
            'cwd': '/x',
            'message': {
                'model': 'claude-opus-5',
                'usage': {'input_tokens': 1000, 'output_tokens': 0},
            },
        }
        jsonl(os.path.join(projects, 'a.jsonl'), raw_turn)
    jsonl(os.path.join(state, 'usage-events.jsonl'), backup_event)
    return state, projects


def with_state(state_dir, action, claude_dir=None):
    """Run `action` against another state folder, then put config and the index back."""
    import config

    keys = ['NAOTA_STATE_DIR'] + (['NAOTA_CLAUDE_PROJECTS_DIR'] if claude_dir else [])
    saved = {key: os.environ.get(key) for key in keys}
    os.environ['NAOTA_STATE_DIR'] = state_dir
    if claude_dir:
        os.environ['NAOTA_CLAUDE_PROJECTS_DIR'] = claude_dir
    try:
        importlib.reload(config)
        importlib.reload(ui)
        return action()
    finally:
        os.environ.update(saved)
        importlib.reload(config)
        importlib.reload(ui)


def index_totals():
    ui.refresh()
    return ui.summary('today')['kpi']['tokens'], ui.cua_so(5.0)['tokens']


state, projects = separate_store(with_raw_log=True)
day_total, window_total = with_state(state, index_totals, projects)
check(
    'CANARY: a turn written by two sources is NOT counted twice in the sliding window',
    window_total == 1000,
)
check('and the daily table is as right as before', day_total == 1000)

state, projects = separate_store(with_raw_log=False)
day_total, window_total = with_state(state, index_totals, projects)
# Deduplicating even when there is no duplicate would make Docker/VPS installs (no raw log to read)
# report 0 tokens, the very thing the backup branch exists to prevent.
check(
    'CANARY: with no raw log the backup branch is kept', (window_total, day_total) == (1000, 1000)
)

# Part 3: savings come from a REVERSE control, so every period has a figure.
PER_TURN = {'off': 13779, 'saving': 1508, 'max': 574}
PER_TURN_CUT = PER_TURN['off'] - PER_TURN['max']
ten_turns = [{'day': '2026-08-12', 'turns': 10}]
saved = us.tiet_kiem(ten_turns, PER_TURN, 'max')
check(
    'CANARY: a figure comes out without a single control turn', saved['token'] == PER_TURN_CUT * 10
)
check('it says how much cheaper each turn is', saved['moi_luot'] == PER_TURN_CUT)
check('and by what percentage', saved['phan_tram'] == 96)
check('with enough data it says so', saved['du_du_lieu'] is True)
nothing_yet = us.tiet_kiem([], PER_TURN, 'max')
check(
    'with no turn at all no figure is MADE UP',
    nothing_yet['token'] == 0 and nothing_yet['du_du_lieu'] is False,
)
check(
    'the Off level saves nothing, and says exactly that',
    us.tiet_kiem(ten_turns, PER_TURN, 'off')['token'] == 0,
)
saved_money = us.tiet_kiem([{'day': '2026-08-12', 'turns': 100}], PER_TURN, 'max', gia_1m_usd=3.0)[
    'tien'
]
check('it is turned into money', saved_money['usd'] > 0)
# Convention: USD only. Providers price in USD, and a conversion with a hard-coded rate adds one
# more number to get wrong without adding any information.
check('CANARY: no conversion to dong', not {'vnd', 'ty_gia'} & set(saved_money))
# With no milestone log we are ASSUMING the whole period ran at one level. That is an assumption,
# and the page must say so instead of showing it as a measurement.
check('CANARY: with no milestone it calls itself a guess', saved['suy_doan'] is True)

# Part 4: the milestone log. A period with a level CHANGE half way must come out right.
us.ghi_moc(
    'muc',
    'max',
    'off',
    'Đổi chế độ tiết kiệm sang Siêu tiết kiệm',
    now=datetime(2026, 8, 13, 9, 0, tzinfo=VN),
)
levels = us.muc_theo_ngay(['2026-08-11', '2026-08-12', '2026-08-13', '2026-08-14'], 'max')
check(
    'days after the milestone run the new level',
    levels['2026-08-13'] == levels['2026-08-14'] == 'max',
)
check(
    "CANARY: days BEFORE the milestone run the old level, today's level is not applied backwards",
    levels['2026-08-11'] == levels['2026-08-12'] == 'off',
)
split = us.tiet_kiem(
    [{'day': '2026-08-12', 'turns': 10}, {'day': '2026-08-13', 'turns': 5}], PER_TURN, 'max'
)
# Without the log, someone who switched saving on yesterday would be shown a whole month of savings
# they never got: the page lying in its own favour.
check(
    'CANARY: savings only count the days that REALLY had it on', split['token'] == PER_TURN_CUT * 5
)
check('with a milestone it stops calling itself a guess', split['suy_doan'] is False)
check(
    'the percentage follows the RUNNING level, not the level most turns had',
    (split['phan_tram'], split['muc_chinh']) == (96, 'off'),
)
check(
    'milestones can be read back by date range',
    len(us.doc_moc('2026-08-13', '2026-08-13', 'muc')) == 1
    and not us.doc_moc('2026-08-01', '2026-08-12', 'muc'),
)

# Part 5: budget, forecast and the brake.
check('with no cap set there is no progress bar', us.ngan_sach(5, 0)['co'] is False)
check('below 80% is normal', us.ngan_sach(5, 30)['muc_do'] == 'ok')
check('from 80% it is nearly out', us.ngan_sach(24, 30)['muc_do'] == 'sap_het')
check('at the cap it is out', us.ngan_sach(30, 30)['muc_do'] == 'het')
check(
    'it warns ahead when this pace would go over', us.ngan_sach(10, 30, 45)['du_bao_vuot'] is True
)

forecast = us.du_bao(100, 10.0, '2026-08-01', '2026-08-10', 'this_month', today=date(2026, 8, 10))
check(
    'a running period is projected to its end', forecast['co'] is True and forecast['tokens'] > 100
)
# Drawing a "forecast" on a closed period makes the reader think it is not finished.
check(
    'CANARY: a closed period gets NO forecast',
    us.du_bao(100, 10.0, '2026-07-01', '2026-07-31', 'last_month')['co'] is False,
)

us.dat_phanh(False)
check('no brake by default', us.dang_phanh()['bat'] is False)
paid_aux = {
    'model': {
        'auxiliary': {'provider': 'openrouter', 'model': 'openai/gpt-5'},
        'openrouter_key': 'k',
    }
}
check(
    "without the brake background work runs the owner's chosen model",
    aux_engine.read_spec(paid_aux)['model'] == 'openai/gpt-5',
)
us.dat_phanh(True, 'vượt trần')
braked = aux_engine.read_spec(paid_aux)
check(
    'CANARY: with the brake on, background work stops spending per token',
    braked['provider'] != 'openrouter' or braked['model'] == '',
)
plan_aux = {'model': {'auxiliary': {'provider': aux_engine.CLAUDE, 'model': 'opus'}}}
# The brake exists to stop CASH. A subscription is already paid in full, so moving off it saves
# nothing and only makes background work worse.
check(
    'CANARY: the brake does NOT touch a subscription',
    aux_engine.read_spec(plan_aux)['provider'] == aux_engine.CLAUDE,
)
us.dat_phanh(False)

# Part 6: the price table, where OpenRouter models all came out at cost 0.
# That is the ONLY branch where the owner pays cash, and it was the one priced at 0, so "cash this
# month" always read $0.00 while the wallet really emptied.
prices = up.load_prices()
check(
    'CANARY: an OpenRouter model matches the price table',
    up._khoa_gia('anthropic/claude-opus-4', prices) == 'claude-opus',
)
check(
    'and matches the SPECIFIC release instead of falling back to the vendor',
    up._khoa_gia('deepseek/deepseek-r1', prices) == 'deepseek-r1',
)
# The Claude line is priced PER RELEASE: Anthropic cut Opus to 5$/25$ from 4.5 on, while Fable
# costs MORE than Opus (10$/50$). One "claude-opus" row at 15$ overstated an Opus 5 user's cost three
# times. The bare row stays, and stays right for Opus 4.1 and older.
check(
    'an exact name matches its OWN release, not the shared row',
    up._khoa_gia('claude-opus-5', prices) == 'claude-opus-5',
)
check(
    'an old release with no row of its own still falls back to the line row',
    up._khoa_gia('claude-opus-4-1-20250805', prices) == 'claude-opus',
)
check(
    'Fable costs more than Opus, and Opus more than Sonnet',
    prices['claude-fable']['in'] > prices['claude-opus-5']['in'] > prices['claude-sonnet-5']['in'],
)
check(
    'an unknown model still gives no key, no wild guess',
    up._khoa_gia('mo-hinh-la-hoac', prices) == '',
)

# Part 7: comparing the pace of engines.
# Seeded at `now`, NOT a few hours back: the engine pace filters by DAY, and two hours back would
# drop this row into yesterday between 0h and 2h local time, so "today" would be empty and the
# test red every night (the same family as the today anchor further down, caught at 0h +07).
seed(now, 90_000, 3, provider='api', path='p2', activity='background', model='openai/gpt-5')
pace = ui.nhip_engine('today')
check('there is an engine pace table', isinstance(pace, list) and len(pace) >= 1)
check('it compares TOKENS PER TURN, not totals', all('moi_luot' in row for row in pace))
# An engine doing more work naturally burns more tokens; comparing totals compares workload, not price.
check(
    'CANARY: an engine with no turn is left out instead of dividing by 0',
    all(row['turns'] > 0 for row in pace),
)

# Part 8: the endpoint tells the TRUTH about money.
import main  # noqa: E402


def overview(period='this_month'):
    return asyncio.run(main.usage_tong_quan(period=period, brain='brain'))


def save_budget(**fields):
    return asyncio.run(main.usage_ngan_sach(**fields))


month = overview()
check('the overview endpoint returns a dict', isinstance(month, dict))
BLOCKS = (
    'tien',
    'ngan_sach',
    'tiet_kiem',
    'cua_so',
    'cache',
    'du_bao',
    'cau',
    'moc',
    'nhip_engine',
    'luot',
)
for block in BLOCKS:
    check(f"has the '{block}' block", block in month)
# Blurring the two kinds of money costs the whole page its trust: a subscription user sees "$1.700"
# and thinks money was just taken.
check(
    'CANARY: CASH and CONVERTED money are two separate blocks',
    {'that', 'quy_doi'} <= set(month['tien']),
)
check('there is an opening sentence in plain words', len(month['cau']) > 20)
opening = month['cau'].lower()
check('that sentence says which part is cash', 'tiền mặt' in opening or 'tiền gói' in opening)
check('with no plan price there is no made-up profit ratio', month['tien']['goi']['roi_lan'] == 0)

stored = save_budget(
    ngan_sach_thang_usd='30', gia_goi_thang_usd='200', tran_5h='5000000', tu_phanh='1'
)
check('the budget is saved', stored['ok'] is True and stored['ngan_sach_thang_usd'] == 30.0)
check('the plan price is saved', stored['gia_goi_thang_usd'] == 200.0)
check('the 5 hour cap is saved', stored['tran_5h'] == 5_000_000)
check('the auto brake flag is saved', stored['tu_phanh'] is True)
# The page only sends the field just edited. Reading an empty field as 0 would wipe the other three.
stored = save_budget(gia_goi_thang_usd='300')
check(
    'CANARY: a field left out is KEPT, not reset to 0',
    (stored['ngan_sach_thang_usd'], stored['tran_5h']) == (30.0, 5_000_000),
)
check('and a field that was sent changes', stored['gia_goi_thang_usd'] == 300.0)
# Calling the endpoint function directly leaves the default as a Form(...) object, not a string.
weekly = stored['bao_cao_tuan']
check(
    'CANARY: the Form default never lands in settings.json',
    isinstance(weekly, str) and 'annotation=' not in weekly,
)

month_after = overview()
check(
    'with a plan price it can tell whether the plan pays off',
    month_after['tien']['goi']['gia_thang_usd'] == 300.0,
)
check(
    'with a 5 hour cap set, that cap is the reference, not the measured peak',
    month_after['cua_so']['moc_so_sanh'] == 5_000_000,
)

report = asyncio.run(main.usage_bao_cao(period='this_month'))
report_text = report.get('text')
check('a text report is built', isinstance(report_text, str) and len(report_text) > 40)
check('the report is spoken prose, not a markdown table', '|---' not in report_text)
check('the report mentions cash too', 'Tiền mặt thật' in report_text)

# Part 9: the page must actually DRAW all of that.
check('it calls the overview endpoint', ui_has("'/usage/tong-quan?period='"))
check('it draws the opening sentence', ui_has('function summaryHtml(', 'ov.cau'))
check(
    'there are three action tiles',
    ui_has(*(f'function {name}(' for name in ('cashTile', 'capTile', 'savingTile'))),
)
check('the cash tile reads the cash block', ui_has('ov.ngan_sach', '.openrouter'))
check('the cap tile reads the sliding window', ui_has('ov.cua_so'))
check('the saving tile reads the saving block', ui_has('ov.tiet_kiem'))
check(
    'the budget can be set right on the page',
    ui_has('function budgetFormHtml(', "'/usage/ngan-sach'"),
)
# "Cache hit 80%" is a programmer's phrase. The one paying asks what it is worth.
check(
    'CANARY: the cache is put into MONEY, not just a percentage',
    says('usage.card.cache', 'Cache đỡ cho') and ui_has('cache.usd'),
)
check('CANARY: and money under one cent is not rounded to 0', ui_has('<$0.01'))
# Convention: USD only, never converted to dong anywhere. Both sides are checked, since a hard-coded
# "0đ" in the server's opening sentence would break that promise on screen just as well.
DONG_SIGN = re.compile(r'\d\s*(?:đ|VNĐ|VND)\b')
# The page parts are joined in order; the level strip must come first, before the filters.
LEVELS_FIRST = re.compile(
    r'const parts = \[\s*levelStripHtml\(view\.levels\),\s*filterBarHtml\(\),'
)
check(
    'CANARY: the page has no dong sign left',
    not DONG_SIGN.search(USAGE_JS) and 'vi-VN") + "đ"' not in USAGE_JS,
)
check(
    "CANARY: the server's opening sentence has no dong either", not DONG_SIGN.search(month['cau'])
)
check('the chart has a row of event markers', ui_has('tk-mrow', 'markersByDay'))
check('there is CSS for the marker row', ui_has('.tk-mrow{', '.tk-m{'))
check('the heaviest table has action buttons', ui_has('data-goto=', 'tk-go'))
check(
    'background loops are listed with an off switch',
    ui_has('function loopsHtml(', "'/loops/toggle'", 'data-loop='),
)
check(
    'there is an engine pace table on the page', ui_has('function engineRateHtml(', 'nhip_engine')
)
check(
    'the saving level strip folds to one line and opens on click',
    ui_has('tk-muc-strip', 'view.levelsOpen'),
)
# The level picker sits at the TOP of the page. Folding it saves screen space; it is not a reason to
# push it below the bill.
check('CANARY: and it still comes BEFORE every number', bool(LEVELS_FIRST.search(USAGE_JS)))
check('it says the forecast is an estimate, not a bill', says('usage.card.du_bao', 'ước chừng'))
check('it says the brake only touches background work', says('usage.ns.viec_nen', 'việc chạy nền'))

# Part 10: the background loop really calls all this.
# A function written but never wired into the loop fails silently: nothing complains, the budget is
# simply never checked.
check('the background loop checks the budget', '_kiem_ngan_sach(nhac=True)' in MAIN_PY)
check('and pushes the weekly report', '_bao_cao_tuan_neu_toi_gio()' in MAIN_PY)
check('on its own pace, not every 30 seconds', '_NGAN_SACH_LAST' in MAIN_PY and '>= 600' in MAIN_PY)
check('changing the saving level writes a milestone', 'usage_saving.ghi_moc("muc"' in MAIN_PY)
check('changing the brain writes one too', 'usage_saving.ghi_moc("model"' in MAIN_PY)
# refresh() deletes every old row of a file and inserts again. Two overlapping scans insert twice and
# the page shows double the tokens.
check(
    'CANARY: index scans are serialised',
    all(part in MAIN_PY for part in ('_USAGE_REFRESH_LOCK', 'async with _USAGE_REFRESH_LOCK')),
)

# Part 11: the "silently wrong" spots, where a number still shows up and is simply wrong.
# None of these crashes the app. They return a normal looking number that is wrong, the longest
# living kind of bug on a report page.

# settings["model"] has NO "model" key: the model name is in main.model / claude_model. Reading the
# wrong key drops every money conversion to the default 3$ price whether Opus (15$) or Haiku (1$)
# runs, five times off in either direction.
main_model = main._ten_model_chinh
check(
    'CANARY: the main model name is taken from main.model',
    main_model({'main': {'provider': 'anthropic-cli', 'model': 'claude-opus-5'}})
    == 'claude-opus-5',
)
check(
    'the old setting (claude_model) is still read', main_model({'claude_model': 'haiku'}) == 'haiku'
)
check(
    'CANARY: and the price follows that model instead of the default',
    main._gia_input_1m(main_model({'main': {'model': 'claude-opus-5'}}), {}) == (5.0, 'bang'),
)
check(
    'prices match by RELEASE: Fable above Opus 5, Opus 4.1 still at the old price',
    main._gia_input_1m('claude-fable-5-1', {}) == (10.0, 'bang')
    and main._gia_input_1m('claude-opus-4-1', {}) == (15.0, 'bang'),
)
# Probing keys one by one already failed on the DEFAULT settings: `openrouter_model` holds
# "openai/gpt-4o-mini" even while the engine is anthropic-cli running Opus. Taking it gives $0.15
# instead of $15, a hundred times off, and off in the direction that understates the savings.
defaults = main.cfgmod.read_settings().get('model') or {}
check(
    'CANARY: the default settings still give the model of the running engine',
    main_model(defaults) == main._chat_provider(defaults)[3],
)
check(
    'and its price is not the fallback price',
    main._gia_input_1m(main_model(defaults), defaults)[1] == 'bang',
)


def cost_of(model):
    usage = {'model': model, 'input': 10_000_000, 'output': 0, 'cache_read': 0, 'cache_create': 0}
    return up.estimate_cost(usage, prices)


# OpenRouter free models end in ':free' and cost 0. Charging for them invents a bill that does not
# exist, and that bill flows straight into the budget brake.
check(
    "CANARY: a ':free' model is not charged",
    up._khoa_gia('deepseek/deepseek-r1:free', prices) == ''
    and cost_of('deepseek/deepseek-r1:free') == 0.0,
)
check('the paid release of the same family is still charged', cost_of('deepseek/deepseek-r1') > 0)

# The current window and the reference peak must count the SAME number of hour marks. One mark off
# inflates the ratio by about 20% on an even pace, and the tile says "100%" when really 80% is used.
even_state = tempfile.mkdtemp(prefix='naota-cs-')


def even_pace_window_and_peak():
    anchor = datetime(2026, 8, 13, 14, 30, tzinfo=VN)
    hours = [(anchor - timedelta(hours=n)).strftime('%Y-%m-%dT%H') for n in range(48)]
    db = ui._connect()
    try:
        db.executemany(
            "INSERT INTO file_hourly(path,hour,provider,tokens,turns) VALUES('p',?,'claude',1000,1)",
            [(hour,) for hour in hours],
        )
        db.commit()
    finally:
        db.close()
    return ui.cua_so(5.0, now=anchor)['tokens'], ui.dinh_cua_so(5.0, 60, now=anchor)['tokens']


current, reference = with_state(even_state, even_pace_window_and_peak)
check(
    'CANARY: the current window and the peak count the same hour marks',
    current == reference == 5000,
)

# An API provider missing from the list has every row silently dropped (an if/elif chain with no
# else), and the cash tile says 0 while the wallet empties.
for provider in ('groq', 'gemini', 'openrouter', 'openai', 'anthropic-api', 'ollama'):
    check(f"the indexer takes the API branch '{provider}'", provider in ui._API_PROVIDERS)

# The denominator of savings is NAOTA's turns. Turns the owner types into `claude` in a terminal
# never go through Naota's prompt, so the saving mode cannot make them cheaper.
# Anchor ONE Naota turn at the current time: every seed above is 1 to 4 hours back, and between 0h
# and 4h local time they fall into YESTERDAY, leaving "today" with no Naota turn so the "> 0" check
# went red every night (caught at 00:24 +07, red even on the clean copy). Anchored at `now`, the
# invariant holds at any hour.
seed(now, 1000, 7, path='p-neo-hom-nay')
seed(now, 5000, 100, provider='claude', path='p-manual', activity='manual', source='manual')
naota_turns = sum(row['turns'] for row in ui.luot_theo_ngay('today'))
all_turns = sum(row['turns'] for row in ui.summary('today')['timeseries'])
check('CANARY: turns the owner typed by hand do NOT count toward savings', naota_turns < all_turns)
check("and Naota's own turns still count", naota_turns > 0)

# Someone who tuned every path by hand (preset 'custom'): Naota cannot know what that setup costs per
# turn. Saying "saved 0" with du_du_lieu=True would mean "your setting is worthless".
custom = us.tiet_kiem(ten_turns, PER_TURN, 'custom')
check(
    'CANARY: a hand-tuned setup says it CANNOT BE MEASURED, not that it saved 0',
    custom['du_du_lieu'] is False and custom['khong_do_duoc'] is True,
)

# The plan price is for ONE MONTH. Dividing it by the cost of one day gives "the plan loses ten
# times", and that is the biggest line on the page.
save_budget(gia_goi_thang_usd='200')
today_view = overview('today')
month_view = overview('this_month')
check(
    'CANARY: a period that is not a month is NOT compared with the plan price',
    today_view['tien']['goi']['so_duoc'] is False and today_view['tien']['goi']['roi_lan'] == 0,
)
check('a month period can be compared', month_view['tien']['goi']['so_duoc'] is True)
check(
    "and the day period's opening sentence does not mention the plan money",
    'tiền gói' not in today_view['cau'],
)

# The money cap is a MONTHLY cap. If the "Today" chip made the budget tile read one day's cost, it
# would say "untouched" when the month is already spent.
save_budget(ngan_sach_thang_usd='30')
spent_today = overview('today')['ngan_sach']['da_tieu']
spent_year = overview('this_year')['ngan_sach']['da_tieu']
check(
    'CANARY: the budget tile always reads the MONTH, whatever period chip is on',
    spent_today == spent_year,
)

# The page itself.
check(
    'the page checks r.ok instead of only reading the JSON body',
    ui_has('function okJson(', 'if (res.ok) return res.json();'),
)
check(
    'an expired session is said out loud, not drawn as a page of zeros',
    "T('usage.err.het_phien')" in USAGE_JS and 'hết hạn' in VI.get('usage.err.het_phien', ''),
)
check(
    'the budget save button reports a refusal from the server',
    says('usage.ns.err', 'Chưa lưu được'),
)
check(
    'CANARY: a notice fades after it shows instead of staying forever',
    ui_has("view.levelToast = '';", "view.budgetToast = '';"),
)
check(
    'numbers half typed in the form survive a redraw',
    ui_has('function rememberBudgetForm(', 'view.budgetDraft'),
)
check("it says only Naota's turns are counted", says('usage.tk.qua_luot', 'lượt của Naota'))

# Background work on an API key must record its usage, or the money cap would not see the very
# spending it exists to stop.
AUX_PY = read_repo('server', 'aux_engine.py')
check(
    'CANARY: background work on the API path writes to the usage book',
    'usage_store.record(' in AUX_PY and '_record_usage' in AUX_PY,
)
check('the brake checks the CLI binary really exists', '_co_binary(' in AUX_PY)

print()
if failed:
    print(f'THẤT BẠI {len(failed)}: {failed}')
    sys.exit(1)
print('OK - test_muc_dung_moi: tất cả pass')
