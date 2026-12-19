"""Cleaning up old Codex session logs (codex_log_janitor).

    python tests/run.py codex_log_janitor

Covered: logs older than 7 days are removed and recent ones kept; above the 3 GB cap the oldest
go first; a log written within the last hour is never touched; only `rollout-*` files inside
sessions/ and archived_sessions/ are touched (never config, logins, databases or symlinks); empty
day folders are pruned; every ChatGPT account folder is covered; dry runs; settings.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
import time
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-cxl-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
HOME = tempfile.mkdtemp(prefix='home-')
os.environ['HOME'] = HOME
os.environ['USERPROFILE'] = HOME
for name in (
    'CODEX_HOME',
    'NAOTA_CODEX_LOG_CLEANUP',
    'NAOTA_CODEX_LOG_DAYS',
    'NAOTA_CODEX_LOG_MAX_GB',
):
    os.environ.pop(name, None)

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import codex_log_janitor as cl  # noqa: E402
import plan_accounts  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


NOW = time.time()
DAY = 86400


def age_file(path, days):
    stamp = NOW - days * DAY
    os.utime(path, (stamp, stamp))


def write_log(home, folder, size, age_days, name=None):
    """Create a `size`-byte file under home/folder last written `age_days` ago."""
    if name is None:
        name = f"rollout-{folder.replace('/', '-')}-{size}-{age_days}.jsonl"
    path = Path(home) / folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'x' * size)
    age_file(path, age_days)
    return path


def write_old_file(path, content):
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding='utf-8')
    age_file(path, 90)
    return path


account_one = Path(HOME) / '.codex'
check('account 1 is ~/.codex', [str(home) for home in cl.codex_homes()] == [str(account_one)])

# Age rule.
two_weeks_old = write_log(account_one, 'sessions/2026/12/01', 100, 14)
just_past_limit = write_log(account_one, 'sessions/2026/12/08', 100, 7.1)
yesterday = write_log(account_one, 'sessions/2026/12/14', 100, 1)
archived = write_log(account_one, 'archived_sessions', 100, 30)
config = write_old_file(account_one / 'config.toml', "model = 'x'\n")
login = write_old_file(account_one / 'auth.json', '{}')
not_a_rollout = write_log(account_one, 'sessions/2026/12/01', 100, 40, name='notes.jsonl')
database = write_old_file(account_one / 'state_5.sqlite', b'db')
link_target = write_log(Path(HOME) / 'elsewhere', 'keep', 100, 60, name='rollout-precious.jsonl')
link = account_one / 'sessions' / '2026' / '12' / '01' / 'rollout-link.jsonl'
try:
    link.symlink_to(link_target)
except OSError:  # Windows without the symlink privilege: that check is skipped below
    link = None

dry_run = cl.sweep(now=NOW, dry_run=True)
check('a dry run counts what would go', dry_run['removed'] == 3 and two_weeks_old.exists())
report = cl.sweep(now=NOW)
check('a log not written for 14 days goes', not two_weeks_old.exists())
check('one just past 7 days goes', not just_past_limit.exists())
check('archived sessions follow the same rule', not archived.exists())
check('a log from yesterday stays', yesterday.exists())
check(
    "config, login and Codex's database are never touched",
    config.exists() and login.exists() and database.exists(),
)
check('a file that is not a rollout log is never touched', not_a_rollout.exists())
if link is not None:
    check(
        'a symlink and what it points to are never touched',
        link.is_symlink() and link_target.exists(),
    )
check('the report counts files and bytes', report['removed'] == 3 and report['freed'] == 300)
check(
    'emptied day folders are pruned',
    not (account_one / 'sessions' / '2026' / '12' / '08').exists(),
)
check('sessions/ itself stays', (account_one / 'sessions').is_dir())
check('the report is saved', cl.last_report().get('removed') == 3)

# Size cap: oldest first, but never a log written in the last hour.
capped_home = Path(tempfile.mkdtemp(prefix='codex2-'))
oldest, older, newer = (
    write_log(capped_home, f'sessions/{folder}', 400, days)
    for folder, days in (('a', 5), ('b', 4), ('c', 3))
)
in_progress = write_log(capped_home, 'sessions/d', 400, 0.01)  # written 15 minutes ago
report = cl.sweep(now=NOW, homes=[capped_home], days=7, cap=900)
check(
    'over the cap the oldest go until the rest fits',
    not oldest.exists() and not older.exists() and newer.exists(),
)
folder_report = report['folders'][0]
check('the folder report says why', folder_report['by_size'] == 2 and folder_report['by_age'] == 0)
cl.sweep(now=NOW, homes=[capped_home], days=7, cap=100)
check(
    'a log written in the last hour is never deleted, even over the cap',
    in_progress.exists() and not newer.exists(),
)
check('cap 0 means no cap', cl.plan(capped_home, now=NOW, days=0, cap=0)['doomed'] == [])

# Every ChatGPT account.
second_account = plan_accounts.root() / 'acc2' / 'codex'
second_account_old = write_log(second_account, 'sessions/2026/11/01', 50, 20)
check('extra accounts are covered', str(second_account) in [str(home) for home in cl.codex_homes()])
cl.sweep(now=NOW)
check('their old logs go too', not second_account_old.exists())
os.environ['CODEX_HOME'] = str(capped_home)
check('CODEX_HOME moves account 1', str(capped_home) == str(cl.codex_homes()[0]))
os.environ.pop('CODEX_HOME', None)


# Settings.
def limits_are(days, max_bytes):
    return cl.keep_days() == days and cl.max_bytes() == max_bytes


check('defaults: 7 days, 3 GB', limits_are(7, 3_000_000_000))
os.environ['NAOTA_CODEX_LOG_DAYS'] = 'nonsense'
os.environ['NAOTA_CODEX_LOG_MAX_GB'] = '-2'
check('bad values fall back to the defaults', limits_are(7, 3_000_000_000))
os.environ['NAOTA_CODEX_LOG_DAYS'] = '14'
os.environ['NAOTA_CODEX_LOG_MAX_GB'] = '0.5'
check('both can be changed', limits_are(14, 500_000_000))
for name in ('NAOTA_CODEX_LOG_DAYS', 'NAOTA_CODEX_LOG_MAX_GB'):
    os.environ.pop(name, None)
check('on by default', cl.enabled())
os.environ['NAOTA_CODEX_LOG_CLEANUP'] = '0'
check('NAOTA_CODEX_LOG_CLEANUP=0 turns it off', not cl.enabled())
os.environ.pop('NAOTA_CODEX_LOG_CLEANUP', None)
check('the daily run', cl.INTERVAL_SECONDS == 86400)
usage = cl.usage()
check(
    'usage lists each account folder with its size',
    len(usage['folders']) == 2 and usage['folders'][0]['bytes'] == 100,
)

print()
if failures:
    print(f'FAIL {len(failures)} test: ' + ', '.join(failures))
    sys.exit(1)
print('TẤT CẢ PASS')
