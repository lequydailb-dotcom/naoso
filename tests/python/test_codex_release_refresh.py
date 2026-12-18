"""A release must pull a fresh Codex CLI even if Docker reused its cached install layer."""

from _paths import ROOT
import os
from pathlib import Path
import shutil
import subprocess


def read_repo_file(relative):
    return (ROOT / relative).read_text(encoding='utf-8')


def find_bash():
    found = shutil.which('bash')
    if not found and os.name == 'nt':
        git_bash = Path('C:/Program Files/Git/bin/bash.exe')
        if git_bash.exists():
            found = str(git_bash)
    return found


def shell_function(source, name):
    """Cut one `name() { ... }` block out of a shell script."""
    body = source[source.index(f'{name}() {{') :]
    return body[: body.index('\n}') + 2]


# The CLI version is a build argument, so a new version changes the cache key.
dockerfile = read_repo_file('Dockerfile')
publish_workflow = read_repo_file('.github/workflows/docker-publish.yml')
assert 'ARG CODEX_CLI_VERSION=' in dockerfile
assert '@openai/codex@${CODEX_CLI_VERSION}' in dockerfile
assert 'npm view @openai/codex@latest version' in publish_workflow
assert 'CODEX_CLI_VERSION=${{ env.CODEX_CLI_VERSION }}' in publish_workflow

# Run the real installer function while a `codex` command already exists. The old code
# returned early in exactly this situation and never called npm.
bash = find_bash()
assert bash, 'bash required for installer regression'
installer_fn = shell_function(read_repo_file('install.sh'), 'cai_them_cli')
# The installer silences npm's output, so the stub reports its calls on fd 3 instead,
# which the wrapper below points at stdout.
stubs = """
set -e
log() { :; }
ok() { :; }
warn() { :; }
codex() { echo old-cli; }
npm() { echo "NPM:$*" >&3; }
SUDO=""
"""
harness = stubs + installer_fn + '\ncai_them_cli @openai/codex@latest codex "Codex CLI"\n'
run = subprocess.run(
    [bash, '-c', 'exec 3>&1\n' + harness], capture_output=True, text=True, timeout=15
)
assert run.returncode == 0, run.stderr
assert 'NPM:install -g @openai/codex@latest' in run.stdout, run.stdout

# Both shell entry points must at least parse.
for script_name in ('install.sh', 'update.sh'):
    syntax = subprocess.run([bash, '-n', str(ROOT / script_name)], capture_output=True, text=True)
    assert syntax.returncode == 0, syntax.stderr
print('ok: release cache key, installed CLI upgrade, shell syntax')
