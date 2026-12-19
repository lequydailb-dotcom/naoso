"""Self-update of the `claude-agent-sdk` package, and the limits around it (2026-11-10).

Run alone: python tests/run.py sdk_update

Once a day, behind the same switch as the Claude Code update, server/sdk_update.py moves the SDK
to a newer release within the series already installed. Because that means installing code from
the Internet into the server's Python, the limits are pinned here: which releases qualify, that
no other package can move along with it, that a release failing its smoke check is undone and
never retried, and that a Docker install is not touched at all.
"""

from _paths import ROOT  # noqa: E402
import json
import os
import sys
from pathlib import Path
from tempfile import mkdtemp
from time import gmtime, strftime

STATE_DIR = Path(mkdtemp(prefix='naota-sdkupd-'))
os.environ['NAOTA_STATE_DIR'] = str(STATE_DIR)
os.environ.pop('NAOTA_CLAUDE_AUTO_UPDATE', None)

import sdk_update as su  # noqa: E402

failures = []


def check(label, passed, detail=None):
    note = '' if passed or detail is None else f'  [{detail}]'
    print(f'{"ok  " if passed else "FAIL"} {label}{note}')
    if not passed:
        failures.append(label)


NOW = 1_800_000_000.0
DAY = 86400


def published(days_ago, yanked=False, py='>=3.10'):
    stamp = strftime('%Y-%m-%dT%H:%M:%S', gmtime(NOW - days_ago * DAY)) + '.000000Z'
    wheel = {'upload_time_iso_8601': stamp, 'yanked': yanked, 'requires_python': py}
    wheel['filename'] = 'x.whl'
    return [wheel]


RELEASES = {
    '0.2.110': published(60),
    '0.2.116': published(50),
    '0.2.121': published(40),
    '0.2.170': published(20),
    '0.2.179': published(4),
    '0.2.180': published(1),  # still inside the cool-down
    '0.2.178': published(6, yanked=True),  # withdrawn by the publisher
    '0.2.181rc1': published(30),  # release candidate
    '0.3.0': published(30),  # a different series
    '1.0.0': published(30),
    '0.2.177': [],  # nothing uploaded
}


def pick(current, releases=RELEASES, at=NOW, **kw):
    return su.pick(current, releases, at, **kw)


# Part 1: which release qualifies
check('newest release of the same series that has cooled down', pick('0.2.116') == '0.2.179')
check('a release younger than the cool-down is not taken', pick('0.2.179') == '')
check('it is taken once it has cooled down', pick('0.2.179', at=NOW + 3 * DAY) == '0.2.180')
check('never the next minor or major series', pick('0.2.180', at=NOW + 30 * DAY) == '')
check('a yanked release is skipped', pick('0.2.177', {'0.2.178': published(6, yanked=True)}) == '')
check('a pre-release is skipped', pick('0.2.180', {'0.2.181rc1': published(30)}) == '')
check('never a downgrade', pick('0.2.180', {'0.2.116': published(50)}) == '')
check('a version remembered as bad is skipped', pick('0.2.116', bad=['0.2.179']) == '0.2.170')
check(
    'a release that needs a newer Python is skipped',
    pick('0.2.116', {'0.2.170': published(20, py='>=3.99')}) == '',
)
check(
    'an installed version we cannot read moves nowhere',
    pick('0.2.116.dev1') == '' and pick('') == '',
)
check(
    'a release with no upload time is not trusted',
    pick('0.2.116', {'0.2.170': [{'yanked': False}]}) == '',
)
check('the cool-down is at least three days', su.COOLDOWN_S >= 3 * DAY)

# Part 2: every other package stays where requirements.txt pins it
requirements = (ROOT / 'requirements.txt').read_text(encoding='utf-8')
pins = su.constraints_text(requirements)
check(
    'constraints carry the exact pins of requirements.txt',
    'fastapi==' in pins and 'starlette==' in pins,
    pins,
)
check('constraints leave the SDK itself free', 'claude-agent-sdk' not in pins, pins)
check('constraints skip comments and ranges', '#' not in pins and '>=' not in pins, pins)
sample = 'uvicorn[standard]==0.51.0  # x\nfoo>=1\n# bar==2\nclaude-agent-sdk==0.2.116\n'
check(
    'constraints_text on its own: extras and trailing comments',
    su.constraints_text(sample) == 'uvicorn==0.51.0\n',
)
sdk_lines = [
    line for line in requirements.splitlines() if line.strip().startswith('claude-agent-sdk')
]


def one_series(spec):
    return '==' in spec or ('>=' in spec and ',<' in spec.replace(' ', ''))


check(
    'requirements.txt keeps the SDK inside one series (a floor and a ceiling, or an exact pin)',
    len(sdk_lines) == 1 and one_series(sdk_lines[0]),
    sdk_lines,
)

# Part 3: update() with pip, the smoke check and the installed version all faked
world = {'v': '0.2.116', 'pip': [], 'smoke': []}
su.installed = lambda: world['v']


def fake_pip(version, constraints):
    world['pip'].append((version, bool(constraints.strip())))
    if version in world.get('pip_fail', ()):
        return False, 'no matching distribution'
    world['v'] = version
    return True, ''


def fake_smoke(version):
    world['smoke'].append(version)
    passed = version not in world.get('smoke_fail', ())
    return passed, 'ClaudeAgentOptions lost fields: hooks'


def update(fetch=lambda: RELEASES):
    return su.update('auto', fetch=fetch, pip_install=fake_pip, smoke=fake_smoke, now=NOW)


def saved_attempt():
    return json.loads((STATE_DIR / 'sdk-update.json').read_text(encoding='utf-8'))


out = update()
check(
    'a newer release is installed and reported',
    out['ok']
    and out['changed']
    and (out['from'], out['to'], world['v']) == ('0.2.116', '0.2.179', '0.2.179'),
    out,
)
check(
    'pip ran under the constraints, and the new version was checked',
    world['pip'] == [('0.2.179', True)] and world['smoke'] == ['0.2.179'],
    world,
)
attempt = saved_attempt()
check('the attempt is stored', attempt.get('to') == '0.2.179' and attempt.get('ts') == NOW, attempt)
check('not due again for a day', not su.due(NOW + 3600) and su.due(NOW + su.PERIOD_S + 1))
out = update()
check(
    'already current: ok, nothing installed',
    out['ok'] and not out['changed'] and len(world['pip']) == 1,
    out,
)

# The smoke check fails: the old version goes back and the new one is marked bad.
world.update(v='0.2.116', pip=[], smoke=[], smoke_fail=('0.2.179',))
out = update()
check(
    'a release that fails its check is rolled back',
    not out['ok']
    and out.get('rolled_back')
    and world['v'] == '0.2.116'
    and world['pip'] == [('0.2.179', True), ('0.2.116', True)],
    (out, world),
)
reason = out.get('error', '')
check('the error says the check failed', 'check' in reason or 'chạy thử' in reason, out)
check('the bad version is remembered', out.get('bad') == ['0.2.179'], out)
world.update(pip=[], smoke=[])
out = update()
check(
    'next day it is skipped and the one before is tried',
    out['ok'] and out['to'] == '0.2.170' and world['pip'] == [('0.2.170', True)],
    (out, world),
)

# pip cannot install the new release.
(STATE_DIR / 'sdk-update.json').unlink()
world.update(v='0.2.116', pip=[], smoke=[], smoke_fail=(), pip_fail=('0.2.179',))
out = update()
check(
    'a pip failure reinstalls the old version and runs no check',
    not out['ok']
    and world['v'] == '0.2.116'
    and world['smoke'] == []
    and world['pip'][-1][0] == '0.2.116',
    (out, world),
)


# PyPI cannot be reached.
def offline():
    raise OSError('network down')


world.update(pip=[], pip_fail=())
out = update(fetch=offline)
check(
    'PyPI unreachable: an error, nothing installed',
    not out['ok'] and 'network down' in out.get('error', '') and world['pip'] == [],
    out,
)

# A Docker install never updates itself.
import deploy_info  # noqa: E402

real_mode = deploy_info.deploy_mode
deploy_info.deploy_mode = lambda: 'docker'
out = update()
deploy_info.deploy_mode = real_mode
check(
    'the Docker build is left alone',
    out.get('docker') and not out['ok'] and world['pip'] == [],
    out,
)

# The on/off switch.
check('on by default', su.enabled({}))
check('off with the Claude Code switch', not su.enabled({'model': {'claude_auto_update': False}}))
os.environ['NAOTA_CLAUDE_AUTO_UPDATE'] = '0'
check('off with the env var', not su.enabled({}))
del os.environ['NAOTA_CLAUDE_AUTO_UPDATE']

# What the status call reports.
report = su.status()
check(
    'status says what is on disk and what this process loaded',
    set(report) >= {'installed', 'loaded', 'restart_needed'},
    report,
)

# Part 4: the rest of the app actually calls it
main_text = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
check(
    'the daily loop calls it under its switch',
    'sdk_update.enabled() and sdk_update.due()' in main_text,
)
check('it runs on a worker thread', 'asyncio.to_thread(sdk_update.update' in main_text)
check('the Models card gets its status', 'status["sdk"] = sdk_update.status()' in main_text)
dashboard = ROOT / 'dashboard'
console_js = (dashboard / 'console.js').read_text(encoding='utf-8')
dictionaries = [
    json.loads((dashboard / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))
    for lang in ('vi', 'en')
]
for key in (
    'models.cc_sdk_ver',
    'models.cc_sdk_restart',
    'models.cc_sdk_done',
    'models.cc_sdk_fail',
):
    check(
        f'{key}: used by the card, present in both dictionaries',
        key in console_js and all(key in d for d in dictionaries),
    )
check(
    'the PyPI address is fixed, https, and takes no caller input',
    su.PYPI_URL == 'https://pypi.org/pypi/claude-agent-sdk/json',
)

if not failures:
    print('\nOK - test_sdk_update')
else:
    print(f'\nFAIL - {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
