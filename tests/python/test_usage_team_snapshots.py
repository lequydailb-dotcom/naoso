"""Snapshots of Team replays are kept out of usage.json.

Customer report of 2026-11-13: pages dropped their connection while a Team was working.

    python tests/python/test_usage_team_snapshots.py

The cause: each team model call added a snapshot to usage.json that was kept for 30 days, and
every record() read, filtered and rewrote the whole file on the event loop. The more a Team was
used the larger the file, and each model call stalled the server for longer.

Runs on its own: NAOTA_STATE_DIR is a temp folder. No network, no model.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import hashlib
import json
import os
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix='naota-usage-team-snap-'))
STATE = _TMP / 'state'
os.environ['NAOTA_STATE_DIR'] = str(STATE)
STATE.mkdir(parents=True, exist_ok=True)

import usage_store as us  # noqa: E402

fails = []
USAGE = STATE / 'usage.json'
FLASH = 'deepseek|deepseek-flash'


def check(name, cond, extra=''):
    if cond:
        print('ok   ' + name)
        return
    fails.append(name)
    print('FAIL ' + name + (f'  {str(extra)[:300]}' if extra else ''))


def on_disk():
    if not USAGE.exists():
        return {}
    return json.loads(USAGE.read_text(encoding='utf-8'))


def size():
    return USAGE.stat().st_size


def team_execution(execution_id, turn='tu_1'):
    run = dict(team_id='tm_1', task_id='t_1', step_id='st_1', turn_id=turn)
    run.update(attempt=1, job_revision=1, role='work', purpose='work', execution_id=execution_id)
    return run


def bucket(doc, key=FLASH):
    return (doc.get('total') or {}).get(key) or {}


def snapshots(doc):
    return doc.get('event_snapshots') or {}


def flash(tokens_in, tokens_out, execution, event, request=None):
    """One DeepSeek flash call; the request id defaults to the event id."""
    us.record(
        'deepseek',
        'deepseek-flash',
        tokens_in,
        tokens_out,
        execution=execution,
        event_id=event,
        request_id=request or event,
    )


# 1. Each team model call counts once and leaves no snapshot behind in the file.
run_a = team_execution('a' * 32)
for n in range(40):
    flash(1000, 100, run_a, f'ev-{n}', f'rq-{n}')
doc = on_disk()
seen = bucket(doc)
check(
    '40 team calls: 40 turns and their tokens in the totals',
    (seen.get('turns'), seen.get('in'), seen.get('out')) == (40, 40_000, 4_000),
    seen,
)
check(
    'no team snapshot is written to usage.json',
    not snapshots(doc),
    doc.get('event_snapshots'),
)
size_after_40 = size()

for n in range(40, 400):
    flash(1000, 100, run_a, f'ev-{n}', f'rq-{n}')
check(
    'usage.json does not grow with the number of team calls',
    size() <= size_after_40 + 64,
    (size_after_40, size()),
)

# 2. Recording the same observation again replaces its first figures, nothing is counted twice.
start = bucket(on_disk())
flash(1000, 100, run_a, 'ev-7', 'rq-7')
now = bucket(on_disk())
check('an identical replay changes nothing', now == start, (start, now))
flash(1500, 250, run_a, 'ev-7', 'rq-7')
fixed = bucket(on_disk())
check(
    'a corrected replay moves the totals by the difference only, and adds no turn',
    fixed.get('in') == start['in'] + 500
    and fixed.get('out') == start['out'] + 150
    and fixed.get('turns') == start['turns'],
    (start, fixed),
)

# 3. Another run of that same turn is a fresh observation.
flash(1000, 100, team_execution('b' * 32), 'ev-7', 'rq-7')
check(
    'the same event id under another execution id counts as a new call',
    bucket(on_disk()).get('turns') == fixed['turns'] + 1,
    bucket(on_disk()),
)

# 4. Snapshots kept in memory have a ceiling, and the oldest leave first.
saved_cap = us._TEAM_SNAPSHOTS_MAX
us._TEAM_SNAPSHOTS_MAX = 50
try:
    run_c = team_execution('c' * 32, turn='tu_2')
    for n in range(120):
        flash(10, 1, run_c, f'cap-{n}')
    held = len(us._TEAM_SNAPSHOTS)
    check('memory holds at most the cap', held == 50, held)
    turns_now = bucket(on_disk()).get('turns')
    flash(10, 1, run_c, 'cap-119')
    check(
        'a recent observation is still recognised as a replay',
        bucket(on_disk()).get('turns') == turns_now,
    )
finally:
    us._TEAM_SNAPSHOTS_MAX = saved_cap

# 5. A file from an older version: its team snapshots are dropped, everything else stays.
us._TEAM_SNAPSHOTS.clear()
today = us._today()


def entry(tokens_in, tokens_out, **more):
    return {'day': today, 'in': tokens_in, 'out': tokens_out, 'cost': 0.0, **more}


old_team = {hashlib.sha256(str(n).encode()).hexdigest(): entry(1200, 300) for n in range(5000)}
improvement = {'improvement:' + 'f' * 64: entry(5, 6, turns=1, observations={})}
kept_run = {us._EXECUTION_PREFIX + 'e' * 64: entry(7, 8)}
totals = {FLASH: {'in': 6_000_000, 'out': 1_500_000, 'turns': 5000, 'cost': 1.25}}


def write_old_file(snaps):
    body = {'days': {today: dict(totals)}, 'total': dict(totals), 'event_snapshots': snaps}
    USAGE.write_text(json.dumps(body), encoding='utf-8')


write_old_file({**old_team, **improvement, **kept_run})
big = size()
report = us.summary()
check(
    'summary() reads the totals of an old file unchanged',
    report['all_time']['total']['turns'] == 5000
    and us.summary()['today']['total']['in'] == 6_000_000,
)
removed = us.compact()
doc = on_disk()
check('compact() removes exactly the old team snapshots', removed == 5000, removed)
check(
    'improvement and execution snapshots are kept',
    set(snapshots(doc)) == set(improvement) | set(kept_run),
    list(snapshots(doc))[:4],
)
check(
    'totals and days are untouched by compact()',
    doc.get('total') == totals and doc.get('days') == {today: totals},
)
check('the file is small again', size() < big / 50, (big, size()))
check('a second compact() finds nothing to do', us.compact() == 0)

# 6. Without compact(), the first record() cleans an old file in the same way.
write_old_file(dict(old_team))
us.record('anthropic-cli', 'opus', 900, 200)
doc = on_disk()
check(
    'a plain chat turn rewrites the old file without the team snapshots',
    not snapshots(doc) and size() < big / 50,
    size(),
)
check(
    'and still counts itself on top of the old totals',
    bucket(doc, 'anthropic-cli|opus').get('turns') == 1 and bucket(doc).get('turns') == 5000,
    doc.get('total'),
)

# 7. An execution that is not a team run still keeps its snapshot in the file.
# The app does not produce one today (improvement work records as anthropic-cli and goes its own
# way), but this path has to keep working because such execution ids survive a restart.
trial = {
    'experiment_id': 'exp1',
    'trial_id': 'tr1',
    'case_id': 'c1',
    'variant': 'candidate',
    'repeat': 1,
    'attempt': 1,
    'execution_id': 'improvement_trial:tr1',
    'role': 'solver',
    'purpose': 'improve_probe',
    'learning_origin': 'trial',
}
flash(300, 30, trial, 'trial-ev', 'trial-rq')
stored = snapshots(on_disk())
check(
    'a non-team execution snapshot is persisted under its own prefix',
    len(stored) == 1 and next(iter(stored)).startswith(us._EXECUTION_PREFIX),
    list(stored),
)
turns_now = bucket(on_disk()).get('turns')
us._TEAM_SNAPSHOTS.clear()  # like a restart: only the file can stop the double count now
flash(300, 30, trial, 'trial-ev', 'trial-rq')
check(
    'its replay after a restart is still not counted twice',
    bucket(on_disk()).get('turns') == turns_now,
)
check(
    'and it survives compact()',
    us.compact() == 0 and len(snapshots(on_disk())) == 1,
)

print()
if fails:
    print(f'{len(fails)} FAILED: {fails}')
    raise SystemExit(1)
print('ALL OK')
