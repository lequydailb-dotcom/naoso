"""Each release installs a current Codex CLI, even when Docker would reuse a cached layer."""

import os
import shutil
import subprocess
from pathlib import Path

from _paths import ROOT

GIT_BASH_ON_WINDOWS = Path('C:/Program Files/Git/bin/bash.exe')
# The installer prints its progress through these helpers; the stubs keep them silent.
QUIET_HELPERS = ('log', 'ok', 'warn')


def repo_text(relative_path):
    return (ROOT / relative_path).read_text(encoding='utf-8')


def bash_path():
    path = shutil.which('bash')
    if path is None and os.name == 'nt' and GIT_BASH_ON_WINDOWS.exists():
        path = str(GIT_BASH_ON_WINDOWS)
    return path


def extract_function(script, function_name):
    """Return the `function_name() { ... }` block of a shell script, closing brace included."""
    start = script.index(f'{function_name}() {{')
    end = script.index('\n}', start) + 2
    return script[start:end]


def installer_harness(installer):
    """Shell source that runs `installer` with a `codex` already on PATH and npm faked.

    The installer hides npm's output, so the fake npm reports on fd 3, which the caller
    points at stdout before running this.
    """
    stubs = ['set -e']
    stubs += [f'{helper}() {{ :; }}' for helper in QUIET_HELPERS]
    stubs += [
        'codex() { echo old-cli; }',
        'npm() { echo "NPM:$*" >&3; }',
        'SUDO=""',
    ]
    call = 'cai_them_cli @openai/codex@latest codex "Codex CLI"'
    return '\n'.join(['', *stubs, '']) + installer + '\n' + call + '\n'


# The CLI version is passed as a build argument, so a new release changes the cache key.
dockerfile = repo_text('Dockerfile')
publish = repo_text('.github/workflows/docker-publish.yml')
assert 'ARG CODEX_CLI_VERSION=' in dockerfile
assert '@openai/codex@${CODEX_CLI_VERSION}' in dockerfile
assert 'npm view @openai/codex@latest version' in publish
assert 'CODEX_CLI_VERSION=${{ env.CODEX_CLI_VERSION }}' in publish

# Run the real installer function while some `codex` already answers. The old version gave
# up right here and never reached npm.
bash = bash_path()
assert bash, 'bash required for installer regression'
harness = installer_harness(extract_function(repo_text('install.sh'), 'cai_them_cli'))
result = subprocess.run(
    [bash, '-c', 'exec 3>&1\n' + harness], capture_output=True, text=True, timeout=15
)
assert result.returncode == 0, result.stderr
assert 'NPM:install -g @openai/codex@latest' in result.stdout, result.stdout

# Both shell entry points must at least parse.
for script in ('install.sh', 'update.sh'):
    parsed = subprocess.run([bash, '-n', str(ROOT / script)], capture_output=True, text=True)
    assert parsed.returncode == 0, parsed.stderr
print('ok: release cache key, installed CLI upgrade, shell syntax')
