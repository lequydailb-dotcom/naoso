"""Phase G2 of GitHub from chat: the quality gate in front of every push (spec section 7).

Run with `python tests/run.py github_gate`. No network, but git and bash must be installed.

Acceptance criteria covered:
  5. A failing local check blocks the push: `ok` is False and the failing command is named.
  6. A diff carrying a token is stopped before the commit, and the report never prints the token.
  7. A diff adding `@pytest.mark.skip` or touching a workflow is flagged, so auto-merge halts.
Besides that: repo rules go to every engine (trimmed, paths included); CI commands are taken from
the workflows minus steps that must never run on the owner's machine; a tool that is not
installed is "skipped", never "passed"; lockfiles stay out of the 400 line diff limit.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-gate-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import github_gate as gate  # noqa: E402

_failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failures.append(name)


def git(args, cwd):
    return subprocess.run(['git'] + args, cwd=cwd, capture_output=True, text=True, check=True)


def make_repo(files):
    """A fresh git repo on `main` with `files` (path -> text) in a single commit."""
    folder = tempfile.mkdtemp(prefix='gate-repo-')
    git(['init', '-q', '-b', 'main'], folder)
    git(['config', 'user.email', 't@t'], folder)
    git(['config', 'user.name', 'T'], folder)
    for name, text in files.items():
        path = Path(folder, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
    git(['add', '-A'], folder)
    git(['commit', '-qm', 'init'], folder)
    return folder


def one_file_diff(path, hunk_lines, change='edit'):
    """Smallest unified diff touching one file, enough for the scanners.

    `change` is 'edit' (both sides exist), 'add' (new file) or 'delete' (file removed)."""
    old_side = '/dev/null' if change == 'add' else f'a/{path}'
    new_side = '/dev/null' if change == 'delete' else f'b/{path}'
    mode_line = {'add': 'new file mode 100644\n', 'delete': 'deleted file mode 100644\n'}
    header = f'diff --git a/{path} b/{path}\n' + mode_line.get(change, '')
    return header + f'--- {old_side}\n+++ {new_side}\n' + hunk_lines


def run_lines(workflow, **host):
    return [command['run'] for command in gate.commands_from_workflow(workflow, **host)]


def _yaml_step(step):
    """One `- key: value` workflow step; a run with several lines becomes a `|` block."""
    rows = []
    for key, value in step.items():
        lead = '      - ' if not rows else '        '
        if '\n' in value:
            body = ''.join(f'          {line}\n' for line in value.split('\n'))
            rows.append(f'{lead}{key}: |\n{body}')
        else:
            rows.append(f'{lead}{key}: {value}\n')
    return ''.join(rows)


def workflow_yaml(jobs, preamble=''):
    """A GitHub Actions workflow triggered on push and pull_request.

    `jobs` maps a job name to (runs-on value, extra job lines, list of step dicts)."""
    text = preamble + 'on: [push, pull_request]\njobs:\n'
    for job, (runs_on, extra, steps) in jobs.items():
        text += f'  {job}:\n    runs-on: {runs_on}\n' + extra + '    steps:\n'
        text += ''.join(_yaml_step(step) for step in steps)
    return text


CI_WORKFLOW = workflow_yaml(
    {
        'test': (
            'ubuntu-latest',
            '',
            [
                {'uses': 'actions/checkout@v4'},
                {'name': 'Install system deps', 'run': 'sudo apt-get install -y ffmpeg'},
                {'name': 'Install', 'run': 'npm ci'},
                {'name': 'Lint', 'run': 'npm run lint'},
                {'name': 'Test', 'run': 'npm test\necho done'},
                {'name': 'Matrix thing', 'run': 'echo ${{ matrix.os }}'},
                {'name': 'Deploy', 'if': "github.ref == 'refs/heads/main'", 'run': './deploy.sh'},
                {'name': 'Publish', 'run': 'npm publish'},
            ],
        )
    },
    preamble='\nname: CI\n',
)

# A job meant for another OS cannot pass here: once a macos-latest install smoke test hung on a
# Linux VPS and held up pushing a README edit. Those jobs belong to real CI runners.
MULTI_OS_WORKFLOW = workflow_yaml(
    {
        'linux': ('ubuntu-latest', '', [{'run': 'make test'}]),
        'mac': ('macos-latest', '', [{'run': 'bash packaging/macos/bootstrap.sh'}]),
        'win': ('[self-hosted, windows-2022]', '', [{'run': './build.ps1'}]),
        'mixed': (
            'ubuntu-latest',
            '',
            [{'shell': 'pwsh', 'run': 'Get-ChildItem'}, {'run': 'echo linux-step'}],
        ),
        'matrix': (
            '${{ matrix.os }}',
            '    strategy:\n      matrix:\n        os: [macos-14, windows-latest]\n',
            [{'run': 'echo matrix-step'}],
        ),
        'anywhere': ('self-hosted', '', [{'run': 'echo unknown-runner'}]),
    }
)

FAKE_TOKEN = 'ghp_' + 'A1b2C3d4' * 5

SECRET_DIFF = (
    one_file_diff('config.py', f'@@ -1,0 +2,1 @@\n+TOKEN = "{FAKE_TOKEN}"\n')
    + one_file_diff('.env', '@@ -0,0 +1 @@\n+X=1\n', change='add')
    + one_file_diff('.env.example', '@@ -0,0 +1 @@\n+X=\n', change='add')
)

CHEAT_DIFF = (
    one_file_diff(
        'tests/test_x.py',
        '@@ -1,2 +1,3 @@\n+@pytest.mark.skip(reason="flaky")\n def test_a():\n-def test_b():\n',
    )
    + one_file_diff(
        '.github/workflows/ci.yml', '@@ -3 +3 @@\n-      run: pytest\n+      run: pytest || true\n'
    )
    + one_file_diff('tests/test_old.py', '@@ -1 +0,0 @@\n-def test_old(): pass\n', change='delete')
    + one_file_diff('setup.cfg', '@@ -1 +1 @@\n+fail_under = 10\n')
    + one_file_diff('web/app.ts', '@@ -0,0 +1 @@\n+// @ts-nocheck\n')
)

# Each kind the cheat scanner must raise for CHEAT_DIFF, with the label printed for it.
EXPECTED_CHEATS = (
    ('criterion 7: an added skip marker is flagged', 'test skipped'),
    ('criterion 7: an edited workflow is flagged', 'workflow edited'),
    ('a deleted test file is flagged', 'test file deleted'),
    ('a removed test function is flagged', 'test removed'),
    ('a loosened coverage threshold is flagged', 'coverage threshold changed'),
    ('a file-wide lint disable is flagged', 'lint disabled for a whole file'),
)


def check_repo_rules():
    """Section 7.1. Returns the repo, reused later as a scratch folder for run_checks."""
    rules_repo = make_repo(
        {'AGENTS.md': 'Rule A\n' * 10, 'CLAUDE.md': 'x' * 9000, 'src/a.py': 'a = 1\n'}
    )
    rules = gate.repo_rules(rules_repo)
    check(
        'rule files are found',
        [Path(path).name for path in rules['files']] == ['AGENTS.md', 'CLAUDE.md'],
    )
    check(
        'rules are trimmed to the ceiling',
        len(rules['text']) <= gate.RULES_MAX_CHARS + 200 and '[...]' in rules['text'],
    )
    check(
        'a repo without rule files gives nothing',
        gate.repo_rules(tempfile.mkdtemp())['text'] == '',
    )
    return rules_repo


def check_workflow_commands():
    """Section 7.2: which CI steps are worth running locally."""
    ci_steps = run_lines(CI_WORKFLOW)
    check(
        'CI run steps are read in order',
        ci_steps[:3] == ['npm ci', 'npm run lint', 'npm test\necho done'],
    )
    unsafe_markers = ('sudo', '${{', 'deploy', 'publish')
    check(
        'sudo, ${{ }}, main-only and publish steps are left out',
        not any(marker in step for step in ci_steps for marker in unsafe_markers),
    )
    schedule_only = (
        "on:\n  schedule:\n    - cron: '0 0 * * *'\njobs:\n  a:\n    steps:\n      - run: make\n"
    )
    check(
        'a workflow that only runs on schedule gives nothing',
        gate.commands_from_workflow(schedule_only) == [],
    )
    check(
        'broken YAML gives nothing instead of crashing',
        gate.commands_from_workflow('on: [push\njobs: {') == [],
    )

    on_linux = run_lines(MULTI_OS_WORKFLOW, host='linux')
    check(
        'a Linux machine skips macOS and Windows jobs',
        on_linux == ['make test', 'echo linux-step', 'echo unknown-runner'],
    )
    check('a pwsh step is skipped off Windows', 'Get-ChildItem' not in on_linux)
    on_mac = run_lines(MULTI_OS_WORKFLOW, host='macos')
    check(
        'a Mac still runs its own job and the matrix one',
        'bash packaging/macos/bootstrap.sh' in on_mac
        and 'echo matrix-step' in on_mac
        and 'make test' not in on_mac,
    )
    on_windows = run_lines(MULTI_OS_WORKFLOW, host='windows')
    check(
        'Windows runs its own job and the matrix one, not the Ubuntu ones',
        './build.ps1' in on_windows
        and 'echo matrix-step' in on_windows
        and 'make test' not in on_windows,
    )
    check("this machine's family is known", gate.host_os() in ('linux', 'macos', 'windows'))

    node_repo = make_repo(
        {
            '.github/workflows/ci.yml': CI_WORKFLOW,
            'package.json': json.dumps({'scripts': {'test': 'x', 'typecheck': 'tsc'}}),
        }
    )
    suggested = [command['run'] for command in gate.suggest_checks(node_repo)]
    check(
        'manifest commands CI does not cover are added',
        'npm run typecheck' in suggested and suggested.count('npm test\necho done') == 1,
    )
    python_repo = make_repo(
        {
            'pyproject.toml': "[project]\nname='x'\n",
            'tests/test_a.py': 'def test_a():\n    assert 1\n',
        }
    )
    check(
        'a Python repo with tests gets pytest',
        any('pytest' in command['run'] for command in gate.suggest_checks(python_repo)),
    )


def check_running_commands(scratch_repo):
    results = gate.run_checks(
        scratch_repo,
        [
            {'name': 'ok', 'run': 'true'},
            {'name': 'missing', 'run': 'definitely-not-a-tool-xyz --x'},
            {'name': 'bad', 'run': 'echo boom; exit 3'},
            {'name': 'never', 'run': 'true'},
        ],
    )
    passed, missing, failed = results[0], results[1], results[2]
    check('a passing command passes', passed['status'] == 'pass')
    check('a missing tool is skipped, not passed', missing['status'] == 'skipped')
    check(
        'a real failure fails and keeps its output',
        failed['status'] == 'fail' and 'boom' in failed['output'],
    )
    check('checks stop at the first real failure', len(results) == 3)
    check(
        'ModuleNotFoundError counts as could-not-run',
        gate.classify(1, "ModuleNotFoundError: No module named 'x'") == 'skipped',
    )
    slow = gate.run_checks(scratch_repo, [{'name': 'slow', 'run': 'sleep 30'}], timeout_s=10)[0]
    check(
        'a command over the time budget is stopped and fails',
        slow['status'] == 'fail' and slow['seconds'] < 25,
    )


def check_secret_scan():
    """Section 7.3."""
    findings = gate.secret_scan(SECRET_DIFF)
    check(
        'criterion 6: a GitHub token in an added line is found',
        any(item['kind'] == 'GitHub token' and item['line'] == 2 for item in findings),
    )
    check(
        'an added .env file is flagged, .env.example is not',
        any(item['path'] == '.env' for item in findings)
        and not any(item['path'] == '.env.example' for item in findings),
    )
    check('a finding never repeats the secret', FAKE_TOKEN not in json.dumps(findings))
    removed_secret = one_file_diff('a', f"@@ -1 +0,0 @@\n-T = '{FAKE_TOKEN}'\n")
    check('a removed secret is not a finding', gate.secret_scan(removed_secret) == [])
    other_secrets = (
        'sk-ant-' + 'x' * 30,
        'AKIA' + 'ABCDEFGHIJKLMNOP',
        '-----BEGIN OPENSSH PRIVATE KEY-----',
    )
    for secret in other_secrets:
        added = one_file_diff('f', f'@@ -0,0 +1 @@\n+{secret}\n')
        check(f'detects {secret[:12]}...', bool(gate.secret_scan(added)))


def check_cheat_scan():
    """Section 7.4: edits that make tests pass without fixing anything."""
    found_kinds = {item['kind'] for item in gate.cheat_scan(CHEAT_DIFF)}
    for label, kind in EXPECTED_CHEATS:
        check(label, kind in found_kinds)
    plain_edit = one_file_diff('src/a.py', '@@ -1 +1 @@\n-a = 1\n+a = 2\n')
    check('an ordinary code change is not flagged', gate.cheat_scan(plain_edit) == [])
    renamed_test = one_file_diff('t/test_a.py', '@@ -1 +1 @@\n-def test_old():\n+def test_new():\n')
    removals = [item for item in gate.cheat_scan(renamed_test) if item['kind'] == 'test removed']
    check("renaming a test (one removed, one added) is not 'test removed'", not removals)


def check_diff_size():
    """Section 7.6: a regenerated lockfile must not trip the size limit."""
    lockfile_part = one_file_diff(
        'package-lock.json', ''.join(f'+l{index}\n' for index in range(900))
    )
    code_part = one_file_diff('src/a.py', ''.join(f'+x{index}\n' for index in range(12)))
    check(
        'lockfile lines do not count toward the diff size',
        gate.diff_size(lockfile_part + code_part) == 12,
    )


def check_gate_end_to_end():
    work = make_repo({'src/a.py': 'a = 1\n', 'check.sh': "grep -q 'a = 2' src/a.py\n"})
    checks = [{'name': 'check', 'run': 'bash check.sh'}]
    source = Path(work, 'src/a.py')

    source.write_text('a = 3\n', encoding='utf-8')
    report = gate.run_gate(work, 'main', checks)
    check(
        'criterion 5: a failing local check means no push',
        report['ok'] is False and report['failed'][0]['name'] == 'check',
    )
    check('the summary names the failing command', 'bash check.sh' in gate.summary(report))

    source.write_text('a = 2\n', encoding='utf-8')
    report = gate.run_gate(work, 'main', checks)
    check(
        'passing checks and a clean diff mean ok',
        report['ok'] is True and not report['merge_block'] and report['diff_lines'] == 2,
    )

    leaked = Path(work, 'src/secret.py')
    leaked.write_text(f'T = "{FAKE_TOKEN}"\n', encoding='utf-8')
    report = gate.run_gate(work, 'main', checks)
    check(
        'criterion 6: an untracked file with a token blocks the gate',
        report['ok'] is False and report['secrets'],
    )
    check('checks do not even run when a secret is found', report['checks'] == [])
    leaked.unlink()

    report = gate.run_gate(work, 'main', [])
    check('no change at all is reported as empty', report['ok'] is True)
    git(['checkout', '-q', '--', '.'], work)
    check(
        'the gate leaves no stray changes behind', gate.run_gate(work, 'main', [])['empty'] is True
    )


scratch_repo = check_repo_rules()
check_workflow_commands()
check_running_commands(scratch_repo)
check_secret_scan()
check_cheat_scan()
check_diff_size()
check_gate_end_to_end()

print()
if not _failures:
    print('TẤT CẢ PASS')
else:
    print(f'FAIL {len(_failures)} test: ' + ', '.join(_failures))
    sys.exit(1)
