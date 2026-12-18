"""The chat's pre-push gate uses the saved "Check commands" however the brain is spelled.

    python tests/run.py github_checks_brain_alias      (no network, no git)

The bug: the dashboard stored a repo record under the brain's folder ("/brains/Brain Default")
while a chat turn handed the alias "brain" to `github_work.after_turn`. `github_repos.find`
compared the two strings, missed the record, and the gate fell back to commands read from CI.
The GitHub card on the Connections page (`local_view` -> `list_local`) showed nothing for the
same reason. CI commands also ignored `working-directory`, so a repo with its app in a subfolder
ran `npm ci` at the root and failed every time; the saved commands were the workaround.

Pinned here:
  1. find / list_local / local_view match a record stored under the folder when asked with the
     alias, and the other way round
  2. another brain's folder never matches the alias (nothing is folded into the default brain)
  3. gate_repo, called with the alias, runs the SAVED commands
  4. CI commands start in the step's working-directory, else the job's defaults.run, else the
     workflow's
  5. a working-directory holding an expression is left to CI; the Windows form uses `cd /d`
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

_STATE = tempfile.mkdtemp(prefix='naota-gh-alias-')
os.environ['NAOTA_STATE_DIR'] = _STATE
_BRAINS = Path(tempfile.mkdtemp(prefix='naota-gh-alias-brains-'))
os.environ['BRAINS_DIR'] = str(_BRAINS)

import brain_ident  # noqa: E402
import github_gate  # noqa: E402
import github_repos  # noqa: E402
import github_work  # noqa: E402

failures = []


def expect(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


default_dir = _BRAINS / 'Brain Default'
shop_dir = _BRAINS / 'Shop'
for folder in (default_dir, shop_dir):
    folder.mkdir(parents=True)
brain_ident.set_default_dir(lambda: default_dir)

SAVED_CHECKS = [
    {'name': 'install web', 'run': 'cd web && npm ci'},
    {'name': 'test web', 'run': 'cd web && npm test'},
]


def store_repo(repo_id, brain, full_name, clone, folder_id, **extra):
    github_repos._put(
        {
            'id': repo_id,
            'brain': brain,
            'full_name': full_name,
            'path': str(_BRAINS / clone),
            'folder_id': folder_id,
            'default_branch': 'main',
            **extra,
        }
    )


def found_id(brain, full_name):
    return (github_repos.find(brain, full_name) or {}).get('id')


def local_ids(brain):
    return [record['id'] for record in github_repos.list_local(brain)]


store_repo('r1', str(default_dir), 'owner/app', 'clone', 'f1', checks=SAVED_CHECKS)
store_repo('r2', str(shop_dir), 'owner/shop', 'clone2', 'f2')

# -- 1. One brain, two spellings --
expect(
    '1. find with the alias sees the record saved under the folder',
    found_id('brain', 'owner/app') == 'r1',
)
expect('1. find with the folder still works', found_id(str(default_dir), 'owner/app') == 'r1')
expect(
    '1. list_local with the alias lists it',
    local_ids('brain') == ['r1'],
    github_repos.list_local('brain'),
)
expect(
    '1. the GitHub card (local_view) lists it',
    [record['full_name'] for record in github_repos.local_view('brain')] == ['owner/app'],
)
store_repo('r3', 'brain', 'owner/lib', 'clone3', 'f3')
expect(
    '1. and the reverse: a record saved under the alias is found with the folder',
    found_id(str(default_dir), 'owner/lib') == 'r3',
)

# -- 2. Nothing is folded into the default brain --
expect(
    "2. another brain's repo is not found with the alias",
    github_repos.find('brain', 'owner/shop') is None,
)
expect('2. nor listed under it', 'r2' not in local_ids('brain'))
expect(
    '2. an unknown folder matches nothing',
    github_repos.find(str(_BRAINS / 'gone'), 'owner/app') is None,
)

# -- 3. The gate runs the saved commands --
gate_call = {}
originals = (github_work.fingerprint, github_work._has_work, github_gate.run_gate)
github_work.fingerprint = lambda wt: 'fp-1'
github_work._has_work = lambda repo: True


def record_gate(wt, base, checks=None, **kw):
    gate_call['checks'] = checks
    return {'ok': True}


github_gate.run_gate = record_gate
try:
    worktree = tempfile.mkdtemp(prefix='naota-gh-alias-wt-')
    repo_view = {'full_name': 'owner/app', 'worktree': worktree, 'repo_id': 'r1'}
    github_work.gate_repo('sid-1', 'brain', repo_view, force=True)
finally:
    github_work.fingerprint, github_work._has_work, github_gate.run_gate = originals
expect(
    '3. the gate ran the saved commands',
    gate_call.get('checks') == SAVED_CHECKS,
    gate_call.get('checks'),
)

# -- 4. working-directory --
# Workflow-level default "app", job "web" overrides it with "web", job "api" inherits "app".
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
        cmd['name']: cmd['run'] for cmd in github_gate.commands_from_workflow(workflow, host=host)
    }


linux = commands_by_name(WORKFLOW, 'linux')
WORKING_DIRECTORY_CASES = (
    ('4. job defaults.run.working-directory', 'npm ci', 'cd web && npm ci'),
    (
        "4. a step's own working-directory wins, quoted",
        'lint docs',
        "cd 'docs site' && npm run lint",
    ),
    (
        '4. a multi-line step starts with its own cd line',
        'multi',
        'cd web\nnpm test\nnpm run build',
    ),
    ('4. workflow defaults.run when the job has none', 'pytest', 'cd app && pytest'),
    ("4. working-directory '.' runs at the root", 'root', 'make check'),
)
for label, step, expected in WORKING_DIRECTORY_CASES:
    expect(label, linux.get(step) == expected, linux)

# -- 5. Expressions and Windows --
expect('5. an expression in working-directory is left to CI', 'from CI only' not in linux, linux)
windows_workflow = WORKFLOW.replace('runs-on: ubuntu-latest', 'runs-on: windows-latest')
windows = commands_by_name(windows_workflow, 'windows')
expect('5. Windows uses cd /d', windows.get('npm ci') == 'cd /d "web" && npm ci', windows)
no_directory = github_gate.commands_from_workflow(
    'on: [push]\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: make\n',
    host='linux',
)
expect(
    '5. no working-directory: the command is unchanged',
    [cmd['run'] for cmd in no_directory] == ['make'],
    no_directory,
)

for name in (
    'server/github_gate.py',
    'server/github_repos.py',
    'tests/python/test_github_checks_brain_alias.py',
):
    text = (ROOT / name).read_text(encoding='utf-8')
    expect(f'{name} has no long dash', chr(0x2014) not in text and chr(0x2013) not in text)

if failures:
    raise SystemExit(f'{len(failures)} check(s) failed: {failures}')
print('all ok')
