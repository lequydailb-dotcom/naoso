"""What Naota checks in a conversation's worktree before it pushes to GitHub (github-trong-chat-spec,
section 7, phase G2). Naota runs these steps itself; nothing depends on the model remembering them.

    repo_rules      (7.1) the repo's own instructions (AGENTS.md, CLAUDE.md, CONTRIBUTING.md), handed to
                    every engine and not only those that read CLAUDE.md on their own, next to the per-repo
                    lessons Naota has learned (phase G5)
    suggest_checks  (7.2) local check commands taken from the repo's CI workflows and common manifests
    run_checks      runs them under one time limit; a command this machine cannot run at all (missing tool
                    or module) is reported as skipped, left for CI, and never counted as passing
    secret_scan     (7.3) added lines that look like credentials stop the commit
    cheat_scan      (7.4) edits that make CI green without fixing anything: skipped or deleted tests,
                    edited workflows, a loosened coverage bar, lint switched off for a whole file. The push
                    still goes out; auto-merge does not
    diff_size       (7.6) changed lines minus lockfiles and generated files, against a 400-line threshold

run_gate combines them into one report. The scanners work on diff text, so tests need no repository;
the rest only needs git. Nothing here imports FastAPI or main.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

import winproc

RULE_FILES = ('AGENTS.md', 'CLAUDE.md', 'CONTRIBUTING.md', '.github/CONTRIBUTING.md')
# Rule text placed in the prompt per repo; the file paths are always listed so the model can open the rest.
RULES_MAX_CHARS = 4000
# Section 7.2: ten minutes for the whole local run; a repo may set its own.
CHECK_TIMEOUT_S = 600
# How much of a failing command's output is kept for the turn that fixes it.
OUTPUT_TAIL = 6000
# Section 7.6.
DIFF_THRESHOLD = 400

# Files whose changes say nothing about the size of the work.
LOCKFILES = set(
    'package-lock.json yarn.lock pnpm-lock.yaml poetry.lock Pipfile.lock uv.lock Cargo.lock go.sum '
    'composer.lock Gemfile.lock bun.lockb flake.lock'.split()
)
GENERATED = re.compile(
    '|'.join(
        (
            r'\.min\.(js|css)$',
            r'(^|/)(dist|build|vendor)/',
            r'\.snap$',
            r'_pb2\.py$',
            r'\.generated\.',
        )
    )
)


# --- 7.1 the repo's own rules ---


def repo_rules(worktree: str, max_chars: int = RULES_MAX_CHARS) -> Dict[str, Any]:
    """The rule files present in the repo, their text cut to `max_chars` overall.
    Returns {"files": [every path found], "text": the sections that fit}."""
    present = [(rel, Path(worktree) / rel) for rel in RULE_FILES]
    present = [(rel, full) for rel, full in present if full.is_file()]
    sections: List[str] = []
    room = max_chars
    for rel, full in present:
        # Every file is listed below even once the budget is spent, so the model knows it exists.
        body = _read_rule(full) if room > 0 else None
        if body is None:
            continue
        if len(body) > room:
            # Cut on a line boundary and say so.
            body = body[:room].rsplit('\n', 1)[0] + '\n[...]'
        sections.append(f'--- {rel} ---\n{body}')
        room -= len(body)
    return {'files': [str(full) for _rel, full in present], 'text': '\n\n'.join(sections)}


def _read_rule(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding='utf-8', errors='replace').strip()
    except OSError:
        return None


# --- 7.2 local check commands ---

# Steps never run on the owner's machine: they install system-wide, need CI secrets, or publish.
_UNSAFE_STEP_PARTS = (
    r'\$\{\{',
    r'\bsudo\b',
    r'\bapt(-get)?\b',
    r'\bbrew\b',
    r'\bchoco\b',
    r'\bpip3? install\b',
    r'python3? -m pip install',
    r'npm (i|install) -g',
    r'\bcurl\b[^\n]*\|\s*(ba)?sh',
    r'\bwget\b',
    r'\bdocker (push|login)\b',
    r'\bgh release\b',
    r'\bnpm publish\b',
    r'\btwine upload\b',
    r'\bdeploy\b',
    r'\bpublish\b',
    r'\brelease\b',
    r'git push',
    r'GITHUB_TOKEN',
    r'GITHUB_OUTPUT',
    r'GITHUB_ENV',
    r'GITHUB_STEP_SUMMARY',
)
_SKIP_STEP = re.compile('|'.join(_UNSAFE_STEP_PARTS), re.IGNORECASE)
# Conditions meaning "only on the main branch or on events a Naota branch never causes".
_BRANCH_ONLY = re.compile(
    '|'.join(
        (
            r'refs/heads/(main|master)',
            r'github\.ref\s*==',
            r"github\.event_name\s*==\s*'(push|schedule|release)'",
        )
    )
)
_CHANGE_EVENTS = ('push', 'pull_request')


def _workflow_triggers_on_change(on: Any) -> bool:
    """Does the workflow run on push or pull_request, the events a Naota branch produces?"""
    if isinstance(on, str):
        return on in _CHANGE_EVENTS
    if isinstance(on, (list, dict)):
        return any(event in on for event in _CHANGE_EVENTS)
    return False


def host_os() -> str:
    """ "linux", "macos" or "windows": which kind of CI runner this machine can stand in for."""
    if os.name == 'nt':
        return 'windows'
    return 'macos' if sys.platform == 'darwin' else 'linux'


# Checked in this order, so "windows" is decided before the looser patterns.
_RUNNER_FAMILIES = (
    ('windows', re.compile(r'windows|win\d', re.I)),
    ('macos', re.compile(r'mac', re.I)),
    ('linux', re.compile(r'ubuntu|linux|debian|fedora|alpine', re.I)),
)
_MATRIX_REF = re.compile(r'\$\{\{\s*matrix\.([\w-]+)\s*\}\}')


def _family_of(label: Any) -> str:
    text = str(label)
    return next((family for family, pattern in _RUNNER_FAMILIES if pattern.search(text)), '')


def _matrix_values(job: Dict[str, Any], axis: str) -> list:
    """Every value the job's strategy matrix gives `axis`, `include` rows included."""
    strategy = job.get('strategy')
    matrix = (strategy.get('matrix') or {}) if isinstance(strategy, dict) else {}
    if not isinstance(matrix, dict):
        return []
    listed = matrix.get(axis)
    values = list(listed) if isinstance(listed, list) else []
    extra_rows = matrix.get('include')
    if isinstance(extra_rows, list):
        values += [row.get(axis) for row in extra_rows if isinstance(row, dict)]
    return values


def runner_os(job: Dict[str, Any]) -> set:
    """The OS families a job's `runs-on` asks for; empty when unknown (self-hosted runners, an
    expression that cannot be resolved here)."""
    wanted = job.get('runs-on')
    if isinstance(wanted, dict):
        wanted = wanted.get('labels') or wanted.get('group') or ''
    families = set()
    for label in wanted if isinstance(wanted, list) else [wanted]:
        reference = _MATRIX_REF.fullmatch(str(label or '').strip())
        candidates = _matrix_values(job, reference.group(1)) if reference else [label]
        for value in candidates:
            family = _family_of(value) if value else ''
            if family:
                families.add(family)
    return families


_WIN_SHELLS = ('pwsh', 'powershell', 'cmd')
_ROOT_DIRS = ('', '.', './', '.\\')


def _default_dir(node: Any) -> str:
    """`defaults.run.working-directory` of a workflow or job, or ''."""
    current = node
    for key in ('defaults', 'run'):
        current = current.get(key) if isinstance(current, dict) else None
    if not isinstance(current, dict):
        return ''
    return str(current.get('working-directory') or '').strip()


def _in_dir(run: str, wd: str, host: str) -> str:
    """`run` started from the folder CI would start it in.

    An app living in a subfolder (`working-directory: web`) used to have its `npm ci` run at the repo
    root, fail every time, and so block pushes from chat. run_checks uses `bash -e`, which stops when
    the cd fails; cmd gets a single line, with /d so the cd may change drive."""
    folder = wd.strip()
    if folder in _ROOT_DIRS:
        return run
    if host == 'windows':
        return f'cd /d "{folder}" && {run}'
    joiner = '\n' if '\n' in run else ' && '
    return f'cd {shlex.quote(folder)}{joiner}{run}'


def _job_runs_here(job: Any, host: str) -> bool:
    if not isinstance(job, dict) or _BRANCH_ONLY.search(str(job.get('if') or '')):
        return False
    families = runner_os(job)
    return not families or host in families


def _step_command(step: Any, host: str, job_dir: str) -> Optional[Dict[str, str]]:
    """{name, run} for a step worth running on this machine, or None."""
    if not isinstance(step, dict) or not step.get('run'):
        return None
    shell = str(step.get('shell') or '').split(' ')[0].lower()
    if host != 'windows' and shell in _WIN_SHELLS:
        return None
    command = str(step['run']).strip()
    if _SKIP_STEP.search(command) or _BRANCH_ONLY.search(str(step.get('if') or '')):
        return None
    if step.get('env') and '${{' in str(step.get('env')):
        return None
    folder = str(step.get('working-directory') or '').strip() or job_dir
    if '${{' in folder:
        # Only CI can fill in that expression.
        return None
    label = step.get('name') or command.splitlines()[0]
    return {'name': str(label)[:80], 'run': _in_dir(command, folder, host)}


def commands_from_workflow(text: str, host: Optional[str] = None) -> List[Dict[str, str]]:
    """The `run:` steps of one workflow that make sense on this machine, in order, as {name, run}.

    Jobs meant for another OS (a macos-latest installer smoke test seen from a Linux VPS) stay with CI:
    they cannot pass here, and they used to hang or fail the gate and hold back a push that had nothing
    to do with them."""
    machine = host or host_os()
    parsed = _load_workflow(text)
    if parsed is None:
        return []
    top_dir, jobs = parsed
    commands: List[Dict[str, str]] = []
    for job in (j for j in jobs.values() if _job_runs_here(j, machine)):
        start_dir = _default_dir(job) or top_dir
        for step in job.get('steps') or []:
            item = _step_command(step, machine, start_dir)
            if item is not None and item not in commands:
                commands.append(item)
    return commands


def _load_workflow(text: str):
    """(default working dir, jobs dict) for a workflow a Naota branch would trigger, else None."""
    import fastyaml

    try:
        workflow = fastyaml.safe_load(text) or {}
    except Exception:
        return None
    if not isinstance(workflow, dict):
        return None
    # PyYAML reads a bare `on:` key as the boolean True.
    if not _workflow_triggers_on_change(workflow.get('on', workflow.get(True))):
        return None
    jobs = workflow.get('jobs') or {}
    return (_default_dir(workflow), jobs) if isinstance(jobs, dict) else None


def _package_runner(root: Path) -> str:
    if (root / 'pnpm-lock.yaml').is_file():
        return 'pnpm'
    if (root / 'yarn.lock').is_file():
        return 'yarn'
    return 'npm'


def _package_scripts(package_json: Path):
    """The `scripts` table of package.json; {} when the file cannot be read or has none."""
    try:
        manifest = json.loads(package_json.read_text(encoding='utf-8')) or {}
        return manifest.get('scripts') or {}
    except Exception:
        return {}


def _manifest_checks(root: Path) -> List[Dict[str, str]]:
    """Commands the usual project files imply: package.json scripts, pytest, `make test`."""
    checks: List[Dict[str, str]] = []
    package_json = root / 'package.json'
    if package_json.is_file():
        scripts = _package_scripts(package_json)
        runner = _package_runner(root)
        for script in ('lint', 'typecheck', 'test', 'build'):
            if script not in scripts:
                continue
            command = f'npm run {script}' if runner == 'npm' else f'{runner} {script}'
            checks.append({'name': f'{runner} {script}', 'run': command})
    python_project = any(
        (root / marker).is_file() for marker in ('pyproject.toml', 'pytest.ini', 'setup.cfg')
    )
    if python_project and ((root / 'tests').is_dir() or (root / 'test').is_dir()):
        checks.append({'name': 'pytest', 'run': 'python -m pytest -q'})
    makefile = root / 'Makefile'
    if makefile.is_file():
        with contextlib.suppress(OSError):
            recipe_text = makefile.read_text(encoding='utf-8', errors='replace')
            if re.search(r'^test:', recipe_text, re.M):
                checks.append({'name': 'make test', 'run': 'make test'})
    return checks


def _workflow_files(root: Path) -> List[Path]:
    folder = root / '.github' / 'workflows'
    if not folder.is_dir():
        return []
    return sorted([*folder.glob('*.yml'), *folder.glob('*.yaml')])


def suggest_checks(worktree: str) -> List[Dict[str, str]]:
    """Local check commands to propose: the repo's CI steps first, then manifest commands CI lacks."""
    repo = Path(worktree)
    checks: List[Dict[str, str]] = []
    for workflow in _workflow_files(repo):
        with contextlib.suppress(OSError):
            text = workflow.read_text(encoding='utf-8', errors='replace')
            for command in commands_from_workflow(text):
                if command not in checks:
                    checks.append(command)
    ci_commands = '\n'.join(item['run'] for item in checks)
    # Leave out what CI already runs, judged by the command's last word (test, lint, build...).
    checks += [m for m in _manifest_checks(repo) if m['run'].split()[-1] not in ci_commands]
    return checks


# Output meaning the command could not start here at all, unlike a check that ran and failed.
_CANNOT_RUN_PARTS = (
    'command not found',
    'not recognized as an internal or external command',
    'No module named',
    'Cannot find module',
    'ModuleNotFoundError',
    'executable file not found',
    'is not installed',
    'ENOENT: no such file or directory, (spawn|open) ',
)
_ENV_FAIL = re.compile('|'.join(_CANNOT_RUN_PARTS), re.IGNORECASE)


def classify(returncode: int, output: str) -> str:
    """ "pass", "fail", or "skipped" when the command could not run on this machine (CI decides)."""
    if returncode == 0:
        return 'pass'
    # 126 and 127 are the shell's "cannot execute" and "not found".
    if returncode in (126, 127) or _ENV_FAIL.search(output or ''):
        return 'skipped'
    return 'fail'


def _kill_tree(proc: subprocess.Popen) -> None:
    """Stop the command and everything it started; fall back to the single process."""
    try:
        if os.name != 'nt':
            os.killpg(proc.pid, signal.SIGKILL)
            return
        subprocess.run(
            ['taskkill', '/F', '/T', '/PID', str(proc.pid)],
            capture_output=True,
            creationflags=winproc.no_window(),
        )
    except Exception:
        with contextlib.suppress(Exception):
            proc.kill()


def _shell_for(command: str) -> List[str]:
    if os.name == 'nt':
        return ['cmd', '/c', command]
    return ['bash', '-e', '-c', command]


def _check_result(check: Dict[str, str], status: str, output: str, seconds) -> Dict[str, Any]:
    return {
        'name': check['name'],
        'run': check['run'],
        'status': status,
        'output': output,
        'seconds': seconds,
    }


def _wait_for(proc: subprocess.Popen, remaining: float):
    """(output, status) once the command ends, or after killing it when the budget runs out."""
    try:
        output, _unused = proc.communicate(timeout=remaining)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        output = (proc.communicate()[0] or '') if proc.stdout else ''
        return output + '\n[stopped: time budget used up]', 'fail'
    return output, classify(proc.returncode, output)


def run_checks(
    worktree: str, checks: List[Dict[str, str]], timeout_s: int = CHECK_TIMEOUT_S
) -> List[Dict[str, Any]]:
    """Run the checks in the worktree on one shared time budget, stopping at the first real failure."""
    budget_ends = time.monotonic() + max(10, int(timeout_s))
    env = dict(os.environ, CI='true', GIT_TERMINAL_PROMPT='0')
    outcomes: List[Dict[str, Any]] = []
    for check in checks:
        started = time.monotonic()
        remaining = budget_ends - started
        if remaining <= 0:
            outcomes.append(_check_result(check, 'skipped', 'time budget used up', 0))
            continue
        try:
            proc = subprocess.Popen(
                _shell_for(check['run']),
                cwd=worktree,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding='utf-8',
                errors='replace',
                env=env,
                start_new_session=(os.name != 'nt'),
                creationflags=winproc.no_window(),
            )
        except FileNotFoundError as exc:
            # No bash or cmd on this machine at all.
            outcomes.append(_check_result(check, 'skipped', str(exc), 0))
            continue
        output, status = _wait_for(proc, remaining)
        elapsed = round(time.monotonic() - started, 1)
        outcomes.append(_check_result(check, status, (output or '')[-OUTPUT_TAIL:], elapsed))
        if status == 'fail':
            # A real failure ends the run; later checks would only spend the budget.
            break
    return outcomes


# --- reading the branch diff ---

_GIT_ENV = {'LC_ALL': 'C', 'GIT_TERMINAL_PROMPT': '0'}
_DIFF_HEADER = re.compile(r'diff --git a/(.+?) b/(.+)$')
_HUNK_NEW_START = re.compile(r'\+(\d+)')


def _git(args: List[str], cwd: str) -> str:
    finished = subprocess.run(
        ['git', *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=60,
        env={**os.environ, **_GIT_ENV},
        creationflags=winproc.no_window(),
    )
    return finished.stdout or ''


def branch_diff(worktree: str, base: str) -> str:
    """Unified diff of all this branch would push: commits since `base` plus uncommitted edits."""
    fork_point = _git(['merge-base', base, 'HEAD'], worktree).strip() or base
    # Intent-to-add puts untracked files into the diff without staging their content.
    _git(['add', '-N', '.'], worktree)
    return _git(['diff', '--no-color', '-U0', fork_point], worktree)


def _header_path(line: str) -> str:
    """The b/ path of a `diff --git` line, '' if it cannot be read."""
    found = _DIFF_HEADER.match(line)
    return found.group(2) if found else ''


def _is_body(line: str, sign: str) -> bool:
    """A content line with this sign, not the ---/+++ file header."""
    return line.startswith(sign) and not line.startswith(sign * 3)


def _side_path(line: str, prefix: str) -> str:
    """Path after `--- a/` or `+++ b/`; '' for /dev/null and anything else."""
    return line[len(prefix) :] if line.startswith(prefix) else ''


def _diff_events(diff: str):
    """Walk a unified diff once and yield (event, path, number, text).

    event is one of:
      'file'     a `diff --git` header; path is its b/ side
      'new'      / 'deleted'  the file-mode line that follows a header
      'add'      an added line; path from the `+++` header, number in the new file
      'remove'   a removed line; path from the `---` header
    Every reader below works from these, so they agree on what a header or a body line is."""
    old_path = new_path = ''
    number = 0
    for raw in diff.splitlines():
        if raw.startswith('diff --git '):
            yield 'file', _header_path(raw), 0, raw
        elif raw.startswith('new file mode'):
            yield 'new', '', 0, raw
        elif raw.startswith('deleted file mode'):
            yield 'deleted', '', 0, raw
        elif raw.startswith('+++ '):
            new_path = _side_path(raw, '+++ b/')
        elif raw.startswith('--- '):
            old_path = _side_path(raw, '--- a/')
        elif raw.startswith('@@'):
            start = _HUNK_NEW_START.search(raw)
            number = int(start.group(1)) if start else 0
        elif _is_body(raw, '+'):
            yield 'add', new_path, number, raw[1:]
            number += 1
        elif _is_body(raw, '-'):
            yield 'remove', old_path, 0, raw[1:]


_MODE_STATUS = {'new': 'A', 'deleted': 'D'}


def changed_files(diff: str) -> List[Dict[str, str]]:
    """[{path, status}] for each file in a unified diff; status is A, D or M."""
    files: List[Dict[str, str]] = []
    for event, path, _number, _text in _diff_events(diff):
        if event == 'file':
            files.append({'path': path, 'status': 'M'})
        elif event in _MODE_STATUS and files:
            files[-1]['status'] = _MODE_STATUS[event]
    return files


def _added_lines(diff: str):
    """Yield (path, line number in the new file, text) for every added line."""
    return (
        (path, number, text) for event, path, number, text in _diff_events(diff) if event == 'add'
    )


def _removed_lines(diff: str):
    """Yield (path, text) for every removed line."""
    return ((path, text) for event, path, _n, text in _diff_events(diff) if event == 'remove')


# --- 7.3 secrets ---

# Checked in order; a line is reported once, under the first kind that matches.
_SECRET_PATTERNS = {
    'GitHub token': re.compile(
        r'(?<![A-Za-z0-9_])(ghp_|gho_|ghs_|ghu_)[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}'
    ),
    'API key sk-': re.compile(r'(?<![A-Za-z0-9_-])sk-(ant-|or-|proj-)?[A-Za-z0-9_-]{20,}'),
    'AWS key': re.compile(r'(?<![A-Z0-9])(AKIA|ASIA)[0-9A-Z]{16}(?![A-Z0-9])'),
    'Google API key': re.compile(r'AIza[0-9A-Za-z_-]{35}'),
    'Slack token': re.compile(r'xox[baprs]-[0-9A-Za-z-]{10,}'),
    'private key': re.compile(r'-----BEGIN ([A-Z]+ )?PRIVATE KEY-----'),
    'Telegram bot token': re.compile(r'(?<!\d)\d{8,10}:AA[0-9A-Za-z_-]{30,}'),
    'xAI / Groq key': re.compile(r'(?<![A-Za-z0-9_-])(xai-[A-Za-z0-9]{30,}|gsk_[A-Za-z0-9]{30,})'),
}
_CREDENTIAL_NAMES = frozenset(('id_rsa', 'id_ed25519', 'credentials.json'))
_CREDENTIAL_SUFFIXES = ('.pem', '.p12', '.pfx')
# .env files meant to be committed as examples.
_ENV_TEMPLATE_ENDINGS = tuple(f'.env.{kind}' for kind in ('example', 'sample', 'template', 'dist'))


def _is_credential_file(path: str) -> bool:
    if path.endswith(_CREDENTIAL_SUFFIXES):
        return True
    name = path.rsplit('/', 1)[-1]
    if name in _CREDENTIAL_NAMES:
        return True
    is_env = name == '.env' or name.startswith('.env.')
    return is_env and not name.endswith(_ENV_TEMPLATE_ENDINGS)


def _finding(path: str, line: int, kind: str) -> Dict[str, Any]:
    return {'path': path, 'line': line, 'kind': kind}


def secret_scan(diff: str) -> List[Dict[str, Any]]:
    """Credentials on ADDED lines, and credential files being added. Each finding is {path, line,
    kind}; the value itself is never copied out."""
    found: List[Dict[str, Any]] = [
        _finding(f['path'], 0, 'credential file')
        for f in changed_files(diff)
        if f['status'] == 'A' and _is_credential_file(f['path'])
    ]
    for path, number, text in _added_lines(diff):
        kind = next((label for label, rx in _SECRET_PATTERNS.items() if rx.search(text)), None)
        if kind:
            found.append(_finding(path, number, kind))
    return found


# --- 7.4 green CI without a fix ---

_SKIP_MARKERS = re.compile(
    '|'.join(
        (
            r'@pytest\.mark\.(skip|xfail)\b',
            r'pytest\.skip\(',
            r'unittest\.skip',
            r'@skip\b',
            r'\bit\.skip\(',
            r'\bdescribe\.skip\(',
            r'\btest\.skip\(',
            r'\bxit\(',
            r'\bxdescribe\(',
            r'\bit\.only\(',
            r'\bdescribe\.only\(',
            r'\btest\.only\(',
            r'\bt\.Skip\(',
            r'#\[ignore\]',
            r'@Disabled\b',
            r'@Ignore\b',
        )
    )
)
_FILE_LINT_OFF = re.compile(
    '|'.join(
        (
            r'/\*\s*eslint-disable\s*\*/',
            r'^\s*//\s*eslint-disable\s*$',
            r'#\s*(ruff|flake8):\s*noqa\s*$',
            r'#\s*pylint:\s*skip-file',
            r'@ts-nocheck',
            r'#\s*type:\s*ignore\s*$',
        )
    )
)
_COVERAGE_WORDS = (
    'fail_under',
    'fail-under',
    'coverageThreshold',
    '--cov-fail-under',
    'min_coverage',
    'minimum_coverage',
)
_COVERAGE = re.compile('|'.join(map(re.escape, _COVERAGE_WORDS)), re.I)
_TEST_PATH = re.compile(
    '|'.join(
        (
            r'(^|/)(tests?|__tests__|spec)(/|$)',
            r'(^|/)test_[^/]+\.py$',
            r'_test\.(py|go)$',
            r'\.(test|spec)\.[jt]sx?$',
        )
    )
)
_TEST_DEF = re.compile(
    '|'.join(
        (
            r'^\s*def test_\w+',
            r'^\s*async def test_\w+',
            r"^\s*(it|test)\(\s*['\"`]",
            r'^\s*func Test\w+\(',
        )
    )
)
# One finding per added line, under the first sign that matches.
_ADDED_LINE_SIGNS = (
    (_SKIP_MARKERS, 'test skipped'),
    (_FILE_LINT_OFF, 'lint disabled for a whole file'),
    (_COVERAGE, 'coverage threshold changed'),
)


def cheat_scan(diff: str) -> List[Dict[str, Any]]:
    """Signs that CI was turned green without a fix. Each finding is {path, line, kind}."""
    flags: List[Dict[str, Any]] = []
    for changed in changed_files(diff):
        path = changed['path']
        if path.startswith('.github/workflows/'):
            flags.append(_finding(path, 0, 'workflow edited'))
        if changed['status'] == 'D' and _TEST_PATH.search(path):
            flags.append(_finding(path, 0, 'test file deleted'))
    tests_added: Counter = Counter()
    tests_removed: Counter = Counter()
    for event, path, number, text in _diff_events(diff):
        if event == 'add':
            kind = next((label for rx, label in _ADDED_LINE_SIGNS if rx.search(text)), None)
            if kind:
                flags.append(_finding(path, number, kind))
            if _TEST_DEF.search(text):
                tests_added[path] += 1
        elif event == 'remove' and _TEST_DEF.search(text):
            tests_removed[path] += 1
    # A file that lost more test definitions than it gained had tests taken out.
    flags += [
        _finding(path, 0, 'test removed')
        for path, lost in tests_removed.items()
        if lost > tests_added[path]
    ]
    return flags


# --- 7.6 size ---


def diff_size(diff: str) -> int:
    """Lines added or removed, not counting lockfiles and generated files."""
    counted, ignoring = 0, False
    for event, path, _number, _text in _diff_events(diff):
        if event == 'file':
            ignoring = Path(path).name in LOCKFILES or bool(GENERATED.search(path))
        elif event in ('add', 'remove') and not ignoring:
            counted += 1
    return counted


# --- the whole gate ---


def run_gate(
    worktree: str,
    base: str,
    checks: Optional[List[Dict[str, str]]] = None,
    timeout_s: int = CHECK_TIMEOUT_S,
    threshold: int = DIFF_THRESHOLD,
) -> Dict[str, Any]:
    """All of section 7 as one report.

    `ok` False means do not push: a check failed or the diff holds a secret. `merge_block` carries the
    7.4 findings, which let the push through but hold back auto-merge. `skipped` lists checks this
    machine could not run, left for CI to judge."""
    patch = branch_diff(worktree, base)
    leaks = secret_scan(patch)
    changed_lines = diff_size(patch)
    planned = suggest_checks(worktree) if checks is None else checks
    # A diff with a secret in it is not pushed, so there is no point spending time on its checks.
    ran = run_checks(worktree, planned, timeout_s) if planned and not leaks else []
    by_status = {'fail': [], 'skipped': []}
    for outcome in ran:
        by_status.get(outcome['status'], []).append(outcome)
    report: Dict[str, Any] = {'ok': not leaks and not by_status['fail']}
    report['empty'] = not patch.strip()
    report['secrets'] = leaks
    report['merge_block'] = cheat_scan(patch)
    report['diff_lines'] = changed_lines
    report['too_big'] = changed_lines > threshold
    report['checks'] = ran
    report['failed'] = by_status['fail']
    report['skipped'] = by_status['skipped']
    return report


def _secrets_line(report, say) -> Optional[str]:
    if not report.get('secrets'):
        return None
    where = ', '.join(f'{s["path"]}:{s["line"]} ({s["kind"]})' for s in report['secrets'][:5])
    return say(
        f'Chặn commit: diff có thứ giống thông tin bí mật ở {where}.',
        f'Commit blocked: the diff has what looks like a secret at {where}.',
    )


def _checks_line(report, say) -> Optional[str]:
    ran = report.get('checks') or []
    if not ran:
        return None
    passed = sum(1 for r in ran if r['status'] == 'pass')
    skipped = len(report.get('skipped') or [])
    tail_vi = f', {skipped} bỏ qua vì máy thiếu công cụ (chờ CI)' if skipped else ''
    tail_en = (
        f', {skipped} skipped because this machine lacks a tool (CI decides)' if skipped else ''
    )
    return say(
        f'Kiểm tra ở máy: {passed}/{len(ran)} đạt{tail_vi}.',
        f'Local checks: {passed}/{len(ran)} passed{tail_en}.',
    )


def _merge_line(report, say) -> Optional[str]:
    if not report.get('merge_block'):
        return None
    what = ', '.join(f'{x["path"]} ({x["kind"]})' for x in report['merge_block'][:5])
    return say(
        f'Cần người xem trước khi merge: {what}.',
        f'Needs a person to look before merging: {what}.',
    )


def _size_line(report, say) -> Optional[str]:
    if not report.get('too_big'):
        return None
    n = report['diff_lines']
    return say(
        f'Diff dài {n} dòng, quá ngưỡng {DIFF_THRESHOLD}: nên tách thành nhiều việc nhỏ.',
        f'The diff is {n} lines, over the {DIFF_THRESHOLD} threshold: better split into smaller jobs.',
    )


def summary(report: Dict[str, Any]) -> str:
    """A few lines for the chat, in the machine's interface language (localefmt)."""
    import localefmt

    say = localefmt.chu
    lines = [line for line in (_secrets_line(report, say), _checks_line(report, say)) if line]
    for failure in report.get('failed') or []:
        first_line = failure['run'].splitlines()[0][:120]
        lines.append(say(f'Đỏ: `{first_line}`', f'Failed: `{first_line}`'))
    lines += [line for line in (_merge_line(report, say), _size_line(report, say)) if line]
    return '\n'.join(lines)
