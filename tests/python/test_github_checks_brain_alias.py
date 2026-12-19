"""The chat's pre-push gate uses the saved "Check commands" however the brain happens to be spelled.

Run with: python tests/run.py github_checks_brain_alias      (no network, no git)

The bug: the dashboard stored a repo record under the brain folder ("/brains/Brain Default")
while a chat turn handed the alias "brain" to `github_work.after_turn`. `github_repos.find`
compared the two strings, missed the record, and the gate fell back to the commands read from CI.
For the same reason the GitHub card on the Connections page (`local_view` -> `list_local`) showed
nothing. CI commands also ignored `working-directory`, so a repo whose app lives in a subfolder
ran `npm ci` at the root and failed every time; saved commands were the workaround.

Pinned here:
  1. find / list_local / local_view match a record stored under the folder when asked with the
     alias, and the other way round
  2. another brain's folder never matches the alias (nothing is folded into the default brain)
  3. gate_repo called with the alias runs the SAVED commands
  4. CI commands start in the step's working-directory, else the job's defaults.run, else the
     workflow's
  5. a working-directory containing an expression is left to CI; Windows uses `cd /d`
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-gh-alias-')
brains_dir = Path(tempfile.mkdtemp(prefix='naota-gh-alias-brains-'))
os.environ['BRAINS_DIR'] = str(brains_dir)

import brain_ident  # noqa: E402
import github_gate  # noqa: E402
import github_repos  # noqa: E402
import github_work  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = f'  {str(detail)[:400]}' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


default_brain = brains_dir / 'Brain Default'
shop_brain = brains_dir / 'Shop'
for folder in (default_brain, shop_brain):
    folder.mkdir(parents=True)
brain_ident.set_default_dir(lambda: default_brain)

SAVED_CHECKS = [
    {'name': 'install web', 'run': 'cd web && npm ci'},
    {'name': 'test web', 'run': 'cd web && npm test'},
]


def store_repo(repo_id, brain, full_name, clone, folder_id, **extra):
    record = {
        'id': repo_id,
        'brain': brain,
        'full_name': full_name,
        'path': str(brains_dir / clone),
        'folder_id': folder_id,
        'default_branch': 'main',
    }
    record.update(extra)
    github_repos._put(record)


def found_id(brain, full_name):
    return (github_repos.find(brain, full_name) or {}).get('id')


def local_ids(brain):
    return [record['id'] for record in github_repos.list_local(brain)]


store_repo('r1', str(default_brain), 'owner/app', 'clone', 'f1', checks=SAVED_CHECKS)
store_repo('r2', str(shop_brain), 'owner/shop', 'clone2', 'f2')

# 1. One brain, two spellings.
check(
    '1. find by alias sees a record stored under the folder', found_id('brain', 'owner/app') == 'r1'
)
check('1. find by folder still works', found_id(str(default_brain), 'owner/app') == 'r1')
check(
    '1. list_local by alias lists it',
    local_ids('brain') == ['r1'],
    github_repos.list_local('brain'),
)
check(
    '1. the GitHub card (local_view) lists it',
    [view['full_name'] for view in github_repos.local_view('brain')] == ['owner/app'],
)
store_repo('r3', 'brain', 'owner/lib', 'clone3', 'f3')
check(
    '1. and the reverse: a record stored under the alias is found by folder',
    found_id(str(default_brain), 'owner/lib') == 'r3',
)

# 2. Nothing is folded together.
check(
    "2. another brain's repo is not found by the alias",
    github_repos.find('brain', 'owner/shop') is None,
)
check('2. nor is it listed under the alias', 'r2' not in local_ids('brain'))
check(
    '2. an unknown folder matches nothing',
    github_repos.find(str(brains_dir / 'gone'), 'owner/app') is None,
)

# 3. The gate runs the saved commands.
gate_call = {}
originals = (github_work.fingerprint, github_work._has_work, github_gate.run_gate)
github_work.fingerprint = lambda worktree: 'fp-1'
github_work._has_work = lambda repo: True


def recording_gate(worktree, base, checks=None, **kwargs):
    gate_call['checks'] = checks
    return {'ok': True}


github_gate.run_gate = recording_gate
try:
    worktree = tempfile.mkdtemp(prefix='naota-gh-alias-wt-')
    job = {'full_name': 'owner/app', 'worktree': worktree, 'repo_id': 'r1'}
    github_work.gate_repo('sid-1', 'brain', job, force=True)
finally:
    github_work.fingerprint, github_work._has_work, github_gate.run_gate = originals
check(
    '3. the gate ran the saved commands',
    gate_call.get('checks') == SAVED_CHECKS,
    gate_call.get('checks'),
)

# 4. working-directory handling.
WORKFLOW = """
on: [push, pull_request]
defaults:
  run:
    working-directory: app
jobs:
  web:
    runs-on: ubuntu-latest
    defaults:
      run:
        working-directory: web
    steps:
      - run: npm ci
      - name: lint docs
        working-directory: docs site
        run: npm run lint
      - name: multi
        run: |
          npm test
          npm run build
  api:
    runs-on: ubuntu-latest
    steps:
      - run: pytest
      - name: root
        working-directory: .
        run: make check
      - name: from CI only
        working-directory: ${{ github.workspace }}/x
        run: echo x
"""


def commands_by_name(workflow, host):
    return {
        item['name']: item['run']
        for item in github_gate.commands_from_workflow(workflow, host=host)
    }


linux = commands_by_name(WORKFLOW, 'linux')
check(
    '4. the job defaults.run.working-directory applies',
    linux.get('npm ci') == 'cd web && npm ci',
    linux,
)
check(
    "4. a step's own working-directory wins, and is quoted",
    linux.get('lint docs') == "cd 'docs site' && npm run lint",
    linux,
)
check(
    '4. a multi-line step begins with its own cd line',
    linux.get('multi') == 'cd web\nnpm test\nnpm run build',
    linux,
)
check(
    '4. the workflow defaults.run applies when the job has none',
    linux.get('pytest') == 'cd app && pytest',
    linux,
)
check("4. working-directory '.' runs at the root", linux.get('root') == 'make check', linux)

# 5. Expressions and Windows.
check('5. an expression in working-directory is left to CI', 'from CI only' not in linux, linux)
windows = commands_by_name(
    WORKFLOW.replace('runs-on: ubuntu-latest', 'runs-on: windows-latest'), 'windows'
)
check('5. Windows uses cd /d', windows.get('npm ci') == 'cd /d "web" && npm ci', windows)
bare = github_gate.commands_from_workflow(
    'on: [push]\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: make\n',
    host='linux',
)
check(
    '5. without working-directory the command is untouched',
    [item['run'] for item in bare] == ['make'],
    bare,
)

for relative in (
    'server/github_gate.py',
    'server/github_repos.py',
    'tests/python/test_github_checks_brain_alias.py',
):
    text = (ROOT / relative).read_text(encoding='utf-8')
    check(f'{relative} contains no long dash', chr(0x2014) not in text and chr(0x2013) not in text)

if failures:
    raise SystemExit(f'{len(failures)} check(s) failed: {failures}')
print('all ok')
